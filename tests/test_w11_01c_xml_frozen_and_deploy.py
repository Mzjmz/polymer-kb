"""Wave 11.1 Track C (W11-01C) offline unit tests.

Covers:
1. Hardened XML / ZIP safety (defusedxml, multi-encoding DTD/ENTITY, cross-chunk
   boundary DTD, path traversal, spoofed-file_size >30 MiB zip bomb, member limit)
   across `spreadsheet.py`, `clone_and_draft.py`, `workflows.py`, and `wave6d.py`.
2. Live `SELECT current_database()` frozen v1 write protection across all 5 write
   routes even when the DSN hides the database name, plus admin-only override.
3. Static security & packaging hygiene for `.gitignore`, `docker-compose.yml`,
   `docker-compose.gateway.yml`, `deploy/Caddyfile`, `deploy/nginx.conf`,
   `pyproject.toml`, `requirements.lock`, and `.env.example`.
"""

from __future__ import annotations

import io
import json
import re
import shutil
import struct
import subprocess
import tomllib
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pytest
import yaml
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

import polymer_kb.api.wave6d as wave6d_mod
import polymer_kb.api.workflows as workflows_mod
import polymer_kb.experiments.clone_and_draft as clone_mod
import polymer_kb.experiments.spreadsheet as spreadsheet_mod
from polymer_kb.api.auth import (
    AuthPolicy,
    AuthPrincipal,
    GatewayAuthError,
    LazyAuthPolicy,
    enforce_current_scope,
    get_current_principal,
    get_current_request_id,
)
from polymer_kb.api.middleware import error_envelope, install_gateway_middleware
from polymer_kb.api.wave6d import create_wave6d_router
from polymer_kb.api.workflows import create_workflows_router
from polymer_kb.experiments.clone_and_draft import (
    CloneRunResponse,
    ReportDraftExtractResponse,
    extract_report_text,
)
from polymer_kb.experiments.importer import ImportResult
from polymer_kb.experiments.models import (
    ExperimentRunInput,
    ProjectAnalysisSnapshot,
    ValidationReport,
)
from polymer_kb.experiments.spreadsheet import (
    DEFAULT_MAX_ZIP_ENTRIES,
    DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES,
    SHEET_FORMULATION,
    SHEET_PROJECT,
    SHEET_RUNS,
    SHEET_TARGETS,
    read_xlsx_sheets,
    safe_iterparse_xml,
    safe_parse_xml_bytes,
    validate_safe_zip_archive,
    write_experiment_template_xlsx,
)
from polymer_kb.ingestion.conflicts import ConflictCheckSummary
from polymer_kb.ingestion.review_cli import ReviewActionResult

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Helpers: malicious ZIP / XML builders
# ---------------------------------------------------------------------------


def _build_zip_bytes(entries: list[tuple[str, bytes]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries:
            info = zipfile.ZipInfo(filename=name)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
    return buf.getvalue()


def _replace_zip_member(base_zip: bytes, member_name: str, new_data: bytes) -> bytes:
    src = io.BytesIO(base_zip)
    dst = io.BytesIO()
    replaced = False
    with (
        zipfile.ZipFile(src, mode="r") as zin,
        zipfile.ZipFile(dst, mode="w", compression=zipfile.ZIP_DEFLATED) as zout,
    ):
        for info in zin.infolist():
            if info.filename == member_name:
                zout.writestr(info.filename, new_data)
                replaced = True
            else:
                zout.writestr(info.filename, zin.read(info.filename))
        if not replaced:
            zout.writestr(member_name, new_data)
    return dst.getvalue()


def _build_zip_with_raw_member_name(raw_name: str, data: bytes) -> bytes:
    """Build a ZIP whose local/central headers contain raw_name verbatim (even \\ or NUL)."""
    raw_bytes = raw_name.encode("utf-8")
    placeholder = ("x" * len(raw_bytes)).encode("ascii")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(placeholder.decode("ascii"), data)
    archive = buf.getvalue()
    assert archive.count(placeholder) == 2
    return archive.replace(placeholder, raw_bytes)


def _minimal_valid_docx_bytes(body_text: str = "PA66 tensile 140 MPa") -> bytes:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{body_text}</w:t></w:r></w:p></w:body>"
        "</w:document>"
    ).encode()
    return _build_zip_bytes([("word/document.xml", doc_xml)])


def _spoof_zip_uncompressed_sizes(raw_zip: bytes, spoofed_size: int = 16) -> bytes:
    """Patch local file header and central directory uncompressed size fields to spoofed_size."""
    data = bytearray(raw_zip)
    packed_spoof = struct.pack("<I", spoofed_size)

    # 1) Walk local file headers from start until Central Directory (PK\x01\x02)
    pos = 0
    local_patched = 0
    while pos + 30 <= len(data) and data[pos : pos + 4] == b"PK\x03\x04":
        comp_size, _uncomp_size, fname_len, extra_len = struct.unpack_from("<IIHH", data, pos + 18)
        data[pos + 22 : pos + 26] = packed_spoof
        local_patched += 1
        pos += 30 + fname_len + extra_len + comp_size

    # 2) Walk central directory headers (PK\x01\x02)
    cd_patched = 0
    while pos + 46 <= len(data) and data[pos : pos + 4] == b"PK\x01\x02":
        fname_len, extra_len, comment_len = struct.unpack_from("<HHH", data, pos + 28)
        data[pos + 24 : pos + 28] = packed_spoof
        cd_patched += 1
        pos += 46 + fname_len + extra_len + comment_len

    assert local_patched > 0 and local_patched == cd_patched
    return bytes(data)


def _build_spoofed_zip_bomb(member_name: str, *, payload_bytes: int | None = None) -> bytes:
    """Build a >30 MiB deflated zip bomb whose ZipInfo.file_size is spoofed to 16 bytes."""
    size = payload_bytes or (DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES + 1024 * 1024)
    # Highly compressible XML payload (>30 MiB uncompressed, ~32 KiB compressed)
    payload = b"<r>" + (b"A" * size) + b"</r>"
    raw = _build_zip_bytes([(member_name, payload)])
    spoofed = _spoof_zip_uncompressed_sizes(raw, spoofed_size=16)
    with zipfile.ZipFile(io.BytesIO(spoofed), mode="r") as zf:
        infos = zf.infolist()
        assert len(infos) == 1
        assert infos[0].file_size == 16  # confirms header-only checks would be fooled
    return spoofed


def _sample_json_workbook_bytes(project_code: str = "pa66_fr_demo") -> bytes:
    payload = {
        SHEET_PROJECT: [
            {"field": "project_code", "value": project_code},
            {"field": "title", "value": "PA66 FR Test"},
            {"field": "polymer_family", "value": "PA66"},
            {"field": "status", "value": "active"},
        ],
        SHEET_TARGETS: [
            {
                "property_name_std": "tensile_strength",
                "op": ">=",
                "target_value": 135,
                "unit": "MPa",
                "condition_state": "dry",
                "priority": "must",
            }
        ],
        SHEET_RUNS: [
            {
                "run_code": "R1",
                "parent_run_code": "",
                "run_date": "2026-04-01",
                "operator": "Tester",
                "overall_status": "partial",
                "hypothesis_text": "Baseline",
                "changed_variables": "baseline",
            }
        ],
        SHEET_FORMULATION: [
            {
                "run_code": "R1",
                "component_role": "matrix",
                "material_name": "PA66",
                "amount_value": 100.0,
                "amount_unit": "wt%",
            }
        ],
    }
    return json.dumps(payload).encode("utf-8")


# ---------------------------------------------------------------------------
# Helpers: FastAPI app & fake DB connection for live current_database() tests
# ---------------------------------------------------------------------------


class _FakeTx:
    def __init__(self, conn: _LiveDbFakeConn) -> None:
        self._conn = conn

    def __enter__(self) -> Self:
        self._conn.tx_entered += 1
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class _LiveDbFakeCursor:
    def __init__(self, conn: _LiveDbFakeConn) -> None:
        self._conn = conn
        self._rows: list[Any] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> _LiveDbFakeCursor:
        self._conn.executed.append(sql)
        if "current_database" in sql.lower():
            if self._conn.return_tuple_db:
                self._rows = [(self._conn.live_db_name,)]
            else:
                self._rows = [{"db_name": self._conn.live_db_name}]
            return self
        if self._conn.query_handler is not None:
            self._rows = list(self._conn.query_handler(sql, params or {}))
        else:
            self._rows = []
        return self

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return list(self._rows)


class _LiveDbFakeConn:
    def __init__(
        self,
        *,
        live_db_name: str = "polymer_kb",
        return_tuple_db: bool = False,
        query_handler: Any | None = None,
    ) -> None:
        self.live_db_name = live_db_name
        self.return_tuple_db = return_tuple_db
        self.query_handler = query_handler
        self.executed: list[str] = []
        self.tx_entered = 0

    def cursor(self, **_kwargs: Any) -> _LiveDbFakeCursor:
        return _LiveDbFakeCursor(self)

    def transaction(self) -> _FakeTx:
        return _FakeTx(self)


class _HiddenDsnFakeService:
    """Simulates a service whose DSN hides the DB name (e.g. pgBouncer / default DB)."""

    def __init__(
        self,
        conn: _LiveDbFakeConn,
        *,
        database_url: str = "postgresql://polymer@127.0.0.1:5432/",
        expose_injected_conn: bool = False,
    ) -> None:
        self._conn = conn if expose_injected_conn else None
        self._pool_conn = conn
        self._database_url = database_url
        self._retriever = None

    @contextmanager
    def _connection(self) -> Iterator[_LiveDbFakeConn]:
        yield self._pool_conn


def _make_auth_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-reviewer": AuthPrincipal(
                caller_id="rev_user",
                role="reviewer",
                allowed_scopes=frozenset({"public", "project:pa66_fr_demo"}),
                authenticated=True,
            ),
            "key-admin": AuthPrincipal(
                caller_id="admin_user",
                role="admin",
                allowed_scopes=frozenset({"*"}),
                authenticated=True,
            ),
        },
    )


