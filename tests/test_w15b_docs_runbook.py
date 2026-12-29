"""Consistency & syntax verification tests for Wave 15-B Slice 15B-3 deliverables."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

_METRIC_NAME_RE = re.compile(r"\b(polymer_kb_[a-z0-9_]+)\b")
_HISTOGRAM_SUFFIXES = ("_bucket", "_sum", "_count")


def _assert_no_secrets(text: str, label: str) -> None:
    for pattern in _SECRET_PATTERNS:
        assert not pattern.search(text), f"Potential hardcoded secret in {label}: {pattern.pattern}"


def _extract_declared_metrics() -> set[str]:
    metrics_src = (ROOT / "src" / "polymer_kb" / "api" / "metrics.py").read_text(encoding="utf-8")
    declared = set(re.findall(r"# TYPE (polymer_kb_[a-z0-9_]+) (?:counter|gauge|histogram|summary)", metrics_src))
    assert len(declared) >= 12, f"Unexpectedly few declared metrics: {sorted(declared)}"
    return declared


def _base_metric_name(name: str, declared: set[str]) -> str:
    if name in declared:
        return name
    for suffix in _HISTOGRAM_SUFFIXES:
        if name.endswith(suffix):
            candidate = name[: -len(suffix)]
            if candidate in declared:
                return candidate
    return name


def test_prometheus_alerts_yaml_valid_and_metrics_match_source() -> None:
    alerts_path = ROOT / "deploy" / "prometheus_alerts.yml"
    raw = alerts_path.read_text(encoding="utf-8")
    _assert_no_secrets(raw, "deploy/prometheus_alerts.yml")

    doc = yaml.safe_load(raw)
    assert isinstance(doc, dict)
    groups = doc.get("groups")
    assert isinstance(groups, list) and groups

    declared_metrics = _extract_declared_metrics()
    rules: list[dict] = []
    for group in groups:
        assert isinstance(group.get("name"), str) and group["name"]
        group_rules = group.get("rules")
        assert isinstance(group_rules, list) and group_rules
        rules.extend(group_rules)

    alert_names = {r["alert"] for r in rules}
    required_alerts = {
        "PolymerKBHigh5xxErrorRate",
        "PolymerKBHighApiLatencyP95",
        "PolymerKBCircuitBreakerOpen",
        "PolymerKBRedisRateLimiterFallback",
        "PolymerKBOutboxFailedEvents",
        "PolymerKBPgPoolNearSaturation",
        "PolymerKBMilvusErrorRateElevated",
        "PolymerKBStaleUploadJobs",
    }
    assert required_alerts <= alert_names

    referenced_bases: set[str] = set()
    for rule in rules:
        expr = str(rule.get("expr") or "").strip()
        assert expr, f"Empty expr in alert {rule.get('alert')}"
        assert "severity" in (rule.get("labels") or {})
        assert (rule.get("annotations") or {}).get("summary")
        for metric_ref in _METRIC_NAME_RE.findall(expr):
            base = _base_metric_name(metric_ref, declared_metrics)
            assert base in declared_metrics, (
                f"Alert {rule.get('alert')} references unknown metric {metric_ref!r} "
                f"(base {base!r}) not declared in src/polymer_kb/api/metrics.py"
            )
            referenced_bases.add(base)

    expected_bases = {
        "polymer_kb_http_requests_total",
        "polymer_kb_http_request_duration_seconds",
        "polymer_kb_circuit_breaker_state",
        "polymer_kb_redis_fallback_active",
        "polymer_kb_outbox_events",
        "polymer_kb_pg_pool_connections",
        "polymer_kb_milvus_errors_total",
        "polymer_kb_upload_queue_jobs",
    }
    assert expected_bases <= referenced_bases

    # Semantic guard: binary ops mixing distinct state="..." selectors must drop/ignore `state`.
    for rule in rules:
        expr = str(rule.get("expr") or "")
        states = set(re.findall(r'state="([^"]+)"', expr))
        if len(states) > 1 and re.search(r"[/+\-*]|\band\b|\bor\b|\bunless\b", expr):
            assert re.search(r"ignoring\s*\([^)]*\bstate\b[^)]*\)|sum\s+without\s*\([^)]*\bstate\b[^)]*\)", expr), (
                f"Alert {rule.get('alert')} mixes state labels {sorted(states)} without ignoring(state) or sum without (state): {expr}"
            )
    pg_alert = next(r for r in rules if r["alert"] == "PolymerKBPgPoolNearSaturation")
    assert "ignoring(state)" in pg_alert["expr"]


def test_gateway_guide_synced_and_no_stale_conflicts() -> None:
    text = (ROOT / "docs" / "GATEWAY_GUIDE.md").read_text(encoding="utf-8")
    _assert_no_secrets(text, "docs/GATEWAY_GUIDE.md")

    assert "max_size 12MB" not in text
    assert "35MB" in text
    assert "35m" in text
    assert "2 MiB" in text
    assert "10 MiB" in text
    assert "30 MiB" in text
    assert "GATEWAY_DEPLOYMENT_PROFILE" in text
    assert "production" in text
    assert "GATEWAY_PROBE_TOKEN" in text
    assert "GATEWAY_METRICS_TOKEN" in text
    assert "GATEWAY_REDIS_URL" in text
    assert "GATEWAY_WORKERS" in text
    assert "GATEWAY_AUDIT_LOG_PER_WORKER" in text
    assert "/openapi-full.json" in text
    assert "/api/v1/auth/me" in text
    assert "W14C_MULTIWORKER_REDIS_BENCHMARK.md" in text
    assert "ENTERPRISE_OPS_AND_COMPLIANCE_RUNBOOK.md" in text
    assert "33" in text
    assert "26" in text
    assert "IN_PLANE" in text
    assert "THROUGH_PLANE" in text
    assert "notched_impact_mismatch" in text
    assert "reverse_notched_impact_mismatch" in text
    assert "no_break_qualitative" in text
    assert "27 码" in text


def test_usage_guide_synced_with_ontology_and_gateway_routes() -> None:
    text = (ROOT / "docs" / "USAGE_GUIDE.md").read_text(encoding="utf-8")
    _assert_no_secrets(text, "docs/USAGE_GUIDE.md")

    assert "全部 9 个接口" not in text
    assert "FastMCP 为什么没有 HTTP URL" not in text
    assert "17 族" not in text
    assert "17 个代码" not in text
    assert "34" in text
    assert "26" in text
    assert "33" in text
    assert "unnotched_impact_kj_m2" in text
    assert "unnotched_impact_j_m" in text
    assert "shore_hardness_d" in text
    assert "shore_hardness_a" in text
    assert "surface_resistivity" in text
    assert "dielectric_strength" in text
    assert "thermal_conductivity" in text
    assert "IN_PLANE" in text
    assert "THROUGH_PLANE" in text
    assert "notched_impact_mismatch" in text
    assert "reverse_notched_impact_mismatch" in text
    assert "no_break_qualitative" in text
    assert "27 码" in text
    assert "melt_flow_rate" in text
    assert "limiting_oxygen_index" in text
    assert "comparative_tracking_index" in text
    assert "glow_wire_ignition_temp" in text
    assert "glow_wire_flammability_index" in text
    assert "vicat_softening_temp" in text
    assert "flexural_strain" in text
    assert "compressive_strength" in text
    assert "dissipation_factor" in text
    assert "condition_load_kg" in text
    assert "condition_direction" in text
    assert "predicates=[]" in text
    assert "/openapi-full.json" in text
    assert "/api/v1/auth/me" in text
    assert "qwen3.7-text-embedding" in text
    assert "qwen3.7-text-rerank" in text
    assert "deepseek-v4.1-flash" in text
    assert "qwen-plus" in text
    assert "/mcp" in text
    for line in text.splitlines():
        if "gte-rerank-v2" in line:
            assert "qwen3.7-text-rerank" in line, f"Outdated gte-rerank-v2 reference without V2 baseline: {line}"


def test_enterprise_ops_runbook_covers_required_sections() -> None:
    runbook_path = ROOT / "docs" / "ENTERPRISE_OPS_AND_COMPLIANCE_RUNBOOK.md"
    text = runbook_path.read_text(encoding="utf-8")
    _assert_no_secrets(text, "docs/ENTERPRISE_OPS_AND_COMPLIANCE_RUNBOOK.md")

    for keyword in (
        "HA",
        "Patroni",
        "RPO",
        "RTO",
        "pg_dump",
        "rebuild_v2_index.py",
        "reconcile",
        "Sizing",
        "workers * PG_POOL_MAX_SIZE",
        "prometheus_alerts.yml",
        "polymer_kb_circuit_breaker_state",
        "polymer_kb_redis_fallback_active",
        "polymer_kb_outbox_events",
        "polymer_kb_pg_pool_connections",
        "polymer_kb_milvus_errors_total",
        "polymer_kb_upload_queue_jobs",
        "polymer_kb_llm_queue_rejected_total",
        "audit.<pid>.jsonl",
        "DashScope",
        "MinerU",
        "LLM_CACHE_TENANT_PREFIX",
        "GPU_PRIVATE_DEPLOYMENT_ROADMAP.md",
        "backup_pg_milvus.ps1",
        "Go-Live Checklist",
    ):
        assert keyword in text, f"Missing required section/term in runbook: {keyword!r}"

    # SQL contract regression guard: forbid fabricated columns and assert real schema columns.
    for fake_col in ("event_id", "event_type", "next_attempt_at", "heartbeat_at", "error_message"):
        assert fake_col not in text, f"Fabricated column name found in runbook: {fake_col!r}"
    for real_sym in ("seq_id", "chunk_kind", "op_type", "retry_count", "processed_at", "research_projects"):
        assert real_sym in text, f"Missing real schema identifier in runbook: {real_sym!r}"
    assert "Wave 15-B 规划提供 `DELETE /api/v1/documents/{doc_id}`" not in text
    assert "allow_v1_write=True" in text
    assert "reviewer" in text and "admin" in text


def test_backup_script_defaults_off_c_drive_and_passes_dry_run() -> None:
    script_path = ROOT / "scripts" / "backup_pg_milvus.ps1"
    raw = script_path.read_text(encoding="utf-8")
    _assert_no_secrets(raw, "scripts/backup_pg_milvus.ps1")

    assert 'TargetDir = "D:\\polymer-kb-backups"' in raw
    assert 'Database = "polymer_kb_stress100"' in raw
    assert "SHA256" in raw
    assert "DryRun" in raw

    # PowerShell AST parse check + zero-side-effect -DryRun execution.
    parse_cmd = (
        f"$errors = $null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{script_path}', [ref]$null, [ref]$errors) | Out-Null; "
        f"if ($errors -and $errors.Count -gt 0) {{ $errors | ForEach-Object {{ Write-Error $_.ToString() }}; exit 1 }}"
    )
    parsed = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", parse_cmd],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert parsed.returncode == 0, f"PowerShell syntax error: {parsed.stderr}"

    dry_run = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(script_path),
            "-DryRun",
        ],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert dry_run.returncode == 0, f"DryRun failed: {dry_run.stdout}\n{dry_run.stderr}"
    assert "DRY-RUN" in dry_run.stdout
    assert "D:\\polymer-kb-backups" in dry_run.stdout
    assert "PG_PASSWORD" not in dry_run.stdout

    # Bypass & CLI flag-injection guards must all fail closed (non-zero exit).
    blocked_cases = [
        (["-TargetDir", "C:/polymer-kb-backups", "-DryRun"], None),
        (["-TargetDir", "C:", "-DryRun"], None),
        (["-TargetDir", "c:rel", "-DryRun"], None),
        (["-TargetDir", r".\backups", "-DryRun"], r"C:\\"),
        (["-TargetDir", r"D:\polymer-kb-backups", "-PgContainer", "-evil", "-DryRun"], None),
        (["-TargetDir", r"D:\polymer-kb-backups", "-PgUser", "-evil", "-DryRun"], None),
    ]
    for extra_args, cwd in blocked_cases:
        res = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(script_path),
                *extra_args,
            ],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        assert res.returncode != 0, (
            f"Expected backup script to reject args={extra_args!r} cwd={cwd!r}, "
            f"but got rc=0 stdout={res.stdout!r}"
        )
