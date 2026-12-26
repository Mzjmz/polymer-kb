"""Wave 16 Slice 2 tests: infra fail-closed, CLI param parity, backup DR guards, docs sync."""

from __future__ import annotations

import importlib
import inspect
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from polymer_kb.api.app import create_app as api_create_app
from polymer_kb.api.auth import validate_public_bind_policy
from polymer_kb.cli import _build_serve_app_kwargs
from polymer_kb.cli import create_app as cli_create_app
from polymer_kb.config import Settings
from polymer_kb.runtime import ProfileTarget

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_BASE = ROOT / "docker-compose.yml"
COMPOSE_GATEWAY = ROOT / "docker-compose.gateway.yml"
BACKUP_SCRIPT = ROOT / "scripts" / "backup_pg_milvus.ps1"


def _prod_base_kwargs() -> dict[str, Any]:
    return {
        "host": "127.0.0.1",
        "auth_mode": "api_key",
        "deployment_profile": "production",
        "pg_password": "StrongUniquePgPassword!2026",
        "minio_secret_key": "StrongUniqueMinioSecret!2026",
        "has_auth_credentials": True,
        "trusted_proxies": "127.0.0.1/32",
    }


def test_config_w16_new_settings_defaults_and_overrides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    defaults = Settings(_env_file=None)
    assert defaults.gateway_reject_pypdf_fallback is False
    assert defaults.gateway_redis_require_tls is True

    overridden = Settings(
        _env_file=None,
        gateway_reject_pypdf_fallback=True,
        gateway_redis_require_tls=False,
    )
    assert overridden.gateway_reject_pypdf_fallback is True
    assert overridden.gateway_redis_require_tls is False

    # String env variants including 'strict' must load cleanly without Pydantic bool conflict
    for raw_val, expected in (
        ("strict", "strict"),
        (" STRICT ", "strict"),
        ("true", True),
        ("1", True),
        ("false", False),
        ("0", False),
        ("", True),
    ):
        monkeypatch.setenv("GATEWAY_REDIS_REQUIRE_TLS", raw_val)
        loaded = Settings(_env_file=None)
        assert loaded.gateway_redis_require_tls == expected

    # 'strict' loaded from Settings propagates into validate_public_bind_policy and rejects localhost
    monkeypatch.setenv("GATEWAY_REDIS_REQUIRE_TLS", "strict")
    strict_cfg = Settings(_env_file=None)
    assert strict_cfg.gateway_redis_require_tls == "strict"
    with pytest.raises(ValueError, match="GATEWAY_REDIS_REQUIRE_TLS=strict"):
        validate_public_bind_policy(
            **_prod_base_kwargs(),
            redis_url="redis://:StrongUniqueRedisPass!2026@localhost:6379/0",
            redis_require_tls=strict_cfg.gateway_redis_require_tls,
        )

    # Unknown value fails closed
    monkeypatch.setenv("GATEWAY_REDIS_REQUIRE_TLS", "invalid_mode")
    with pytest.raises(ValueError, match="Invalid GATEWAY_REDIS_REQUIRE_TLS"):
        Settings(_env_file=None)


def test_cli_create_app_signature_covers_all_api_create_app_params() -> None:
    api_params = list(inspect.signature(api_create_app).parameters)
    cli_params = list(inspect.signature(cli_create_app).parameters)
    missing = [name for name in api_params if name not in cli_params]
    assert not missing, f"cli.create_app is missing parameters from api.app.create_app: {missing}"