def _build_combined_app(service: Any, *, auth_policy: AuthPolicy | None = None) -> FastAPI:
    policy = auth_policy or _make_auth_policy()
    policy_provider = LazyAuthPolicy(policy)
    app = FastAPI()

    @app.exception_handler(GatewayAuthError)
    async def _auth_handler(_req: Request, exc: GatewayAuthError) -> JSONResponse:
        return error_envelope(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            request_id=get_current_request_id(),
        )

    def _require_authenticated() -> None:
        current = policy_provider.get()
        if current.mode == "none":
            return
        principal = get_current_principal()
        if principal is None or not principal.authenticated:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing authentication context.")

    def _enforce_scope(scope: str) -> str:
        current = policy_provider.get()
        if current.mode == "none":
            return scope
        return enforce_current_scope(current, scope)

    install_gateway_middleware(app, auth_policy=policy_provider, audit_log_enabled=False)
    app.include_router(
        create_workflows_router(
            service,
            policy_provider=policy_provider,
            require_authenticated=_require_authenticated,
            enforce_scope=_enforce_scope,
        )
    )
    app.include_router(
        create_wave6d_router(
            service,
            policy_provider=policy_provider,
            require_authenticated=_require_authenticated,
            enforce_scope=_enforce_scope,
        )
    )
    return app


# ===========================================================================
# 1. XML & ZIP Hardening across spreadsheet.py, clone_and_draft.py, workflows.py, wave6d.py
# ===========================================================================


def test_defusedxml_wired_and_enforces_dtd_entity_external_prohibition() -> None:
    """Verify defusedxml enforces forbid_dtd/forbid_entities/forbid_external even standalone."""
    valid_xml = b'<?xml version="1.0" encoding="UTF-8"?><root><item>ok</item></root>'
    root = safe_parse_xml_bytes(valid_xml, label="test")
    assert root.tag == "root"
    events = [(ev, el.tag) for ev, el in safe_iterparse_xml(valid_xml, events=("end",), label="test")]
    assert ("end", "item") in events

    xxe_payloads = [
        b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><root>&xxe;</root>',
        b'<?xml version="1.0"?><!DOCTYPE foo SYSTEM "http://127.0.0.1/evil.dtd"><root/>',
    ]
    # Bypass pre-scan helper to prove defusedxml itself is doing the parsing and rejecting DTD/XXE.
    with patch.object(spreadsheet_mod, "_check_xml_forbidden_declarations", lambda *_a, **_kw: None):
        for xml_bytes in xxe_payloads:
            with pytest.raises(ValueError, match="DTD/ENTITY"):
                safe_parse_xml_bytes(xml_bytes, label="test")
            with pytest.raises(ValueError, match="DTD/ENTITY"):
                list(safe_iterparse_xml(xml_bytes, label="test"))


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16le", "utf-16be", "utf-32le", "utf-32be"])
@pytest.mark.parametrize(
    "decl",
    [
        "<!DOCTYPE foo>",
        "<!DocType bar [<!ELEMENT bar ANY>]>",
        '<!ENTITY xxe "secret">',
        '<!eNtItY ext SYSTEM "file:///etc/passwd">',
    ],
)
def test_multi_encoding_dtd_and_entity_rejected_across_all_three_parsers(
    tmp_path: Path,
    encoding: str,
    decl: str,
) -> None:
    xml_text = f'<?xml version="1.0" encoding="{encoding}"?>{decl}<root/>'
    xml_bytes = xml_text.encode(encoding)

    # 1) spreadsheet.py (read_xlsx_sheets)
    base_xlsx_path = tmp_path / "base.xlsx"
    write_experiment_template_xlsx(base_xlsx_path, include_sample=False)
    evil_xlsx_bytes = _replace_zip_member(base_xlsx_path.read_bytes(), "xl/workbook.xml", xml_bytes)
    evil_xlsx_path = tmp_path / f"evil_{encoding}.xlsx"
    evil_xlsx_path.write_bytes(evil_xlsx_bytes)
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        read_xlsx_sheets(evil_xlsx_path)

    # 2) workflows.py (POST /api/v1/projects/import)
    conn = _LiveDbFakeConn(live_db_name="isolated_db")
    app = _build_combined_app(_HiddenDsnFakeService(conn))
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "key-reviewer"},
            files={"file": ("evil.xlsx", evil_xlsx_bytes, "application/octet-stream")},
            data={"dry_run": "true"},
        )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INVALID_XLSX"

    # 3) clone_and_draft.py (extract_report_text) & wave6d.py (report-drafts/extract)
    evil_docx_bytes = _build_zip_bytes([("word/document.xml", xml_bytes)])
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        extract_report_text(evil_docx_bytes, filename="evil.docx")


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16le", "utf-32be"])
def test_cross_chunk_boundary_dtd_rejected_across_all_three_parsers(
    tmp_path: Path,
    encoding: str,
) -> None:
    """Place `<!DOCTYPE` right across the 64 KiB stream read boundary."""
    chunk_boundary = 64 * 1024
    # Pad with spaces so `<!DOCTYPE` starts a few bytes before 64 KiB and finishes after it.
    unit_width = len(" ".encode(encoding))
    prefix_header = f'<?xml version="1.0" encoding="{encoding}"?>'.encode(encoding)
    target_start = chunk_boundary - (3 * unit_width)
    pad_chars = max(0, (target_start - len(prefix_header)) // unit_width)
    xml_text = (
        f'<?xml version="1.0" encoding="{encoding}"?>'
        + (" " * pad_chars)
        + "<!DOCTYPE evil><root/>"
    )
    xml_bytes = xml_text.encode(encoding)
    marker = "<!doctype".encode(encoding)
    offset = xml_bytes.lower().find(marker)
    assert offset != -1
    assert offset < chunk_boundary < offset + len(marker), (
        f"Marker at [{offset}, {offset + len(marker)}) did not straddle {chunk_boundary}"
    )

    # 1) spreadsheet.py
    base_xlsx = tmp_path / "base.xlsx"
    write_experiment_template_xlsx(base_xlsx, include_sample=False)
    evil_xlsx = _replace_zip_member(base_xlsx.read_bytes(), "xl/workbook.xml", xml_bytes)
    evil_xlsx_path = tmp_path / f"boundary_{encoding}.xlsx"
    evil_xlsx_path.write_bytes(evil_xlsx)
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        read_xlsx_sheets(evil_xlsx_path)

    # 2) workflows.py
    conn = _LiveDbFakeConn(live_db_name="isolated_db")
    app = _build_combined_app(_HiddenDsnFakeService(conn))
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "key-reviewer"},
            files={"file": ("boundary.xlsx", evil_xlsx, "application/octet-stream")},
            data={"dry_run": "true"},
        )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INVALID_XLSX"

    # 3) clone_and_draft.py
    evil_docx = _build_zip_bytes([("word/document.xml", xml_bytes)])
    with pytest.raises(ValueError, match="DTD/ENTITY"):
        extract_report_text(evil_docx, filename="boundary.docx")


