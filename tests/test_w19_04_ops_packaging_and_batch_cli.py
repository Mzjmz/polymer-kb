"""Wave 19 Slice 4 tests: backup.sh, batch TDS CLI, CI workflow, Helm chart, Compose & docs."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
BACKUP_SH = ROOT / "scripts" / "backup_pg_milvus.sh"
BATCH_CLI = ROOT / "scripts" / "ingest_commercial_tds_batch.py"
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"
CHART_DIR = ROOT / "charts" / "polymer-kb"
COMPOSE_BASE = ROOT / "docker-compose.yml"
COMPOSE_GATEWAY = ROOT / "docker-compose.gateway.yml"
ENV_EXAMPLE = ROOT / ".env.example"
HA_GUIDE = ROOT / "deploy" / "ENTERPRISE_HA_TLS_GUIDE.md"

_REQUIRED_CHART_FILES = (
    "Chart.yaml",
    "values.yaml",
    "templates/_helpers.tpl",
    "templates/deployment.yaml",
    "templates/service.yaml",
    "templates/hpa.yaml",
    "templates/pdb.yaml",
    "templates/networkpolicy.yaml",
    "templates/ingress.yaml",
    "templates/configmap.yaml",
    "templates/serviceaccount.yaml",
    "templates/secret-external-example.yaml",
)


def _run_batch_cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    merged_env = dict(os.environ if env is None else env)
    merged_env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(BATCH_CLI), *args],
        cwd=str(ROOT),
        env=merged_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


def test_backup_sh_lf_endings_and_security_guards() -> None:
    assert BACKUP_SH.is_file()
    raw_bytes = BACKUP_SH.read_bytes()
    assert b"\r\n" not in raw_bytes, "scripts/backup_pg_milvus.sh must use pure LF line endings"
    assert b"\r" not in raw_bytes, "scripts/backup_pg_milvus.sh must not contain CR bytes"

    text = raw_bytes.decode("utf-8")
    for required in (
        "set -euo pipefail",
        "pg_dump -U",
        "--no-owner --no-privileges",
        "pg_restore --list",
        "sha256sum",
        "trap cleanup EXIT",
        "--parsed-cache-dir",
        "--include-parsed-cache",
        "cache_inventory.json",
        "--encrypt-gpg-recipient",
        "gpg --batch --yes --trust-model \"$GPG_TRUST_MODEL\" --encrypt",
        'GPG_TRUST_MODEL="pgp"',
        "HOST_PLAIN_NEEDS_CLEANUP=1",
        "HOST_ENC_IN_PROGRESS=1",
        "BACKUP_COMPLETED=1",
        "trap 'exit 130' INT",
        "trap 'exit 143' TERM",
        "--retain-count",
        "--dry-run",
        "manifest.json",
        "SHA256SUMS.txt",
        "pg_restore_verified",
        "pg_restore_toc_entries",
        '"secrets_included": False',
        "polymer-kb sync reconcile --collection-name",
    ):
        assert required in text, f"Missing required guard/token {required!r} in backup_pg_milvus.sh"
    assert "mapfile" not in text, "backup_pg_milvus.sh must stay compatible with Bash 3.2 (no mapfile)"
    assert "--trust-model always" not in text, "backup_pg_milvus.sh must not hardcode --trust-model always"

    bash_bin = shutil.which("bash")
    if bash_bin is not None:
        syntax = subprocess.run(
            [bash_bin, "-n"],
            input=raw_bytes,
            capture_output=True,
            timeout=20,
            check=False,
        )
        assert syntax.returncode == 0, f"bash -n failed: {syntax.stderr.decode('utf-8', 'replace')}"

        dry = subprocess.run(
            [
                bash_bin,
                "-s",
                "--",
                "--dry-run",
                "--target-dir",
                "/tmp/pkb-w19-dryrun",
                "--encrypt-gpg-recipient",
                "ops@example.com",
            ],
            input=raw_bytes,
            capture_output=True,
            timeout=20,
            check=False,
        )
        dry_out = dry.stdout.decode("utf-8", "replace")
        dry_err = dry.stderr.decode("utf-8", "replace")
        assert dry.returncode == 0, f"bash --dry-run failed: {dry_out}\n{dry_err}"
        assert "pg_restore --list" in dry_out
        assert "GPG recipient ops@example.com" in dry_out

        root_reject = subprocess.run(
            [bash_bin, "-s", "--", "--dry-run", "--target-dir", "/"],
            input=raw_bytes,
            capture_output=True,
            timeout=20,
            check=False,
        )
        assert root_reject.returncode != 0, "Expected --target-dir / to be rejected"

        bad_trust = subprocess.run(
            [
                bash_bin,
                "-s",
                "--",
                "--dry-run",
                "--target-dir",
                "/tmp/pkb-w19-dryrun",
                "--gpg-trust-model",
                "invalid",
            ],
            input=raw_bytes,
            capture_output=True,
            timeout=20,
            check=False,
        )
        assert bad_trust.returncode != 0, "Expected invalid --gpg-trust-model to be rejected"

        warn_always = subprocess.run(
            [
                bash_bin,
                "-s",
                "--",
                "--dry-run",
                "--target-dir",
                "/tmp/pkb-w19-dryrun",
                "--encrypt-gpg-recipient",
                "ops@example.com",
                "--gpg-trust-model",
                "always",
            ],
            input=raw_bytes,
            capture_output=True,
            timeout=20,
            check=False,
        )
        assert warn_always.returncode == 0
        assert "WARNING: --gpg-trust-model always" in warn_always.stderr.decode("utf-8", "replace")


def test_ingest_batch_cli_frozen_guard_and_dry_run_modes(tmp_path: Path) -> None:
    assert BATCH_CLI.is_file()
    pdf_dir = tmp_path / "tds"
    pdf_dir.mkdir()
    pdf_a = pdf_dir / "a_pa66.pdf"
    pdf_b = pdf_dir / "b_pa11.pdf"
    pdf_a.write_bytes(b"%PDF-1.4\n% doc A\n%%EOF\n")
    pdf_b.write_bytes(b"%PDF-1.4\n% doc B\n%%EOF\n")

    # 1) Frozen DB polymer_kb must be blocked by default
    blocked = _run_batch_cli("--input-dir", str(pdf_dir), "--pg-db", "polymer_kb", "--dry-run")
    assert blocked.returncode != 0
    err_json = json.loads(blocked.stderr)
    assert "polymer_kb" in err_json["error"]

    blocked_url = _run_batch_cli(
        "--input-dir",
        str(pdf_dir),
        "--database-url",
        "postgresql://user:supersecret@127.0.0.1:5432/polymer_kb",
        "--dry-run",
    )
    assert blocked_url.returncode != 0
    assert "supersecret" not in blocked_url.stderr

    # 2) --input-dir --dry-run on non-frozen DB outputs structured JSON with zero side effects
    report_path = tmp_path / "dry_report.json"
    ok_dir = _run_batch_cli(
        "--input-dir",
        str(pdf_dir),
        "--pg-db",
        "polymer_kb_stress100",
        "--polymer-family",
        "PA66",
        "--scope-tag",
        "public",
        "--drain-outbox",
        "--reconcile",
        "--audit-zero-garbage",
        "--report-out",
        str(report_path),
        "--dry-run",
    )
    assert ok_dir.returncode == 0, ok_dir.stderr
    data = json.loads(ok_dir.stdout)
    assert data["dry_run"] is True
    assert data["status"] == "dry_run_ok"
    assert data["summary"] == {
        "discovered": 2,
        "pending": 2,
        "skipped_resume": 0,
        "validation_errors": 0,
    }
    assert data["planned_stages"] == {
        "ingest": True,
        "drain_outbox": True,
        "reconcile": True,
        "audit_zero_garbage": True,
    }
    assert report_path.is_file()

    # 3) --manifest --dry-run with per-file metadata
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            [
                {
                    "path": "tds/a_pa66.pdf",
                    "polymer_family": "PA66",
                    "manufacturer": "DuPont",
                    "scope_tag": "public",
                    "doc_type": "TDS",
                },
                {
                    "path": "tds/b_pa11.pdf",
                    "polymer_family": "PA11",
                    "manufacturer": "Arkema",
                    "scope_tag": "project:demo",
                    "doc_type": "TDS",
                },
            ]
        ),
        encoding="utf-8",
    )
    ok_manifest = _run_batch_cli(
        "--manifest",
        str(manifest_path),
        "--pg-db",
        "polymer_kb_staging",
        "--dry-run",
    )
    assert ok_manifest.returncode == 0, ok_manifest.stderr
    m_data = json.loads(ok_manifest.stdout)
    assert m_data["source_mode"] == "manifest"
    assert m_data["summary"]["pending"] == 2
    assert {item["polymer_family"] for item in m_data["items"]} == {"PA66", "PA11"}

    # 4) --resume-from skips already-succeeded file by sha256
    resume_report = tmp_path / "prev_report.json"
    first_sha = data["items"][0]["sha256"]
    resume_report.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "sha256": first_sha,
                        "resolved_path": data["items"][0]["resolved_path"],
                        "status": "ingested",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    resumed = _run_batch_cli(
        "--manifest",
        str(manifest_path),
        "--pg-db",
        "polymer_kb_staging",
        "--resume-from",
        str(resume_report),
        "--dry-run",
    )
    assert resumed.returncode == 0, resumed.stderr
    r_data = json.loads(resumed.stdout)
    assert r_data["summary"]["pending"] == 1
    assert r_data["summary"]["skipped_resume"] == 1
    statuses = {item["file_name"]: item["status"] for item in r_data["items"]}
    assert statuses["a_pa66.pdf"] == "skipped_resume"
    assert statuses["b_pa11.pdf"] == "planned"

    # 5) Password redaction when --database-url is used in dry-run
    redacted = _run_batch_cli(
        "--input-dir",
        str(pdf_dir),
        "--database-url",
        "postgresql://polymer:TopSecretPass!@db.internal:5432/polymer_kb_prod",
        "--dry-run",
    )
    assert redacted.returncode == 0, redacted.stderr
    assert "TopSecretPass!" not in redacted.stdout
    assert ":***" in json.loads(redacted.stdout)["target_database_url"]


def test_ci_workflow_structure_lf_and_least_privilege() -> None:
    assert CI_YML.is_file()
    raw_bytes = CI_YML.read_bytes()
    assert b"\r\n" not in raw_bytes, ".github/workflows/ci.yml must use pure LF line endings"
    doc = yaml.safe_load(raw_bytes.decode("utf-8"))
    assert isinstance(doc, dict)
    assert doc.get("permissions") == {"contents": "read"}
    jobs: dict[str, Any] = doc["jobs"]
    for job_name in (
        "python-quality-and-tests",
        "ops-scripts-and-compose",
        "helm-chart-lint",
    ):
        assert job_name in jobs, f"Missing CI job {job_name!r}"
    assert "web-typecheck-test-build" not in jobs

    raw_text = raw_bytes.decode("utf-8")
    assert "PROPERTY_VOCABULARY" in raw_text
    assert 'not Path("web").exists()' in raw_text
    assert 'not Path("src/polymer_kb/api/ui.py").exists()' in raw_text
    assert "backup_pg_milvus.sh" in raw_text
    assert "ingest_commercial_tds_batch.py" in raw_text
    assert "helm lint charts/polymer-kb" in raw_text
    assert "helm template polymer-kb charts/polymer-kb" in raw_text
    for live_test in (
        "tests/test_e2e_sync_and_reparse.py",
        "tests/test_intervals_nulls_and_cross_property_gate.py",
        "tests/test_opt1_accuracy_and_retrieval.py",
        "tests/test_outbox_mode_b_and_tokens.py",
        "tests/test_s1_03_pg_schema_and_constraints.py",
        "tests/test_s2_04_e2e_ingestion_and_gate.py",
        "tests/test_s3_01_milvus_index_and_cards.py",
        "tests/test_s3_03_router_reranker_and_retrieval.py",
        "tests/test_s4_01_api_and_mcp.py",
        "tests/test_s5_01_corpus_and_datasets.py",
        "tests/test_s5_02_eval_harness.py",
        "tests/test_standards_conflicts_and_revisions.py",
        "tests/test_w9_04_exact_and_channels.py",
        "tests/test_w9_07_v2_index_chunking.py",
    ):
        assert f"--ignore={live_test}" in raw_text, f"CI missing --ignore={live_test}"


def test_helm_chart_files_yaml_security_and_no_hardcoded_secrets() -> None:
    for rel in _REQUIRED_CHART_FILES:
        assert (CHART_DIR / rel).is_file(), f"Missing Helm chart file: {rel}"

    chart = yaml.safe_load((CHART_DIR / "Chart.yaml").read_text(encoding="utf-8"))
    assert chart["apiVersion"] == "v2"
    assert chart["name"] == "polymer-kb"
    assert chart["type"] == "application"
    assert chart["version"] == "0.1.0"
    assert str(chart["appVersion"]) == "1.0.0"

    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text(encoding="utf-8"))
    assert values["gateway"]["deploymentProfile"] == "production"
    assert values["gateway"]["authMode"] == "api_key"
    assert values["gateway"]["redisRequireTls"] == "strict"
    assert values["podSecurityContext"]["runAsNonRoot"] is True
    assert values["securityContext"]["readOnlyRootFilesystem"] is True
    assert values["securityContext"]["allowPrivilegeEscalation"] is False
    assert "ALL" in values["securityContext"]["capabilities"]["drop"]
    assert values["probes"]["liveness"]["httpGet"]["path"] == "/healthz"
    assert values["probes"]["readiness"]["httpGet"]["path"] == "/readyz"
    assert values["autoscaling"]["enabled"] is True
    assert values["podDisruptionBudget"]["enabled"] is True
    assert values["networkPolicy"]["enabled"] is True
    assert values["ingress"]["annotations"]["nginx.ingress.kubernetes.io/proxy-body-size"] == "64m"

    # Zero hardcoded plaintext secrets in values.yaml or templates
    combined_raw = "\n".join(
        (CHART_DIR / rel).read_text(encoding="utf-8") for rel in _REQUIRED_CHART_FILES
    )
    for forbidden in ("polymer_local_dev", "minioadmin", "sk-", "changeme"):
        assert forbidden not in combined_raw, f"Hardcoded secret/default {forbidden!r} in Helm chart"

    dep_raw = (CHART_DIR / "templates" / "deployment.yaml").read_text(encoding="utf-8")
    assert "secretKeyRef" in dep_raw
    assert 'serviceAccountName: {{ include "polymer-kb.serviceAccountName" . }}' in dep_raw
    assert "httpHeaders:" in dep_raw
    assert (CHART_DIR / "templates" / "serviceaccount.yaml").is_file()
    cm_raw = (CHART_DIR / "templates" / "configmap.yaml").read_text(encoding="utf-8")
    assert "GATEWAY_PROBE_ALLOW_CIDRS:" in cm_raw
    assert "fail " in cm_raw
    assert values["gateway"]["probeAllowCidrs"]
    assert "httpHeaders" in values["probes"]["readiness"]["httpGet"]
    assert "/healthz" in (CHART_DIR / "values.yaml").read_text(encoding="utf-8")
    assert "/readyz" in (CHART_DIR / "values.yaml").read_text(encoding="utf-8")
    assert "kind: NetworkPolicy" in (CHART_DIR / "templates" / "networkpolicy.yaml").read_text(
        encoding="utf-8"
    )
    assert "kind: PodDisruptionBudget" in (CHART_DIR / "templates" / "pdb.yaml").read_text(
        encoding="utf-8"
    )
    assert "kind: HorizontalPodAutoscaler" in (CHART_DIR / "templates" / "hpa.yaml").read_text(
        encoding="utf-8"
    )


def test_compose_env_example_and_ha_guide_hardening() -> None:
    base_doc = yaml.safe_load(COMPOSE_BASE.read_text(encoding="utf-8"))
    milvus_env = base_doc["services"]["milvus-standalone"]["environment"]
    assert milvus_env["MINIO_ACCESS_KEY"] == "${MINIO_ACCESS_KEY:-minioadmin}"
    assert milvus_env["MINIO_SECRET_KEY"] == "${MINIO_SECRET_KEY:-minioadmin}"

    gw_doc = yaml.safe_load(COMPOSE_GATEWAY.read_text(encoding="utf-8"))
    redis_script = gw_doc["services"]["redis"]["command"][3]
    for weak in ("polymer_local_dev", "postgres", "password", "admin", "minioadmin", "123456", "changeme", "redis", "default", "12345678"):
        assert weak in redis_script, f"Weak password {weak!r} missing from Redis startup guard"
    assert "tr '[:upper:]' '[:lower:]'" in redis_script

    env_text = ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "leave empty for unauthenticated loopback dev" not in env_text
    assert "GATEWAY_OIDC_BROWSER_" not in env_text
    assert "GATEWAY_WEB_DIST_DIR" not in env_text

    assert HA_GUIDE.is_file()
    guide = HA_GUIDE.read_text(encoding="utf-8")
    for topic in ("Patroni", "etcd", "MinIO", "Sentinel", "Vault", "gpg", "RTO", "backup_pg_milvus.sh", "GATEWAY_PROBE_ALLOW_CIDRS", "X-Probe-Token"):
        assert topic in guide, f"Missing topic {topic!r} in deploy/ENTERPRISE_HA_TLS_GUIDE.md"


def test_batch_cli_uses_real_connect_signature_without_row_factory() -> None:
    import inspect

    from polymer_kb.db.connection import connect
    from polymer_kb.ingestion.pipeline import ingest_pdf_file
    from polymer_kb.sync.worker import dashscope_embedder

    params = list(inspect.signature(connect).parameters)
    assert params == ["database_url"]
    assert "model_id" in inspect.signature(dashscope_embedder).parameters
    assert "model" not in inspect.signature(dashscope_embedder).parameters
    assert "enable_headerless_table_merge" in inspect.signature(ingest_pdf_file).parameters
    src = BATCH_CLI.read_text(encoding="utf-8")
    assert "row_factory=dict_row" not in src
    assert "connect(db_url)" in src
    assert "dashscope_embedder(dashscope_client, model_id=embed_model)" in src
    assert "dashscope_embedder(dashscope_client, model=" not in src
    assert "--enable-headerless-table-merge" in src
    assert "enable_headerless_table_merge=args.enable_headerless_table_merge" in src
