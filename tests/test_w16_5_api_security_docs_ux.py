"""Wave 16.5 Slice 2 tests: lifecycle 409 mapping, MCP/Auth hardening, backup checks, docs sync."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from polymer_kb.api import document_lifecycle as document_lifecycle_mod
from polymer_kb.api import review_api as review_api_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import (
    _AUTH_EXEMPT_GET_PATHS,
    AuthPolicy,
    AuthPrincipal,
    validate_public_bind_policy,
)
from polymer_kb.mcp import server as mcp_server_mod

ROOT = Path(__file__).resolve().parents[1]
BACKUP_SCRIPT = ROOT / "scripts" / "backup_pg_milvus.ps1"


class _FakeTxConn:
    def __init__(self, handler=None) -> None:
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.tx_entered = 0
        self.tx_exited_with_exc: BaseException | None = None
        self._handler = handler

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def transaction(self) -> Any:
        parent = self

        class _Tx:
            def __enter__(self) -> Self:
                parent.tx_entered += 1
                return self

            def __exit__(self, exc_type: object, exc: BaseException | None, tb: object) -> bool:
                parent.tx_exited_with_exc = exc
                return False

        return _Tx()

    def cursor(self, row_factory=None) -> Any:
        conn = self

        class _Cursor:
            def __init__(self) -> None:
                self._rows: list[Any] = []
                self.rowcount = 1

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


def _make_api_key_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-reviewer-pub": AuthPrincipal(
                caller_id="alice-reviewer",
                role="reviewer",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
                auth_method="api_key",
            ),
            "key-oidc-rev": AuthPrincipal(
                caller_id="oidc-bob@corp.example",
                role="reviewer",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
                auth_method="oidc",
            ),
        },
    )


def test_review_queue_limit_200_allowed_and_201_rejected() -> None:
    def handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "COUNT(*)" in sql:
            return [{"total": 0}]
        return []

    conn = _FakeTxConn(handler)
    service = SimpleNamespace(_database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_isolated")
    app = create_app(service, auth_policy=_make_api_key_policy())
    client = TestClient(app)

    with patch.object(review_api_mod, "_service_connection", lambda _svc: conn):
        ok_resp = client.get(
            "/api/v1/review/queue?caller_scope_filter=public&limit=200",
            headers={"X-API-Key": "key-reviewer-pub"},
        )
        bad_resp = client.get(
            "/api/v1/review/queue?caller_scope_filter=public&limit=201",
            headers={"X-API-Key": "key-reviewer-pub"},
        )

    assert ok_resp.status_code == 200
    assert ok_resp.json()["limit"] == 200
    assert bad_resp.status_code == 422


def test_delete_document_reraises_unexpected_value_error_and_records_sync_warnings() -> None:
    def handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db": "polymer_kb_isolated"}]
        if "FROM raw_documents" in sql:
            return [{"doc_id": params["doc_id"], "scope_tag": "public"}]
        if "COUNT(*)" in sql:
            return [{"cnt": 0}]
        return []

    conn = _FakeTxConn(handler)
    service = SimpleNamespace(
        _database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_isolated",
        _retriever=SimpleNamespace(index_store=object(), embed_fn=lambda texts: []),
    )
    app = create_app(service, auth_policy=_make_api_key_policy())
    client = TestClient(app, raise_server_exceptions=False)

    # 1) Non-protected ValueError must NOT be misclassified as 409 EXPERT_PROPERTY_PROTECTED.
    with (
        patch.object(document_lifecycle_mod, "_service_connection", lambda _svc: conn),
        patch.object(
            document_lifecycle_mod,
            "retire_document_for_deletion",
            side_effect=ValueError("unexpected internal parsing invariant error"),
        ),
    ):
        resp_500 = client.delete(
            "/api/v1/documents/doc_bug?caller_scope_filter=public",
            headers={"X-API-Key": "key-reviewer-pub"},
        )
    assert resp_500.status_code == 500

    # 2) sync=True must record worker failed_chunks / errors into warnings.
    class _ErrWorker:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def drain(self, *, doc_ids: list[str]) -> Any:
            return SimpleNamespace(
                deleted_parsed_chunks=2,
                deleted_property_cards=0,
                upserted_property_cards=0,
                failed_chunks=1,
                errors=["milvus delete partial timeout"],
            )

    with (
        patch.object(document_lifecycle_mod, "_service_connection", lambda _svc: conn),
        patch.object(
            document_lifecycle_mod,
            "retire_document_for_deletion",
            return_value={
                "already_retired": False,
                "retired_blocks": 2,
                "superseded_properties": 0,
                "deleted_parsed_chunk_events": 2,
                "deleted_property_card_events": 0,
                "touched_peer_cards": (),
            },
        ),
        patch("polymer_kb.sync.worker.MilvusSyncWorker", _ErrWorker),
    ):
        resp_ok = client.delete(
            "/api/v1/documents/doc_warn?caller_scope_filter=public&sync=true",
            headers={"X-API-Key": "key-reviewer-pub"},
        )
    assert resp_ok.status_code == 200
    assert any("milvus delete partial timeout" in w for w in resp_ok.json()["warnings"])


def test_validate_public_bind_policy_preserves_literal_plus_in_redis_password() -> None:
    # 'a+b+c' is < 8 chars; '+++++++a' has literal '+' chars that unquote_plus would turn to spaces.
    # Specifically '+++++++!' (8 chars) stays 8 chars with 2 distinct chars; '+++++++' stays rejected.
    validate_public_bind_policy(
        host="127.0.0.1",
        auth_mode="api_key",
        database_url="postgresql://polymer:Str0ng_Pg!2026@127.0.0.1:5432/db",
        pg_password="Str0ng_Pg!2026",
        deployment_profile="production",
        has_auth_credentials=True,
        trusted_proxies="127.0.0.1/32",
        minio_secret_key="Str0ng_M1n!o_2026",
        redis_url="rediss://:+++++++a@redis.example.com:6379/0",
        redis_require_tls=True,
        workers=2,
    )
    with pytest.raises(ValueError, match="weak Redis URL password"):
        validate_public_bind_policy(
            host="127.0.0.1",
            auth_mode="api_key",
            database_url="postgresql://polymer:Str0ng_Pg!2026@127.0.0.1:5432/db",
            pg_password="Str0ng_Pg!2026",
            deployment_profile="production",
            has_auth_credentials=True,
            trusted_proxies="127.0.0.1/32",
            minio_secret_key="Str0ng_M1n!o_2026",
            redis_url="rediss://:+++++++@redis.example.com:6379/0",
            redis_require_tls=True,
            workers=2,
        )


def test_delete_document_maps_protected_expert_value_error_to_409_envelope() -> None:
    def handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db": "polymer_kb_isolated"}]
        if "FROM raw_documents" in sql:
            return [{"doc_id": params["doc_id"], "scope_tag": "public"}]
        if "COUNT(*)" in sql:
            return [{"cnt": 2}]
        return []

    conn = _FakeTxConn(handler)
    service = SimpleNamespace(_database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_isolated")
    app = create_app(service, auth_policy=_make_api_key_policy())
    client = TestClient(app, raise_server_exceptions=False)

    with (
        patch.object(document_lifecycle_mod, "_service_connection", lambda _svc: conn),
        patch.object(
            document_lifecycle_mod,
            "retire_document_for_deletion",
            side_effect=ValueError(
                "cannot retire doc_id='doc_exp' with active expert_verified/approved "
                "properties [p1] when force_supersede_expert=False"
            ),
        ),
    ):
        resp = client.delete(
            "/api/v1/documents/doc_exp?caller_scope_filter=public",
            headers={"X-API-Key": "key-reviewer-pub"},
        )

    assert resp.status_code == 409
    body = resp.json()
    assert body["error"]["code"] == "EXPERT_PROPERTY_PROTECTED"
    assert "expert_verified" in body["error"]["message"]
    assert body["error"]["request_id"]
    assert conn.tx_entered == 1
    assert isinstance(conn.tx_exited_with_exc, ValueError)


def test_mcp_http_forwards_redis_and_workers_to_bind_policy() -> None:
    captured: dict[str, Any] = {}

    def fake_validate(**kwargs: Any) -> None:
        captured.update(kwargs)
        raise ValueError("blocked_by_policy")

    fake_settings = SimpleNamespace(
        gateway_auth_mode="api_key",
        gateway_allow_insecure_public_bind=False,
        database_url="postgresql://polymer:Str0ng_Pg!2026@127.0.0.1:5432/polymer_kb",
        pg_password="Str0ng_Pg!2026",
        gateway_deployment_profile="production",
        gateway_trusted_proxies="127.0.0.1/32",
        minio_secret_key="Str0ng_M1n!o_2026",
        gateway_redis_url="redis://:Str0ng_R3d!s_2026@redis.internal.example:6379/0",
        gateway_redis_require_tls="strict",
        gateway_workers=2,
        gateway_api_keys_json="",
        gateway_api_keys_file=None,
    )
    fake_policy = SimpleNamespace(has_credentials=True)

    with (
        patch.object(mcp_server_mod, "resolve_profile_target", return_value=object()),
        patch.object(mcp_server_mod, "get_settings", return_value=fake_settings),
        patch.object(mcp_server_mod.AuthPolicy, "from_settings", return_value=fake_policy),
        patch.object(mcp_server_mod, "validate_public_bind_policy", side_effect=fake_validate),
    ):
        rc = mcp_server_mod.main(
            ["--transport", "http", "--host", "127.0.0.1", "--port", "8001"]
        )

    assert rc == 2
    assert captured["redis_url"] == fake_settings.gateway_redis_url
    assert captured["redis_require_tls"] == "strict"
    assert captured["workers"] == 2


@pytest.mark.parametrize(
    "weak_pw",
    [
        "12345678",
        "123456789",
        "1234567890",
        "password123",
        "PASSWORD123",
        "admin123",
        "qwerty123",
        "redis1234",
        "changeme",
        "changeme123",
        "polymer_local_dev",
        "aaaaaaaa",
        "0000000000",
    ],
)
def test_validate_public_bind_policy_rejects_weak_redis_passwords(weak_pw: str) -> None:
    with pytest.raises(ValueError, match="weak Redis URL password"):
        validate_public_bind_policy(
            host="127.0.0.1",
            auth_mode="api_key",
            database_url="postgresql://polymer:Str0ng_Pg!2026@127.0.0.1:5432/db",
            pg_password="Str0ng_Pg!2026",
            deployment_profile="production",
            has_auth_credentials=True,
            trusted_proxies="127.0.0.1/32",
            minio_secret_key="Str0ng_M1n!o_2026",
            redis_url=f"rediss://:{weak_pw}@redis.example.com:6379/0",
            redis_require_tls=True,
            workers=2,
        )


def test_validate_public_bind_policy_accepts_strong_redis_password() -> None:
    validate_public_bind_policy(
        host="127.0.0.1",
        auth_mode="api_key",
        database_url="postgresql://polymer:Str0ng_Pg!2026@127.0.0.1:5432/db",
        pg_password="Str0ng_Pg!2026",
        deployment_profile="production",
        has_auth_credentials=True,
        trusted_proxies="127.0.0.1/32",
        minio_secret_key="Str0ng_M1n!o_2026",
        redis_url="rediss://:R3d1s_Pr0d_Str0ng_2026@redis.example.com:6379/0",
        redis_require_tls=True,
        workers=2,
    )


def test_batch_decide_binds_authenticated_reviewer_and_blocks_spoofing() -> None:
    def handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db": "polymer_kb_isolated"}]
        if "FROM review_queue q" in sql:
            return [
                {
                    "review_id": 101,
                    "prop_id": "prop_101",
                    "status": "open",
                    "doc_id": "doc_101",
                    "scope_tag": "public",
                    "grade_id": "g1",
                    "property_name_std": "tensile_strength",
                }
            ]
        return []

    conn = _FakeTxConn(handler)
    notes: list[str] = []

    def fake_approve(_conn: Any, _prop_id: str, **kwargs: Any) -> Any:
        notes.append(str(kwargs.get("reviewer_note", "")))
        return SimpleNamespace(summary=SimpleNamespace(touched_cards=()))

    service = SimpleNamespace(_database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_isolated")
    app = create_app(service, auth_policy=_make_api_key_policy())
    client = TestClient(app)

    with (
        patch.object(review_api_mod, "_service_connection", lambda _svc: conn),
        patch.object(review_api_mod, "approve_property", side_effect=fake_approve),
    ):
        resp = client.post(
            "/api/v1/review-queue/batch-decide",
            headers={"X-API-Key": "key-reviewer-pub"},
            json={
                "review_ids": [101],
                "action": "approve",
                "reviewer_id": "spoofed-impostor",
                "note": "verified ok",
            },
        )

    assert resp.status_code == 200
    assert notes == ["[alice-reviewer] verified ok"]
    assert "spoofed-impostor" not in notes[0]


def test_batch_decide_allows_body_reviewer_id_only_in_anonymous_none_mode() -> None:
    def handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db": "polymer_kb_isolated"}]
        if "FROM review_queue q" in sql:
            return [
                {
                    "review_id": 201,
                    "prop_id": "prop_201",
                    "status": "open",
                    "doc_id": "doc_201",
                    "scope_tag": "public",
                    "grade_id": "g1",
                    "property_name_std": "tensile_strength",
                }
            ]
        return []

    conn = _FakeTxConn(handler)
    notes: list[str] = []

    def fake_approve(_conn: Any, _prop_id: str, **kwargs: Any) -> Any:
        notes.append(str(kwargs.get("reviewer_note", "")))
        return SimpleNamespace(summary=SimpleNamespace(touched_cards=()))

    service = SimpleNamespace(_database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_isolated")
    app = create_app(service, auth_policy=AuthPolicy(mode="none"))
    client = TestClient(app)

    with (
        patch.object(review_api_mod, "_service_connection", lambda _svc: conn),
        patch.object(review_api_mod, "approve_property", side_effect=fake_approve),
    ):
        resp = client.post(
            "/api/v1/review-queue/batch-decide",
            json={
                "review_ids": [201],
                "action": "approve",
                "reviewer_id": "local-dev-user",
                "note": "local check",
            },
        )

    assert resp.status_code == 200
    assert notes == ["[local-dev-user] local check"]


def test_batch_decide_sync_does_not_count_doc_when_worker_returns_errors() -> None:
    def handler(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "current_database()" in sql:
            return [{"db": "polymer_kb_isolated"}]
        if "FROM review_queue q" in sql:
            return [
                {
                    "review_id": 301,
                    "prop_id": "prop_301",
                    "status": "open",
                    "doc_id": "doc_err",
                    "scope_tag": "public",
                    "grade_id": "g1",
                    "property_name_std": "tensile_strength",
                },
                {
                    "review_id": 302,
                    "prop_id": "prop_302",
                    "status": "open",
                    "doc_id": "doc_ok",
                    "scope_tag": "public",
                    "grade_id": "g1",
                    "property_name_std": "tensile_modulus",
                },
            ]
        return []

    conn = _FakeTxConn(handler)
    fake_retriever = SimpleNamespace(index_store=object(), embed_fn=lambda texts: [])
    service = SimpleNamespace(
        _database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_isolated",
        _retriever=fake_retriever,
    )

    class _FakeWorker:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def drain(self, *, doc_ids: list[str]) -> Any:
            if doc_ids == ["doc_err"]:
                return SimpleNamespace(failed_chunks=0, errors=["milvus transient timeout"])
            return SimpleNamespace(failed_chunks=0, errors=[])

    app = create_app(service, auth_policy=_make_api_key_policy())
    client = TestClient(app)

    with (
        patch.object(review_api_mod, "_service_connection", lambda _svc: conn),
        patch.object(
            review_api_mod,
            "approve_property",
            return_value=SimpleNamespace(summary=SimpleNamespace(touched_cards=())),
        ),
        patch("polymer_kb.sync.worker.MilvusSyncWorker", _FakeWorker),
    ):
        resp = client.post(
            "/api/v1/review-queue/batch-decide",
            headers={"X-API-Key": "key-reviewer-pub"},
            json={"review_ids": [301, 302], "action": "approve", "sync": True},
        )

    assert resp.status_code == 200
    body = resp.json()
    assert body["synced_docs"] == 1
    assert any("milvus transient timeout" in w for w in body["warnings"])


@pytest.mark.parametrize(
    "bad_col",
    ["-evil", "bad name", "col;rm -rf", "col$1", "col.name", "col-name", "123leading"],
)
def test_backup_script_rejects_invalid_milvus_collection(bad_col: str) -> None:
    proc = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(BACKUP_SCRIPT),
            "-DryRun",
            "-MilvusCollection",
            bad_col,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode != 0
    assert "Invalid MilvusCollection identifier" in (proc.stderr + proc.stdout)


def test_backup_script_rejects_c_drive_reparse_ancestor_and_verifies_cache_hash() -> None:
    sandbox = ROOT / ".venv" / f"_w16_5_backup_test_{uuid.uuid4().hex[:8]}"
    target = sandbox / "target"
    cache = sandbox / "cache"
    target.mkdir(parents=True)
    cache.mkdir(parents=True)
    try:
        sample = cache / "sample.json"
        sample.write_bytes(b'{"ok":true}')
        sample_sha = hashlib.sha256(sample.read_bytes()).hexdigest()

        # 1a) Simulate a multi-hop Junction chain D:\...\target -> D:\...\hop -> C:\Windows\Temp.
        hop = sandbox / "hop"
        hop.mkdir(parents=True)
        link_ps = f"""