@pytest.mark.parametrize(
    "bad_member_path",
    [
        "../evil.xml",
        "xl/../../evil.xml",
        "/etc/passwd",
        "C:\\evil.xml",
        "C:/evil.xml",
        "xl\\evil.xml",
        "xl/evil\x00.xml",
    ],
)
def test_zip_path_traversal_rejected_across_all_three_parsers(
    tmp_path: Path,
    bad_member_path: str,
) -> None:
    evil_zip = _build_zip_with_raw_member_name(bad_member_path, b"<root/>")

    # 1) spreadsheet.py
    evil_xlsx_path = tmp_path / "traversal.xlsx"
    evil_xlsx_path.write_bytes(evil_zip)
    with pytest.raises(ValueError, match="unsafe path"):
        read_xlsx_sheets(evil_xlsx_path)

    # 2) workflows.py
    conn = _LiveDbFakeConn(live_db_name="isolated_db")
    app = _build_combined_app(_HiddenDsnFakeService(conn))
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "key-reviewer"},
            files={"file": ("traversal.xlsx", evil_zip, "application/octet-stream")},
            data={"dry_run": "true"},
        )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INVALID_XLSX"

    # 3) clone_and_draft.py
    with pytest.raises(ValueError, match="unsafe path"):
        extract_report_text(evil_zip, filename="traversal.docx")


def test_spoofed_file_size_zip_bomb_rejected_across_all_three_parsers(tmp_path: Path) -> None:
    """Reject >30 MiB zip bombs both with honest headers and spoofed tiny ZipInfo.file_size."""
    over_limit = DEFAULT_MAX_ZIP_UNCOMPRESSED_BYTES + 1024 * 1024

    # A) Real >30 MiB deflated archive with spoofed tiny ZipInfo.file_size (16 B)
    xlsx_spoofed = _build_spoofed_zip_bomb("xl/workbook.xml", payload_bytes=over_limit)
    docx_spoofed = _build_spoofed_zip_bomb("word/document.xml", payload_bytes=over_limit)
    assert len(xlsx_spoofed) < 1024 * 1024  # tiny compressed archive (~32 KiB)
    assert len(docx_spoofed) < 1024 * 1024

    # B) Real >30 MiB deflated archive with honest headers
    xlsx_honest = _build_zip_bytes([("xl/workbook.xml", b"<r>" + (b"A" * over_limit) + b"</r>")])
    docx_honest = _build_zip_bytes([("word/document.xml", b"<r>" + (b"A" * over_limit) + b"</r>")])

    # 1) spreadsheet.py rejects both spoofed and honest >30 MiB bombs
    spoofed_path = tmp_path / "bomb_spoofed.xlsx"
    spoofed_path.write_bytes(xlsx_spoofed)
    with pytest.raises(ValueError):
        read_xlsx_sheets(spoofed_path)

    honest_path = tmp_path / "bomb_honest.xlsx"
    honest_path.write_bytes(xlsx_honest)
    with pytest.raises(ValueError, match="maximum uncompressed size"):
        read_xlsx_sheets(honest_path)

    # 2) Streaming actual-bytes guard catches >30 MiB even when ZipInfo.file_size is spoofed to 16
    class _SpoofedStreamZip(zipfile.ZipFile):
        def __init__(self) -> None:
            self._info = zipfile.ZipInfo("xl/workbook.xml")
            self._info.file_size = 16

        def infolist(self) -> list[zipfile.ZipInfo]:
            return [self._info]

        def open(self, *_args: Any, **_kwargs: Any) -> Any:
            return io.BytesIO(b"A" * over_limit)

    with pytest.raises(ValueError, match="maximum uncompressed size"):
        validate_safe_zip_archive(_SpoofedStreamZip(), label="xlsx")

    # 3) workflows.py + clone_and_draft.py + wave6d.py reject both spoofed and honest bombs
    conn = _LiveDbFakeConn(live_db_name="isolated_db")
    isolated_settings = SimpleNamespace(pg_database="other_db", database_url="")
    dummy_snapshot = ProjectAnalysisSnapshot(
        project_id="prj_0123456789ab",
        project_code="pa66_fr_demo",
        scope_tag="project:pa66_fr_demo",
        title="PA66 FR Demo",
        polymer_family="PA66",
        status="active",
        run_count=0,
    )
    app = _build_combined_app(
        _HiddenDsnFakeService(conn, database_url="postgresql://u@127.0.0.1/isolated_db")
    )
    with (
        patch.object(workflows_mod, "get_settings", return_value=isolated_settings),
        patch.object(wave6d_mod, "get_settings", return_value=isolated_settings),
        patch.object(clone_mod, "load_project_snapshot", return_value=dummy_snapshot),
        TestClient(app) as client,
    ):
        for label, payload in (("spoofed.xlsx", xlsx_spoofed), ("honest.xlsx", xlsx_honest)):
            resp_xlsx = client.post(
                "/api/v1/projects/import",
                headers={"X-API-Key": "key-reviewer"},
                files={"file": (label, payload, "application/octet-stream")},
                data={"dry_run": "true"},
            )
            assert resp_xlsx.status_code == 422
            assert resp_xlsx.json()["error"]["code"] == "INVALID_XLSX"

        with pytest.raises(ValueError):
            extract_report_text(docx_spoofed, filename="bomb_spoofed.docx")
        with pytest.raises(ValueError, match="maximum uncompressed size"):
            extract_report_text(docx_honest, filename="bomb_honest.docx")

        for label, payload in (("spoofed.docx", docx_spoofed), ("honest.docx", docx_honest)):
            resp_docx = client.post(
                "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
                headers={"X-API-Key": "key-reviewer"},
                files={"file": (label, payload, "application/octet-stream")},
                data={"use_llm": "false"},
            )
            assert resp_docx.status_code == 422
            assert resp_docx.json()["error"]["code"] == "INVALID_REPORT"