def test_cli_create_app_forwards_all_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    def _fake_api_create_app(service: Any = None, **kwargs: Any) -> str:
        captured["service"] = service
        captured.update(kwargs)
        return "ok"

    app_mod = importlib.import_module("polymer_kb.api.app")
    monkeypatch.setattr(app_mod, "create_app", _fake_api_create_app)

    sentinel_service = object()
    sent_kwargs: dict[str, Any] = {
        "ui_profile": "stress100",
        "ui_db_name": "polymer_kb_stress100",
        "ui_collection_name": "polymer_knowledge_chunks_stress100_v2",
        "auth_policy": object(),
        "enable_mcp_http": False,
        "enable_openai_compat": True,
        "cors_origins": ("https://portal.example.com",),
        "max_concurrent_llm": 6,
        "llm_queue_timeout_s": 12.5,
        "max_queue_depth": 32,
        "llm_rate_limit_per_min": 60,
        "llm_rate_limit_burst": 10,
        "trusted_proxies": "127.0.0.1/32",
        "redis_url": "rediss://:StrongUniqueRedisPass!2026@redis.example.com:6380/0",
        "metrics_registry": object(),
        "audit_log_enabled": True,
        "audit_log_per_worker": True,
        "mcp_stateless_http": False,
        "web_dist_dir": "web/dist",
        "probe_token": "probe-tok",
        "probe_allow_cidrs": "127.0.0.1/32",
        "metrics_token": "metrics-tok",
        "feedback_rate_limit_per_min": 15,
        "upload_reap_interval_s": 30.0,
        "upload_shutdown_timeout_s": 10.0,
        "outbox_bg_sync_enabled": True,
        "outbox_bg_sync_interval_s": 7.5,
    }
    res = cli_create_app(sentinel_service, **sent_kwargs)  # type: ignore[arg-type]
    assert res == "ok"
    assert captured["service"] is sentinel_service
    for key, expected in sent_kwargs.items():
        assert captured[key] == expected, f"Dropped or altered kwarg {key!r}"


def test_build_serve_app_kwargs_includes_w16_and_w14_ops_params() -> None:
    settings = Settings(
        _env_file=None,
        gateway_probe_token="probe-secret",
        gateway_probe_allow_cidrs="10.0.0.0/8",
        gateway_metrics_token="metrics-secret",
        gateway_feedback_rate_limit_per_min=12,
        gateway_upload_reap_interval_s=45.0,
        gateway_upload_shutdown_timeout_s=20.0,
        gateway_outbox_bg_sync_enabled=True,
        gateway_outbox_bg_sync_interval_s=9.0,
        gateway_audit_log_per_worker=True,
    )
    target = ProfileTarget(
        profile="stress100",
        db_name="polymer_kb_stress100",
        collection_name="polymer_knowledge_chunks_stress100_v2",
        database_url="postgresql://polymer:pass@127.0.0.1:5432/polymer_kb_stress100",
    )
    built = _build_serve_app_kwargs(
        target,
        settings,
        auth_policy=object(),
        enable_mcp=True,
        enable_openai=False,
    )
    assert built["probe_token"] == "probe-secret"
    assert built["probe_allow_cidrs"] == "10.0.0.0/8"
    assert built["metrics_token"] == "metrics-secret"
    assert built["feedback_rate_limit_per_min"] == 12
    assert built["upload_reap_interval_s"] == 45.0
    assert built["upload_shutdown_timeout_s"] == 20.0
    assert built["outbox_bg_sync_enabled"] is True
    assert built["outbox_bg_sync_interval_s"] == 9.0
    assert built["audit_log_per_worker"] is True