$ErrorActionPreference = 'Stop'
$realGetItem = Get-Command Get-Item -CommandType Cmdlet
function Get-Item {{
    param([string]$LiteralPath, [switch]$Force, [string]$ErrorAction)
    if ($LiteralPath -eq '{target}') {{
        return [PSCustomObject]@{{
            LinkType = 'Junction'
            Target = @('{hop}')
            Attributes = [System.IO.FileAttributes]::Directory -bor [System.IO.FileAttributes]::ReparsePoint
        }}
    }}
    if ($LiteralPath -eq '{hop}') {{
        return [PSCustomObject]@{{
            LinkType = 'SymbolicLink'
            Target = @('C:\\Windows\\Temp')
            Attributes = [System.IO.FileAttributes]::Directory -bor [System.IO.FileAttributes]::ReparsePoint
        }}
    }}
    return & $realGetItem @PSBoundParameters
}}
& '{BACKUP_SCRIPT}' -DryRun -TargetDir '{target}'
"""
        proc_link = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", link_ps],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc_link.returncode != 0
        assert "symlink/junction" in (proc_link.stderr + proc_link.stdout).lower()

        # 1b) Simulate unverifiable Volume GUID reparse target.
        vol_ps = f"""
$ErrorActionPreference = 'Stop'
$realGetItem = Get-Command Get-Item -CommandType Cmdlet
function Get-Item {{
    param([string]$LiteralPath, [switch]$Force, [string]$ErrorAction)
    if ($LiteralPath -eq '{target}') {{
        return [PSCustomObject]@{{
            LinkType = 'Junction'
            Target = @('\\\\?\\Volume{{11111111-2222-3333-4444-555555555555}}\\')
            Attributes = [System.IO.FileAttributes]::Directory -bor [System.IO.FileAttributes]::ReparsePoint
        }}
    }}
    return & $realGetItem @PSBoundParameters
}}
& '{BACKUP_SCRIPT}' -DryRun -TargetDir '{target}'
"""
        proc_vol = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", vol_ps],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert proc_vol.returncode != 0
        assert "volume guid" in (proc_vol.stderr + proc_vol.stdout).lower()

        # 2) Simulate corrupted Copy-Item in -IncludeParsedCache and verify SHA-256 check throws.
        dump_sha = hashlib.sha256(b"stub-dump").hexdigest()
        corrupt_ps = f"""