def test_excess_zip_members_rejected_across_all_three_parsers(tmp_path: Path) -> None:
    entries = [(f"m_{i}.xml", b"<a/>") for i in range(DEFAULT_MAX_ZIP_ENTRIES + 1)]
    too_many_zip = _build_zip_bytes(entries)

    with pytest.raises(ValueError, match="too many members"):
        validate_safe_zip_archive(too_many_zip, label="zip")

    xlsx_path = tmp_path / "many.xlsx"
    xlsx_path.write_bytes(too_many_zip)
    with pytest.raises(ValueError, match="too many members"):
        read_xlsx_sheets(xlsx_path)

    with pytest.raises(ValueError, match="too many members"):
        extract_report_text(too_many_zip, filename="many.docx")

    conn = _LiveDbFakeConn(live_db_name="isolated_db")
    app = _build_combined_app(_HiddenDsnFakeService(conn))
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "key-reviewer"},
            files={"file": ("many.xlsx", too_many_zip, "application/octet-stream")},
            data={"dry_run": "true"},
        )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INVALID_XLSX"


# ===========================================================================
# 2. Live `SELECT current_database()` Frozen v1 Protection across all 5 write routes
# ===========================================================================


def _hidden_dsn_settings() -> SimpleNamespace:
    # Neither pg_database nor database_url reveals "polymer_kb" statically!
    return SimpleNamespace(
        pg_database="",
        database_url="postgresql://polymer@127.0.0.1:5432/",
        dashscope_api_key="",
    )


def _assert_live_current_database_checked(conn: _LiveDbFakeConn) -> None:
    assert any("current_database" in sql.lower() for sql in conn.executed), (
        f"Expected SELECT current_database() to run, saw: {conn.executed}"
    )
    assert conn.tx_entered == 0


def test_live_current_database_blocks_import_project_unless_admin_override() -> None:
    payload = _sample_json_workbook_bytes()
    settings = _hidden_dsn_settings()

    # 1) Reviewer without allow_v1_write -> 409 FROZEN_V1_WRITE_BLOCKED via live SELECT
    conn = _LiveDbFakeConn(live_db_name="polymer_kb")
    app = _build_combined_app(_HiddenDsnFakeService(conn))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        TestClient(app) as client,
    ):
        r_rev = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "key-reviewer"},
            files={"file": ("exp.json", payload, "application/json")},
            data={"dry_run": "false", "allow_v1_write": "false"},
        )
    assert r_rev.status_code == 409
    assert r_rev.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
    _assert_live_current_database_checked(conn)

    # 2) Admin without allow_v1_write -> 409 FROZEN_V1_WRITE_BLOCKED (tuple cursor variant)
    conn_tuple = _LiveDbFakeConn(live_db_name="polymer_kb", return_tuple_db=True)
    app_tuple = _build_combined_app(_HiddenDsnFakeService(conn_tuple))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        TestClient(app_tuple) as client,
    ):
        r_admin_blk = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "key-admin"},
            files={"file": ("exp.json", payload, "application/json")},
            data={"dry_run": "false", "allow_v1_write": "false"},
        )
    assert r_admin_blk.status_code == 409
    assert r_admin_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
    _assert_live_current_database_checked(conn_tuple)

    # 3) Reviewer with allow_v1_write=true -> 403 FORBIDDEN_ROLE
    conn_rev_ovr = _LiveDbFakeConn(live_db_name="polymer_kb")
    app_rev_ovr = _build_combined_app(_HiddenDsnFakeService(conn_rev_ovr))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        TestClient(app_rev_ovr) as client,
    ):
        r_rev_ovr = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "key-reviewer"},
            files={"file": ("exp.json", payload, "application/json")},
            data={"dry_run": "false", "allow_v1_write": "true"},
        )
    assert r_rev_ovr.status_code == 403
    assert r_rev_ovr.json()["error"]["code"] == "FORBIDDEN_ROLE"
    assert conn_rev_ovr.tx_entered == 0

    # 4) Admin with allow_v1_write=true -> 200
    stub_result = ImportResult(
        project_code="pa66_fr_demo",
        project_id="prj_000000000001",
        scope_tag="project:pa66_fr_demo",
        dry_run=False,
        valid=True,
        validation=ValidationReport(valid=True, issues=[]),
        runs_imported=1,
        properties_imported=0,
        outcomes_imported=0,
        outbox_enqueued=1,
    )
    conn_ok = _LiveDbFakeConn(live_db_name="polymer_kb")
    app_ok = _build_combined_app(_HiddenDsnFakeService(conn_ok))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(workflows_mod, "import_experiment_workbook", return_value=stub_result),
        TestClient(app_ok) as client,
    ):
        r_ok = client.post(
            "/api/v1/projects/import",
            headers={"X-API-Key": "key-admin"},
            files={"file": ("exp.json", payload, "application/json")},
            data={"dry_run": "false", "allow_v1_write": "true"},
        )
    assert r_ok.status_code == 200
    assert r_ok.json()["runs_imported"] == 1