def test_production_redis_tls_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    base = _prod_base_kwargs()
    monkeypatch.delenv("GATEWAY_REDIS_REQUIRE_TLS", raising=False)

    # Same-stack / loopback hosts allowed with plaintext redis:// by default
    for local_url in (
        "redis://:StrongUniqueRedisPass!2026@localhost:6379/0",
        "redis://:StrongUniqueRedisPass!2026@127.0.0.1:6379/0",
        "redis://:StrongUniqueRedisPass!2026@[::1]:6379/0",
        "redis://:StrongUniqueRedisPass!2026@redis:6379/0",
        "redis://:StrongUniqueRedisPass!2026@polymer-kb-redis:6379/0",
    ):
        validate_public_bind_policy(**base, redis_url=local_url)

    # Remote / non-local host rejected with plaintext redis:// by default
    for remote_url in (
        "redis://:StrongUniqueRedisPass!2026@redis.internal.corp:6379/0",
        "redis://:StrongUniqueRedisPass!2026@10.20.30.40:6379/0",
    ):
        with pytest.raises(ValueError, match="rediss://"):
            validate_public_bind_policy(**base, redis_url=remote_url)

    # Explicit false allows plaintext to remote host
    validate_public_bind_policy(
        **base,
        redis_url="redis://:StrongUniqueRedisPass!2026@10.20.30.40:6379/0",
        redis_require_tls=False,
    )
    monkeypatch.setenv("GATEWAY_REDIS_REQUIRE_TLS", "false")
    validate_public_bind_policy(
        **base,
        redis_url="redis://:StrongUniqueRedisPass!2026@10.20.30.40:6379/0",
    )

    # strict rejects even same-stack plaintext redis://
    monkeypatch.setenv("GATEWAY_REDIS_REQUIRE_TLS", "strict")
    with pytest.raises(ValueError, match="GATEWAY_REDIS_REQUIRE_TLS=strict"):
        validate_public_bind_policy(
            **base,
            redis_url="redis://:StrongUniqueRedisPass!2026@redis:6379/0",
        )

    # rediss:// and unix:// always allowed under strict
    validate_public_bind_policy(
        **base,
        redis_url="rediss://:StrongUniqueRedisPass!2026@redis.example.com:6380/0",
    )
    validate_public_bind_policy(
        **base,
        redis_url="unix://:StrongUniqueRedisPass!2026@/var/run/redis.sock?db=0",
    )

    # production NEVER allows allow_insecure_public_bind=True to bypass Redis TLS checks
    with pytest.raises(ValueError, match="rediss://"):
        validate_public_bind_policy(
            **base,
            redis_url="redis://:StrongUniqueRedisPass!2026@10.20.30.40:6379/0",
            allow_insecure_public_bind=True,
        )
    with pytest.raises(ValueError, match="GATEWAY_REDIS_REQUIRE_TLS=strict"):
        validate_public_bind_policy(
            **base,
            redis_url="redis://:StrongUniqueRedisPass!2026@redis:6379/0",
            redis_require_tls="strict",
            allow_insecure_public_bind=True,
        )

    # Unknown env value fails closed
    monkeypatch.setenv("GATEWAY_REDIS_REQUIRE_TLS", "bogus")
    with pytest.raises(ValueError, match="Invalid GATEWAY_REDIS_REQUIRE_TLS"):
        validate_public_bind_policy(
            **base,
            redis_url="redis://:StrongUniqueRedisPass!2026@redis:6379/0",
        )


def test_production_multi_worker_requires_redis_unless_overridden() -> None:
    base = _prod_base_kwargs()

    # Single worker without Redis is allowed
    validate_public_bind_policy(**base, redis_url="", workers=1)

    # Multi-worker without Redis is rejected in production
    with pytest.raises(ValueError, match="GATEWAY_REDIS_URL"):
        validate_public_bind_policy(**base, redis_url="", workers=2)

    # Multi-worker WITH strong Redis URL is allowed
    validate_public_bind_policy(
        **base,
        redis_url="redis://:StrongUniqueRedisPass!2026@redis:6379/0",
        workers=2,
    )

    # In production, allow_insecure_public_bind=True MUST NOT bypass multi-worker Redis gate
    with pytest.raises(ValueError, match="GATEWAY_REDIS_URL") as exc_info:
        validate_public_bind_policy(
            **base,
            redis_url="",
            workers=2,
            allow_insecure_public_bind=True,
        )
    assert "--allow-insecure-public" not in str(exc_info.value)

    # local_dev allows multi-worker without Redis
    validate_public_bind_policy(
        host="127.0.0.1",
        auth_mode="none",
        deployment_profile="local_dev",
        redis_url="",
        workers=2,
    )


def test_docker_compose_gateway_env_parity_and_redis_fail_closed() -> None:
    doc = yaml.safe_load(COMPOSE_GATEWAY.read_text(encoding="utf-8"))
    gw_env = doc["services"]["gateway"]["environment"]
    settings_gw_keys = [f.upper() for f in Settings.model_fields if f.startswith("gateway_")]
    missing = [k for k in settings_gw_keys if k not in gw_env]
    assert not missing, f"docker-compose.gateway.yml missing GATEWAY_* env vars: {missing}"
    assert "GATEWAY_REJECT_PYPDF_FALLBACK" in gw_env
    assert "GATEWAY_REDIS_REQUIRE_TLS" in gw_env

    redis_svc = doc["services"]["redis"]
    assert redis_svc["environment"]["REDIS_PASSWORD"] == "${REDIS_PASSWORD:-}"
    cmd = redis_svc["command"]
    assert cmd[:3] == ["sh", "-eu", "-c"]
    script = cmd[3]
    assert 'pw="$${REDIS_PASSWORD:-}"' in script
    assert 'trimmed="$$(printf' in script
    assert '"$${#trimmed}" -lt 8' in script
    assert "exit 1" in script
    assert 'exec redis-server' in script
    assert '--requirepass "$$pw"' in script

    hc_str = " ".join(redis_svc["healthcheck"]["test"])
    assert "else redis-cli ping" not in hc_str
    assert 'if [ -z "$$REDIS_PASSWORD" ]; then exit 1; fi;' in hc_str
    assert 'REDISCLI_AUTH="$$REDIS_PASSWORD" redis-cli ping' in hc_str