$ErrorActionPreference = 'Stop'
function docker {{
    param([Parameter(ValueFromRemainingArguments=$true)]$ArgsList)
    $joined = $ArgsList -join ' '
    if ($joined -match 'pg_dump') {{
        $global:LASTEXITCODE = 0
        return
    }}
    if ($joined -match 'pg_restore --list') {{
        $global:LASTEXITCODE = 0
        Write-Output '123; 0 1 TABLE public raw_documents polymer'
        return
    }}
    if ($joined -match 'sha256sum') {{
        $global:LASTEXITCODE = 0
        Write-Output '{dump_sha}  /tmp/x.dump'
        return
    }}
    if ($joined -match '^cp ') {{
        $dest = $ArgsList[-1]
        [System.IO.File]::WriteAllText($dest, 'stub-dump')
        $global:LASTEXITCODE = 0
        return
    }}
    $global:LASTEXITCODE = 0
}}
function Copy-Item {{
    param([string]$LiteralPath, [string]$Destination, [switch]$Force)
    [System.IO.File]::WriteAllText($Destination, 'CORRUPTED')
}}
& '{BACKUP_SCRIPT}' -TargetDir '{target}' -ParsedCacheDir '{cache}' -IncludeParsedCache
"""
        proc_corrupt = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", corrupt_ps],
            check=False,
            capture_output=True,
            text=True,
            timeout=25,
        )
        assert proc_corrupt.returncode != 0
        out_corrupt = proc_corrupt.stderr + proc_corrupt.stdout
        assert "ParsedCache copy integrity mismatch" in out_corrupt
        assert sample_sha in out_corrupt
    finally:
        shutil.rmtree(sandbox, ignore_errors=True)


def test_docs_and_openapi_counts_aligned() -> None:
    app = create_app(SimpleNamespace(), auth_policy=AuthPolicy(mode="none"))
    client = TestClient(app)
    pub_spec = client.get("/openapi.json").json()
    full_spec = client.get("/openapi-full.json").json()
    assert pub_spec["info"]["version"] == "2.0.0"
    assert full_spec["info"]["version"] == "2.0.0"
    pub_paths = pub_spec["paths"]
    full_paths = full_spec["paths"]
    assert len(pub_paths) == 12
    assert len(full_paths) == 23
    op_count = sum(
        1
        for methods in full_paths.values()
        for m in methods
        if m.lower() in {"get", "post", "put", "patch", "delete", "options", "head", "trace"}
    )
    assert op_count == 23

    gw = (ROOT / "docs" / "GATEWAY_GUIDE.md").read_text(encoding="utf-8")
    assert "30+ 条" not in gw
    assert "30+ 完整业务路由" not in gw
    assert "36 路径" not in gw
    assert "12 条纯 RAG 核心路径" in gw
    assert "25 条完整路径" in gw
    assert "27 条显式路由" in gw
    assert "默认关闭 OpenAI 兼容时为 23 条" in gw
    for p in sorted(_AUTH_EXEMPT_GET_PATHS):
        assert f"`{p}`" in gw
    for doc_path in ("/docs", "/redoc", "/openapi.json", "/docs-full", "/openapi-full.json"):
        assert doc_path in gw
    assert "均强制鉴权" in gw
    assert "api_key / oidc" not in gw
    assert "api_key` 模式（支持 API Key 与 OIDC JWT）" in gw
    assert "`/docs/oauth2-redirect`" not in gw

    changelog = (ROOT / "docs" / "OPTIMIZATION_CHANGELOG.md").read_text(encoding="utf-8")
    assert "待独立毒舌复审终审" not in changelog
    assert "待独立 `Helium (XHigh)` 毒舌复审终审" not in changelog
    assert "9674cca" in changelog
    assert "31254d8" in changelog
    assert "Toxic-Reviewer-W16 VERDICT: PASS" in changelog
    assert "W16.5-01" in changelog