def test_live_current_database_blocks_review_decision_unless_admin_override() -> None:
    settings = _hidden_dsn_settings()

    def _review_rows(sql: str, _params: dict[str, Any]) -> list[dict[str, Any]]:
        if "FROM review_queue" in sql:
            return [
                {
                    "review_id": 7,
                    "prop_id": "prp_001",
                    "status": "open",
                    "doc_id": "doc_001",
                    "scope_tag": "public",
                    "grade_id": "grd_001",
                    "property_name_std": "tensile_strength",
                }
            ]
        return []

    # 1) Reviewer without allow_v1_write -> 409 via live SELECT current_database()
    conn = _LiveDbFakeConn(live_db_name="polymer_kb", query_handler=_review_rows)
    app = _build_combined_app(_HiddenDsnFakeService(conn))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        TestClient(app) as client,
    ):
        r_blk = client.post(
            "/api/v1/review/7/decision",
            headers={"X-API-Key": "key-reviewer"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
    assert r_blk.status_code == 409
    assert r_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
    _assert_live_current_database_checked(conn)

    # 2) Admin without allow_v1_write -> 409
    conn_adm = _LiveDbFakeConn(live_db_name="polymer_kb", query_handler=_review_rows)
    app_adm = _build_combined_app(_HiddenDsnFakeService(conn_adm))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        TestClient(app_adm) as client,
    ):
        r_adm_blk = client.post(
            "/api/v1/review/7/decision",
            headers={"X-API-Key": "key-admin"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
    assert r_adm_blk.status_code == 409
    assert r_adm_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
    _assert_live_current_database_checked(conn_adm)

    # 3) Reviewer with allow_v1_write=true -> 403
    conn_rev = _LiveDbFakeConn(live_db_name="polymer_kb", query_handler=_review_rows)
    app_rev = _build_combined_app(_HiddenDsnFakeService(conn_rev))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        TestClient(app_rev) as client,
    ):
        r_rev_ovr = client.post(
            "/api/v1/review/7/decision?allow_v1_write=true",
            headers={"X-API-Key": "key-reviewer"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
    assert r_rev_ovr.status_code == 403
    assert r_rev_ovr.json()["error"]["code"] == "FORBIDDEN_ROLE"

    # 4) Admin with allow_v1_write=true -> 200
    conn_ok = _LiveDbFakeConn(live_db_name="polymer_kb", query_handler=_review_rows)
    app_ok = _build_combined_app(_HiddenDsnFakeService(conn_ok))
    action_res = ReviewActionResult(
        prop_id="prp_001",
        review_status="approved",
        trust_level="expert_verified",
        conflict_group_id=None,
        summary=ConflictCheckSummary(
            partitions=(),
            rechecked_singleton_ids=(),
            restored_auto_approved_ids=(),
            demoted_pending_ids=(),
            secondary_conflict_groups=(),
            touched_cards=(),
        ),
        outbox_seq_ids=(),
    )
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(workflows_mod, "approve_property", return_value=action_res),
        TestClient(app_ok) as client,
    ):
        r_ok = client.post(
            "/api/v1/review/7/decision?allow_v1_write=true",
            headers={"X-API-Key": "key-admin"},
            json={"action": "approve", "caller_scope_filter": "public"},
        )
    assert r_ok.status_code == 200
    assert r_ok.json()["review_status"] == "approved"


def test_live_current_database_blocks_clone_project_run_unless_admin_override() -> None:
    settings = _hidden_dsn_settings()
    body = {
        "parent_run_code": "Run-01",
        "new_run_code": "Run-04",
        "dry_run": False,
        "allow_v1_write": False,
    }

    # 1) Reviewer without allow_v1_write -> 409 via live SELECT current_database()
    conn = _LiveDbFakeConn(live_db_name="polymer_kb")
    app = _build_combined_app(_HiddenDsnFakeService(conn))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        TestClient(app) as client,
    ):
        r_blk = client.post(
            "/api/v1/projects/pa66_fr_demo/runs/clone",
            headers={"X-API-Key": "key-reviewer"},
            json=body,
        )
    assert r_blk.status_code == 409
    assert r_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
    _assert_live_current_database_checked(conn)

    # 2) Admin without allow_v1_write -> 409
    conn_adm = _LiveDbFakeConn(live_db_name="polymer_kb")
    app_adm = _build_combined_app(_HiddenDsnFakeService(conn_adm))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        TestClient(app_adm) as client,
    ):
        r_adm_blk = client.post(
            "/api/v1/projects/pa66_fr_demo/runs/clone",
            headers={"X-API-Key": "key-admin"},
            json=body,
        )
    assert r_adm_blk.status_code == 409
    assert r_adm_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
    _assert_live_current_database_checked(conn_adm)

    # 3) Reviewer with allow_v1_write=True -> 403
    conn_rev = _LiveDbFakeConn(live_db_name="polymer_kb")
    app_rev = _build_combined_app(_HiddenDsnFakeService(conn_rev))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        TestClient(app_rev) as client,
    ):
        r_rev_ovr = client.post(
            "/api/v1/projects/pa66_fr_demo/runs/clone",
            headers={"X-API-Key": "key-reviewer"},
            json={**body, "allow_v1_write": True},
        )
    assert r_rev_ovr.status_code == 403
    assert r_rev_ovr.json()["error"]["code"] == "FORBIDDEN_ROLE"

    # 4) Admin with allow_v1_write=True -> 200
    stub_clone = CloneRunResponse(
        project_code="pa66_fr_demo",
        parent_run_code="Run-01",
        new_run_code="Run-04",
        scope_tag="project:pa66_fr_demo",
        dry_run=False,
        valid=True,
        runs_imported=1,
    )
    conn_ok = _LiveDbFakeConn(live_db_name="polymer_kb")
    app_ok = _build_combined_app(_HiddenDsnFakeService(conn_ok))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "clone_and_commit_run", return_value=stub_clone),
        TestClient(app_ok) as client,
    ):
        r_ok = client.post(
            "/api/v1/projects/pa66_fr_demo/runs/clone",
            headers={"X-API-Key": "key-admin"},
            json={**body, "allow_v1_write": True},
        )
    assert r_ok.status_code == 200
    assert r_ok.json()["new_run_code"] == "Run-04"

    # 5) Dry-run on frozen v1 DB is NOT blocked
    stub_dry = stub_clone.model_copy(update={"dry_run": True, "runs_imported": 0})
    conn_dry = _LiveDbFakeConn(live_db_name="polymer_kb")
    app_dry = _build_combined_app(_HiddenDsnFakeService(conn_dry))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "clone_and_commit_run", return_value=stub_dry),
        TestClient(app_dry) as client,
    ):
        r_dry = client.post(
            "/api/v1/projects/pa66_fr_demo/runs/clone",
            headers={"X-API-Key": "key-reviewer"},
            json={**body, "dry_run": True},
        )
    assert r_dry.status_code == 200
    assert r_dry.json()["dry_run"] is True


def test_live_current_database_blocks_extract_report_draft_unless_admin_override() -> None:
    settings = _hidden_dsn_settings()
    docx_bytes = _minimal_valid_docx_bytes()

    # 1) Reviewer without allow_v1_write -> 409 via live SELECT current_database()
    conn = _LiveDbFakeConn(live_db_name="polymer_kb")
    app = _build_combined_app(_HiddenDsnFakeService(conn))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        TestClient(app) as client,
    ):
        r_blk = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
            headers={"X-API-Key": "key-reviewer"},
            files={"file": ("lab.docx", docx_bytes, "application/octet-stream")},
            data={"use_llm": "false", "allow_v1_write": "false"},
        )
    assert r_blk.status_code == 409
    assert r_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
    _assert_live_current_database_checked(conn)

    # 2) Admin without allow_v1_write -> 409
    conn_adm = _LiveDbFakeConn(live_db_name="polymer_kb")
    app_adm = _build_combined_app(_HiddenDsnFakeService(conn_adm))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        TestClient(app_adm) as client,
    ):
        r_adm_blk = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
            headers={"X-API-Key": "key-admin"},
            files={"file": ("lab.docx", docx_bytes, "application/octet-stream")},
            data={"use_llm": "false", "allow_v1_write": "false"},
        )
    assert r_adm_blk.status_code == 409
    assert r_adm_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
    _assert_live_current_database_checked(conn_adm)

    # 3) Reviewer with allow_v1_write=true -> 403
    conn_rev = _LiveDbFakeConn(live_db_name="polymer_kb")
    app_rev = _build_combined_app(_HiddenDsnFakeService(conn_rev))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        TestClient(app_rev) as client,
    ):
        r_rev_ovr = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
            headers={"X-API-Key": "key-reviewer"},
            files={"file": ("lab.docx", docx_bytes, "application/octet-stream")},
            data={"use_llm": "false", "allow_v1_write": "true"},
        )
    assert r_rev_ovr.status_code == 403
    assert r_rev_ovr.json()["error"]["code"] == "FORBIDDEN_ROLE"

    # 4) Admin with allow_v1_write=true -> 200
    stub_extract = ReportDraftExtractResponse(
        review_id=42,
        doc_id="doc_draft_1",
        project_code="pa66_fr_demo",
        scope_tag="project:pa66_fr_demo",
        source_name="lab.docx",
        extractor_mode="heuristic",
        draft=ExperimentRunInput(run_code="Run-05"),
        valid=True,
    )
    conn_ok = _LiveDbFakeConn(live_db_name="polymer_kb")
    app_ok = _build_combined_app(_HiddenDsnFakeService(conn_ok))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "stage_report_draft_for_review", return_value=stub_extract),
        TestClient(app_ok) as client,
    ):
        r_ok = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/extract",
            headers={"X-API-Key": "key-admin"},
            files={"file": ("lab.docx", docx_bytes, "application/octet-stream")},
            data={"use_llm": "false", "allow_v1_write": "true"},
        )
    assert r_ok.status_code == 200
    assert r_ok.json()["review_id"] == 42