def test_docker_compose_cli_profile_redis_fail_closed() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker CLI not available")

    base_cmd = [
        "docker",
        "compose",
        "-f",
        str(COMPOSE_BASE),
        "-f",
        str(COMPOSE_GATEWAY),
    ]
    env_clean = {
        k: v
        for k, v in __import__("os").environ.items()
        if k != "REDIS_PASSWORD"
    }

    # Without --profile redis AND without REDIS_PASSWORD: must exit 0
    res_no_redis = subprocess.run(
        [*base_cmd, "config", "--quiet"],
        env=env_clean,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res_no_redis.returncode == 0, res_no_redis.stderr

    # With --profile redis and NO REDIS_PASSWORD: config --quiet exits 0 (guard runs at container start)
    res_redis_no_pw = subprocess.run(
        [*base_cmd, "--profile", "redis", "config", "--quiet"],
        env=env_clean,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res_redis_no_pw.returncode == 0, res_redis_no_pw.stderr

    # With strong REDIS_PASSWORD: --profile redis config succeeds and does NOT interpolate secret into command
    sentinel_pw = "TestStrongRedisPass123!"
    env_with_pw = dict(env_clean)
    env_with_pw["REDIS_PASSWORD"] = sentinel_pw
    res_rendered = subprocess.run(
        [*base_cmd, "--profile", "redis", "config", "--format", "json"],
        env=env_with_pw,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res_rendered.returncode == 0, res_rendered.stderr
    import json

    rendered = json.loads(res_rendered.stdout)
    rendered_cmd = " ".join(rendered["services"]["redis"]["command"])
    assert sentinel_pw not in rendered_cmd
    # docker compose config re-emits literal '$' escaped as '$$' for idempotent re-parsing
    assert 'pw="$${REDIS_PASSWORD:-}"' in rendered_cmd
    assert 'if [ -z "$$trimmed" ] || [ "$${#trimmed}" -lt 8 ]; then' in rendered_cmd
    assert '--requirepass "$$pw"' in rendered_cmd


def test_backup_script_w16_guards_and_dry_run_options() -> None:
    raw = BACKUP_SCRIPT.read_text(encoding="utf-8")
    assert 'MilvusCollection = "polymer_knowledge_chunks_stress100_v2"' in raw
    assert "pg_restore --list" in raw
    assert "pg_restore_verified" in raw
    assert "pg_restore_toc_entries" in raw
    assert "--collection-name" in raw
    assert "ParsedCacheDir" in raw
    assert "IncludeParsedCache" in raw
    assert "cache_inventory.json" in raw

    # Bypass attempts (extended device prefix + local admin share C$) must all fail closed
    bypass_targets = [
        r"\\?\C:\polymer-kb-backups",
        r"\\.\C:\polymer-kb-backups",
        r"\\localhost\C$",
        r"\\localhost\C$\polymer-kb-backups",
        r"\\127.0.0.1\C$\polymer-kb-backups",
        r"//localhost/C$/polymer-kb-backups",
    ]
    for target in bypass_targets:
        res = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(BACKUP_SCRIPT),
                "-TargetDir",
                target,
                "-DryRun",
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert res.returncode != 0, f"Expected backup script to block {target!r}"

    # -IncludeParsedCache without -ParsedCacheDir must fail closed
    res_no_cache = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(BACKUP_SCRIPT),
            "-IncludeParsedCache",
            "-DryRun",
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res_no_cache.returncode != 0

    # DryRun with -ParsedCacheDir and -IncludeParsedCache succeeds cleanly
    res_dry = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(BACKUP_SCRIPT),
            "-ParsedCacheDir",
            str(ROOT / "data" / "parsed_cache"),
            "-IncludeParsedCache",
            "-DryRun",
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert res_dry.returncode == 0, res_dry.stdout + "\n" + res_dry.stderr
    assert "pg_restore --list" in res_dry.stdout
    assert "polymer_knowledge_chunks_stress100_v2" in res_dry.stdout
    assert "cache_inventory.json" in res_dry.stdout
    assert "parsed_cache" in res_dry.stdout
    assert "--collection-name" in res_dry.stdout
    assert "TrimEnd([char[]]@('\\', '/'))" in raw
    assert "TrimEnd('\\', '/')" not in raw


def test_backup_script_ps51_end_to_end_parsed_cache_modes() -> None:
    """Run backup_pg_milvus.ps1 end-to-end under PS 5.1 StrictMode with a stubbed docker fn.

    Covers empty (0 files), single (1 file), and nested (2 files) ParsedCacheDir cases
    on D: drive (never writes to C:), catching PS 5.1 .NET overload / StrictMode bugs.
    """
    import json
    import tempfile

    cache_root = ROOT / ".pytest_cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="w16_bkp_", dir=str(cache_root)) as td:
        base = Path(td)
        target_dir = base / "backups"
        target_dir.mkdir()

        cases = [
            ("empty", 0, False),
            ("single", 1, True),
            ("nested", 2, True),
        ]
        import hashlib

        stub_bytes = bytes([1, 2, 3, 4, 5])
        stub_sha = hashlib.sha256(stub_bytes).hexdigest()

        for idx, (label, file_count, include_cache) in enumerate(cases):
            src_dir = base / f"cache_{label}"
            src_dir.mkdir()
            if file_count == 1:
                (src_dir / "only.json").write_text('{"ok":true}', encoding="utf-8")
            elif file_count == 2:
                (src_dir / "a.json").write_text("alpha", encoding="utf-8")
                sub = src_dir / "sub"
                sub.mkdir()
                (sub / "b.pdf").write_bytes(b"%PDF-1.4 dummy")

            # Add trailing slash on one case to exercise TrimEnd([char[]]@('\', '/'))
            src_arg = str(src_dir) + ("\\" if idx % 2 == 1 else "/")
            run_target = target_dir / label
            run_target.mkdir()
            include_flag = " -IncludeParsedCache" if include_cache else ""

            ps_cmd = f"""
$ErrorActionPreference = 'Stop'
function global:docker {{
    $all = @($args)
    if ($all.Count -ge 2 -and $all[0] -eq 'exec') {{
        if ($all -contains 'pg_dump') {{ $global:LASTEXITCODE = 0; return }}
        if ($all -contains 'pg_restore' -and $all -contains '--list') {{
            $global:LASTEXITCODE = 0
            return @('; Archive header', '123; 0 0 TABLE public raw_documents polymer', '124; 0 0 TABLE public parsed_blocks polymer')
        }}
        if ($all -contains 'sha256sum') {{
            $global:LASTEXITCODE = 0
            return '{stub_sha}  /tmp/mock.dump'
        }}
        if ($all -contains 'rm') {{ $global:LASTEXITCODE = 0; return }}
    }}
    if ($all.Count -ge 3 -and $all[0] -eq 'cp') {{
        [System.IO.File]::WriteAllBytes($all[2], [byte[]](1,2,3,4,5))
        $global:LASTEXITCODE = 0
        return
    }}
    $global:LASTEXITCODE = 1
    throw "Unexpected docker args: $($all -join ' ')"
}}
& '{BACKUP_SCRIPT}' -TargetDir '{run_target}' -Database 'test_drill_db' -ParsedCacheDir '{src_arg}'{include_flag} -RetainCount 2
"""
            res = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert res.returncode == 0, f"case={label} failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"

            run_dirs = [p for p in run_target.iterdir() if p.is_dir()]
            assert len(run_dirs) == 1
            run_dir = run_dirs[0]

            manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8-sig"))
            assert manifest["pg_restore_verified"] is True
            assert manifest["pg_restore_toc_entries"] == 2
            assert manifest["dump_sha256"] == stub_sha
            assert manifest["cache_file_count"] == file_count
            assert manifest["parsed_cache_included"] is include_cache
            assert "--pg-db" in manifest["milvus_recovery"]
            assert "--collection" in manifest["milvus_recovery"]
            assert "--collection-name" in manifest["milvus_reconcile_cmd"]
            assert manifest["secrets_included"] is False

            inv = json.loads((run_dir / "cache_inventory.json").read_text(encoding="utf-8-sig"))
            assert inv["file_count"] == file_count
            assert isinstance(inv["files"], list)
            assert len(inv["files"]) == file_count
            sha_text = (run_dir / "SHA256SUMS.txt").read_text(encoding="ascii")
            assert "cache_inventory.json" in sha_text
            if include_cache and file_count == 2:
                assert (run_dir / "parsed_cache" / "sub" / "b.pdf").is_file()
                assert "parsed_cache/sub/b.pdf" in sha_text

        # Container vs host SHA-256 mismatch must fail closed
        bad_sha_target = target_dir / "bad_sha"
        bad_sha_target.mkdir()
        bad_sha = "0" * 64
        ps_bad_sha = f"""
$ErrorActionPreference = 'Stop'
function global:docker {{
    $all = @($args)
    if ($all.Count -ge 2 -and $all[0] -eq 'exec') {{
        if ($all -contains 'pg_dump') {{ $global:LASTEXITCODE = 0; return }}
        if ($all -contains 'pg_restore' -and $all -contains '--list') {{
            $global:LASTEXITCODE = 0
            return @('123; 0 0 TABLE public raw_documents polymer')
        }}
        if ($all -contains 'sha256sum') {{
            $global:LASTEXITCODE = 0
            return '{bad_sha}  /tmp/mock.dump'
        }}
        if ($all -contains 'rm') {{ $global:LASTEXITCODE = 0; return }}
    }}
    if ($all.Count -ge 3 -and $all[0] -eq 'cp') {{
        [System.IO.File]::WriteAllBytes($all[2], [byte[]](1,2,3,4,5))
        $global:LASTEXITCODE = 0
        return
    }}
    $global:LASTEXITCODE = 1
    throw "Unexpected docker args"
}}
& '{BACKUP_SCRIPT}' -TargetDir '{bad_sha_target}' -Database 'test_drill_db' -RetainCount 2
"""
        res_bad = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_bad_sha],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert res_bad.returncode != 0
        assert "integrity mismatch" in (res_bad.stderr + res_bad.stdout).lower()

        # -IncludeParsedCache recursive nesting must be rejected (even in -DryRun)
        nested_cache = base / "nest_cache"
        nested_target = nested_cache / "inner_backups"
        nested_target.mkdir(parents=True)
        for bad_t, bad_c in (
            (nested_cache, nested_cache),
            (nested_target, nested_cache),
        ):
            res_nest = subprocess.run(
                [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(BACKUP_SCRIPT),
                    "-TargetDir",
                    str(bad_t),
                    "-ParsedCacheDir",
                    str(bad_c),
                    "-IncludeParsedCache",
                    "-DryRun",
                ],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            assert res_nest.returncode != 0
            assert "recursive" in (res_nest.stderr + res_nest.stdout).lower()



def test_docs_w16_drift_fixes_synced() -> None:
    gw = (ROOT / "docs" / "GATEWAY_GUIDE.md").read_text(encoding="utf-8")
    assert "GET, POST, PATCH, DELETE, OPTIONS" in gw
    assert "key_hash" in gw
    assert "pbkdf2_sha256" in gw
    assert "sha256" in gw
    assert "/openapi-full.json" in gw
    assert "/docs-full" in gw
    assert "POST /api/v1/review-queue/batch-decide" in gw
    assert "GATEWAY_REJECT_PYPDF_FALLBACK" in gw
    assert "GATEWAY_REDIS_REQUIRE_TLS" in gw

    rb = (ROOT / "docs" / "ENTERPRISE_OPS_AND_COMPLIANCE_RUNBOOK.md").read_text(encoding="utf-8")
    assert "polymer_knowledge_chunks_stress100_v2" in rb
    assert "pg_restore --list" in rb
    assert "-ParsedCacheDir" in rb
    assert "-IncludeParsedCache" in rb
    assert "--collection-name" in rb