def test_live_current_database_blocks_confirm_report_draft_unless_admin_override() -> None:
    settings = _hidden_dsn_settings()

    # 1) Reviewer without allow_v1_write -> 409 via live SELECT current_database()
    conn = _LiveDbFakeConn(live_db_name="polymer_kb")
    app = _build_combined_app(_HiddenDsnFakeService(conn))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        TestClient(app) as client,
    ):
        r_blk = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/42/confirm",
            headers={"X-API-Key": "key-reviewer"},
            json={"reviewer_note": "ok", "allow_v1_write": False},
        )
    assert r_blk.status_code == 409
    assert r_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
    _assert_live_current_database_checked(conn)

    # 2) Admin without allow_v1_write -> 409
    conn_adm = _LiveDbFakeConn(live_db_name="polymer_kb")
    app_adm = _build_combined_app(_HiddenDsnFakeService(conn_adm))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        TestClient(app_adm) as client,
    ):
        r_adm_blk = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/42/confirm",
            headers={"X-API-Key": "key-admin"},
            json={"reviewer_note": "ok", "allow_v1_write": False},
        )
    assert r_adm_blk.status_code == 409
    assert r_adm_blk.json()["error"]["code"] == "FROZEN_V1_WRITE_BLOCKED"
    _assert_live_current_database_checked(conn_adm)

    # 3) Reviewer with allow_v1_write=True -> 403
    conn_rev = _LiveDbFakeConn(live_db_name="polymer_kb")
    app_rev = _build_combined_app(_HiddenDsnFakeService(conn_rev))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        TestClient(app_rev) as client,
    ):
        r_rev_ovr = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/42/confirm",
            headers={"X-API-Key": "key-reviewer"},
            json={"reviewer_note": "ok", "allow_v1_write": True},
        )
    assert r_rev_ovr.status_code == 403
    assert r_rev_ovr.json()["error"]["code"] == "FORBIDDEN_ROLE"

    # 4) Admin with allow_v1_write=True -> 200
    stub_confirm = CloneRunResponse(
        project_code="pa66_fr_demo",
        parent_run_code=None,
        new_run_code="Run-05",
        scope_tag="project:pa66_fr_demo",
        dry_run=False,
        valid=True,
        runs_imported=1,
    )
    conn_ok = _LiveDbFakeConn(live_db_name="polymer_kb")
    app_ok = _build_combined_app(_HiddenDsnFakeService(conn_ok))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        patch.object(
            wave6d_mod,
            "confirm_staged_report_draft",
            return_value=("ok", stub_confirm),
        ),
        TestClient(app_ok) as client,
    ):
        r_ok = client.post(
            "/api/v1/projects/pa66_fr_demo/report-drafts/42/confirm",
            headers={"X-API-Key": "key-admin"},
            json={"reviewer_note": "ok", "allow_v1_write": True},
        )
    assert r_ok.status_code == 200
    assert r_ok.json()["new_run_code"] == "Run-05"


# ===========================================================================
# 3. Static Hygiene Assertions: .gitignore, Compose, Reverse Proxies, Packaging
# ===========================================================================


def test_gitignore_excludes_audit_logs_and_runtime_caches() -> None:
    lines = {
        line.strip()
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert "data/logs/" in lines
    assert "data/parsed_cache/" in lines
    assert "data/llm_cache/" in lines
    assert "data/raw_pdfs/" in lines
    assert "volumes/" in lines
    assert ".env" in lines


def test_docker_compose_base_hardening_and_prd_memory_caps() -> None:
    raw = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "seccomp:unconfined" not in raw
    assert "security_opt" not in raw

    doc = yaml.safe_load(raw)
    services = doc["services"]

    # PRD §2.2 memory caps intact
    assert services["postgres"]["mem_limit"] == "1g"
    assert services["etcd"]["mem_limit"] == "512m"
    assert services["minio"]["mem_limit"] == "1g"
    assert services["milvus-standalone"]["mem_limit"] == "4g"

    # All host port bindings default to 127.0.0.1
    for svc_name in ("postgres", "milvus-standalone"):
        ports = services[svc_name]["ports"]
        assert ports
        for mapping in ports:
            assert "127.0.0.1" in str(mapping), f"{svc_name} port not loopback-bound: {mapping}"
            assert "0.0.0.0" not in str(mapping)

    # MinIO credentials parameterized via env vars (not bare hardcoded strings)
    minio_env = services["minio"]["environment"]
    assert minio_env["MINIO_ACCESS_KEY"].startswith("${MINIO_ACCESS_KEY:-")
    assert minio_env["MINIO_SECRET_KEY"].startswith("${MINIO_SECRET_KEY:-")


def test_docker_compose_gateway_mounts_and_env_passthrough() -> None:
    raw = (ROOT / "docker-compose.gateway.yml").read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    gw = doc["services"]["gateway"]

    # Volumes mount /app/data/logs, /app/data/parsed_cache, and /app/data/llm_cache
    volumes = list(gw["volumes"])
    targets = {mount.split(":", 1)[1] for mount in volumes}
    assert "/app/data/logs" in targets
    assert "/app/data/parsed_cache" in targets
    assert "/app/data/llm_cache" in targets

    # Required Wave 11 env passthroughs
    env = gw["environment"]
    required_env_keys = (
        "VERIFIER_BASE_URL",
        "VERIFIER_API_KEY",
        "VERIFIER_MODEL",
        "EMBEDDING_MODEL",
        "PG_POOL_ENABLED",
        "PG_POOL_MAX_SIZE",
        "GATEWAY_MCP_STATELESS_HTTP",
        "GATEWAY_LLM_QUEUE_TIMEOUT_S",
        "GATEWAY_AUDIT_LOG_FILE",
        "LLM_CACHE_TENANT_PREFIX",
        "GATEWAY_CIRCUIT_BREAKER_THRESHOLD",
        "GATEWAY_CIRCUIT_BREAKER_RESET_S",
    )
    for key in required_env_keys:
        assert key in env, f"Missing {key} in docker-compose.gateway.yml"
        assert f"${{{key}" in str(env[key]), f"{key} should be parameterized: {env[key]!r}"

    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "/app/data/logs" in dockerfile
    assert "/app/data/llm_cache" in dockerfile
    assert "/app/data/parsed_cache" in dockerfile
    assert "chown -R polymer:polymer /app/data" in dockerfile
    assert "/app/web/dist" not in dockerfile


def test_docker_compose_config_exits_zero() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker binary not available")
    proc = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            str(ROOT / "docker-compose.yml"),
            "-f",
            str(ROOT / "docker-compose.gateway.yml"),
            "config",
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"docker compose config failed:\n{proc.stderr}"


def test_caddyfile_and_nginx_stream_advise_unbuffered_and_security_headers() -> None:
    caddy = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert "/api/v1/projects/*/advise/stream" in caddy
    # Ensure /advise/stream is on the @streaming matcher line (which uses flush_interval -1)
    streaming_match = re.search(r"^[\t ]*@streaming\s+path\s+(.+)$", caddy, re.MULTILINE)
    assert streaming_match is not None
    assert "/api/v1/projects/*/advise/stream" in streaming_match.group(1)
    assert "flush_interval -1" in caddy
    for hdr in (
        "Content-Security-Policy",
        "Permissions-Policy",
        "Cross-Origin-Opener-Policy",
    ):
        assert hdr in caddy, f"Missing {hdr} in deploy/Caddyfile"
    assert "object-src 'none'" in caddy
    non_docs_match = re.search(r"^[\t ]*@non_docs\s+not\s+path\s+(.+)$", caddy, re.MULTILINE)
    assert non_docs_match is not None, "Missing @non_docs matcher in deploy/Caddyfile"
    for docs_path in ("/docs", "/redoc", "/openapi.json"):
        assert docs_path in non_docs_match.group(1)
    assert re.search(r"header\s+@non_docs\s+Content-Security-Policy\b", caddy) is not None

    nginx = (ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    advise_loc = re.search(
        r"location\s+~\s+\^/api/v1/projects/\[\^/\]\+/advise/stream\$\s*\{([^}]*)\}",
        nginx,
        re.DOTALL,
    )
    assert advise_loc is not None, "Missing unbuffered /advise/stream location block in deploy/nginx.conf"
    advise_body = advise_loc.group(1)
    assert "proxy_buffering off;" in advise_body
    assert "proxy_cache off;" in advise_body
    assert "gzip off;" in advise_body
    for hdr in (
        "Content-Security-Policy",
        "Permissions-Policy",
        "Cross-Origin-Opener-Policy",
    ):
        assert f"add_header {hdr} " in nginx, f"Missing add_header {hdr} in deploy/nginx.conf"
        assert f"proxy_hide_header {hdr};" in nginx, f"Missing proxy_hide_header {hdr} in deploy/nginx.conf"
    assert "object-src 'none'" in nginx
    docs_loc = re.search(
        r"location\s+~\s+\^/\(docs\(/oauth2-redirect\)\?\|redoc\|openapi\\\.json\)\$\s*\{([^}]*)\}",
        nginx,
        re.DOTALL,
    )
    assert docs_loc is not None, "Missing docs CSP-passthrough location block in deploy/nginx.conf"
    docs_body = docs_loc.group(1)
    assert "Content-Security-Policy" not in docs_body
    assert "add_header Strict-Transport-Security" in docs_body


def test_pyproject_and_requirements_lock_and_env_example_hygiene() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = pyproject["project"]["dependencies"]
    assert any(dep.lower().startswith("defusedxml") for dep in deps), (
        f"defusedxml missing from pyproject.toml dependencies: {deps}"
    )

    lock_path = ROOT / "requirements.lock"
    assert lock_path.is_file(), "requirements.lock must exist"
    lock_raw_bytes = lock_path.read_bytes()
    assert b"\r\n" not in lock_raw_bytes, "requirements.lock must use LF-only line endings"
    assert b"\r" not in lock_raw_bytes, "requirements.lock must not contain CR bytes"

    raw_lines = [
        line.strip()
        for line in lock_raw_bytes.decode("utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert len(raw_lines) >= 20, f"requirements.lock unexpectedly small: {len(raw_lines)} lines"
    pinned_re = re.compile(r"^[A-Za-z0-9_.\-\[\]]+==[A-Za-z0-9_.+\-]+$")
    forbidden_pkgs = {
        "pywin32",
        "pytest",
        "ruff",
        "pandas",
        "reportlab",
        "pyperclip",
        "awr",
        "scipy",
        "sklearn",
        "scikit-learn",
        "polymer-kb",
    }
    for line in raw_lines:
        assert not line.startswith(("-e", "--editable")), f"Editable entry in requirements.lock: {line}"
        assert "@" not in line and "file://" not in line.lower(), f"Direct URL/local path leak: {line}"
        assert ":\\" not in line and "/users/" not in line.lower() and "/home/" not in line.lower(), (
            f"Local path leak in requirements.lock: {line}"
        )
        assert pinned_re.match(line), f"Non-pinned entry in requirements.lock: {line!r}"
        pkg_norm = re.sub(r"[-_.]+", "-", line.split("==", 1)[0]).lower()
        assert pkg_norm not in forbidden_pkgs and not pkg_norm.startswith("pytest"), (
            f"Forbidden non-Linux/dev package in requirements.lock: {line}"
        )
    assert any(line.lower().startswith("defusedxml==") for line in raw_lines)
    assert any(line.lower().startswith("pypdfium2==") for line in raw_lines)
    assert any(line.lower().startswith("pillow==") for line in raw_lines)

    env_text = (ROOT / ".env.example").read_text(encoding="utf-8")
    env_map: dict[str, str] = {}
    for line in env_text.splitlines():
        if line.strip() and not line.strip().startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env_map[k.strip()] = v.strip()
    for required_key in (
        "BIND_HOST",
        "PG_POOL_ENABLED",
        "PG_POOL_MAX_SIZE",
        "MINIO_ACCESS_KEY",
        "MINIO_SECRET_KEY",
        "EMBEDDING_MODEL",
        "VERIFIER_BASE_URL",
        "VERIFIER_API_KEY",
        "VERIFIER_MODEL",
        "LLM_CACHE_TENANT_PREFIX",
        "GATEWAY_MAX_CONCURRENT_LLM",
        "GATEWAY_LLM_QUEUE_TIMEOUT_S",
        "GATEWAY_MCP_STATELESS_HTTP",
        "GATEWAY_CIRCUIT_BREAKER_THRESHOLD",
        "GATEWAY_CIRCUIT_BREAKER_RESET_S",
        "GATEWAY_AUDIT_LOG_FILE",
    ):
        assert required_key in env_map, f"Missing {required_key} in .env.example"
    assert env_map["GATEWAY_MAX_CONCURRENT_LLM"] == "12"
    assert env_map["GATEWAY_CIRCUIT_BREAKER_THRESHOLD"] == "5"
    assert env_map["GATEWAY_CIRCUIT_BREAKER_RESET_S"] == "30.0"


# ===========================================================================
# 4. P1-5 Transaction Safety & Wave 6D DashScopeClient Wiring Regressions
# ===========================================================================


class _PsycopgTxSimConn:
    """Simulates psycopg 3 autocommit=False IDLE -> INTRANS -> rollback() -> IDLE lifecycle."""

    def __init__(
        self,
        *,
        live_db_name: str,
        initial_status: Any = None,
        autocommit: bool = False,
        raise_on_execute: Exception | None = None,
    ) -> None:
        from psycopg.pq import TransactionStatus

        self.live_db_name = live_db_name
        self.autocommit = autocommit
        self.info = SimpleNamespace(
            transaction_status=(
                TransactionStatus.IDLE if initial_status is None else initial_status
            )
        )
        self.raise_on_execute = raise_on_execute
        self.rollback_calls = 0
        self.tx_entry_statuses: list[Any] = []

    def cursor(self, **_kwargs: Any) -> Any:
        from psycopg.pq import TransactionStatus

        conn = self

        class _Cur:
            def __enter__(self) -> Self:
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

            def execute(self, sql: str, _params: Any = None) -> Self:
                if not conn.autocommit and conn.info.transaction_status == TransactionStatus.IDLE:
                    conn.info.transaction_status = TransactionStatus.INTRANS
                if conn.raise_on_execute is not None:
                    if not conn.autocommit:
                        conn.info.transaction_status = TransactionStatus.INERROR
                    raise conn.raise_on_execute
                self._rows = [{"db_name": conn.live_db_name}] if "current_database" in sql else []
                return self

            def fetchone(self) -> Any:
                return self._rows[0] if self._rows else None

        return _Cur()

    def rollback(self) -> None:
        from psycopg.pq import TransactionStatus

        self.rollback_calls += 1
        self.info.transaction_status = TransactionStatus.IDLE

    def transaction(self) -> Any:
        conn = self

        class _Tx:
            def __enter__(self) -> Self:
                conn.tx_entry_statuses.append(conn.info.transaction_status)
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

        return _Tx()


def test_live_current_database_rolls_back_idle_connection_on_allow_and_block() -> None:
    from psycopg.pq import TransactionStatus

    settings = _hidden_dsn_settings()

    # 1) Allowed DB: IDLE -> SELECT -> rollback -> IDLE, so conn.transaction() starts top-level
    conn_allowed = _PsycopgTxSimConn(live_db_name="isolated_eval_db")
    blocked_allowed = workflows_mod._check_conn_frozen_v1_write(
        conn_allowed,
        allow_v1_write=False,
        settings=settings,
    )
    assert blocked_allowed is None
    assert conn_allowed.rollback_calls == 1
    assert conn_allowed.info.transaction_status == TransactionStatus.IDLE

    # 2) Blocked frozen DB (409): IDLE -> SELECT -> rollback -> IDLE (no INTRANS leak!)
    conn_blocked = _PsycopgTxSimConn(live_db_name="polymer_kb")
    blocked_resp = workflows_mod._check_conn_frozen_v1_write(
        conn_blocked,
        allow_v1_write=False,
        settings=settings,
    )
    assert blocked_resp is not None
    assert blocked_resp.status_code == 409
    assert conn_blocked.rollback_calls == 1
    assert conn_blocked.info.transaction_status == TransactionStatus.IDLE

    # 3) Already INTRANS connection must NOT be rolled back (preserve outer caller tx)
    conn_intrans = _PsycopgTxSimConn(
        live_db_name="isolated_eval_db",
        initial_status=TransactionStatus.INTRANS,
    )
    assert (
        workflows_mod._check_conn_frozen_v1_write(
            conn_intrans,
            allow_v1_write=False,
            settings=settings,
        )
        is None
    )
    assert conn_intrans.rollback_calls == 0
    assert conn_intrans.info.transaction_status == TransactionStatus.INTRANS

    # 4) autocommit=True connection must NOT be rolled back
    conn_auto = _PsycopgTxSimConn(
        live_db_name="isolated_eval_db",
        autocommit=True,
    )
    assert (
        workflows_mod._check_conn_frozen_v1_write(
            conn_auto,
            allow_v1_write=False,
            settings=settings,
        )
        is None
    )
    assert conn_auto.rollback_calls == 0

    # 5) End-to-end route: conn.transaction() is entered while IDLE (not nested SAVEPOINT)
    conn_route = _PsycopgTxSimConn(live_db_name="isolated_eval_db")
    stub_clone = CloneRunResponse(
        project_code="pa66_fr_demo",
        parent_run_code="Run-01",
        new_run_code="Run-04",
        scope_tag="project:pa66_fr_demo",
        dry_run=False,
        valid=True,
        runs_imported=1,
    )
    app = _build_combined_app(_HiddenDsnFakeService(conn_route))
    with (
        patch.object(workflows_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "get_settings", return_value=settings),
        patch.object(wave6d_mod, "clone_and_commit_run", return_value=stub_clone),
        TestClient(app) as client,
    ):
        resp = client.post(
            "/api/v1/projects/pa66_fr_demo/runs/clone",
            headers={"X-API-Key": "key-reviewer"},
            json={
                "parent_run_code": "Run-01",
                "new_run_code": "Run-04",
                "dry_run": False,
                "allow_v1_write": False,
            },
        )
    assert resp.status_code == 200
    assert conn_route.rollback_calls == 1
    assert conn_route.tx_entry_statuses == [TransactionStatus.IDLE]


def test_current_conn_db_name_propagates_programming_error_on_real_psycopg_conn() -> None:
    from psycopg import ProgrammingError
    from psycopg.pq import TransactionStatus

    class _RealPsycopgConnFake(_PsycopgTxSimConn):
        pass

    # Mark class as coming from the psycopg module to match real psycopg connections
    _RealPsycopgConnFake.__module__ = "psycopg.connection"

    real_pg_conn = _RealPsycopgConnFake(
        live_db_name="polymer_kb",
        raise_on_execute=ProgrammingError("permission denied for function current_database"),
    )
    with pytest.raises(ProgrammingError, match="permission denied"):
        workflows_mod._current_conn_db_name(real_pg_conn)
    assert real_pg_conn.rollback_calls == 1
    assert real_pg_conn.info.transaction_status == TransactionStatus.IDLE

    # Non-psycopg test fake still gracefully falls back to ""
    non_pg_fake = _PsycopgTxSimConn(
        live_db_name="polymer_kb",
        raise_on_execute=ProgrammingError("fake"),
    )
    assert workflows_mod._current_conn_db_name(non_pg_fake) == ""
    assert non_pg_fake.rollback_calls == 1
    assert non_pg_fake.info.transaction_status == TransactionStatus.IDLE


def test_wave6d_optional_llm_extractor_wires_tenant_and_circuit_breaker(tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    class _CapturingClient:
        def __init__(self, cache_dir: Any, **kwargs: Any) -> None:
            captured["cache_dir"] = cache_dir
            captured.update(kwargs)
            self.closed = False

        def close(self) -> None:
            self.closed = True

    custom_settings = SimpleNamespace(
        dashscope_api_key="sk-test-123",
        dashscope_base_url="https://example.invalid/v1",
        llm_cache_dir=tmp_path,
        llm_cache_tenant_prefix="tenant-a",
        gateway_circuit_breaker_threshold=7,
        gateway_circuit_breaker_reset_s=45.0,
    )
    bare_service = SimpleNamespace()
    with (
        patch.object(wave6d_mod, "get_settings", return_value=custom_settings),
        patch("polymer_kb.clients.dashscope.DashScopeClient", _CapturingClient),
        patch.object(wave6d_mod, "dashscope_report_draft_extractor", return_value=lambda a, b: "{}"),
        wave6d_mod._optional_llm_extractor(bare_service, use_llm=True) as extractor,
    ):
        assert callable(extractor)
    assert captured["tenant_prefix"] == "tenant-a"
    assert captured["circuit_breaker_threshold"] == 7
    assert captured["circuit_breaker_reset_s"] == 45.0
