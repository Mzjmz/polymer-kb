"""Stage A Slice A4 tests: zero-dep contracts, config policies, auth decoupling, CI guard."""

from __future__ import annotations

import ast
import logging
import sys
from pathlib import Path

import pytest

from polymer_kb.config import Settings
from polymer_kb.contracts import (
    ACTIVE_EGRESS_SCOPE,
    AUTHORITY_TIER_RANK,
    MAX_SCOPE_TAG_LEN,
    PrivateEgressBlockedError,
    derive_authority_tier,
    egress_scope_context,
    enforce_private_egress_policy,
    normalize_project_code,
    parse_allowlist_hosts,
    project_scope_tag,
    resolve_private_egress_policy,
    validate_scope_tag,
)
from polymer_kb.contracts import egress as egress_mod
from polymer_kb.experiments import models as exp_models

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS_DIR = ROOT / "src" / "polymer_kb" / "contracts"
AUTH_PATH = ROOT / "src" / "polymer_kb" / "api" / "auth.py"
CI_PATH = ROOT / ".github" / "workflows" / "ci.yml"


def test_contracts_zero_reverse_dependencies_ast() -> None:
    allowed_top_level = set(sys.stdlib_module_names) | {"pydantic", "typing", "__future__"}
    py_files = sorted(CONTRACTS_DIR.rglob("*.py"))
    assert py_files, "Expected Python modules under src/polymer_kb/contracts/"

    violations: list[tuple[str, int, str]] = []
    for path in py_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name = alias.name
                    if name == "polymer_kb.contracts" or name.startswith("polymer_kb.contracts."):
                        continue
                    top = name.split(".", 1)[0]
                    if top not in allowed_top_level:
                        violations.append((path.name, node.lineno, name))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level > 1:
                    violations.append((path.name, node.lineno, f"relative:{node.level}:{mod}"))
                elif node.level == 0:
                    if mod == "polymer_kb.contracts" or mod.startswith("polymer_kb.contracts."):
                        continue
                    top = mod.split(".", 1)[0]
                    if top not in allowed_top_level:
                        violations.append((path.name, node.lineno, mod))

    assert not violations, f"Disallowed imports in contracts/: {violations}"


def test_scope_matches_experiments_models_and_validates() -> None:
    assert MAX_SCOPE_TAG_LEN == 64

    valid_codes = [
        "pa66_fr",
        "  PP GF30  ",
        "ab",
        "0-proj_2026",
        "a" * 48,
    ]
    for raw in valid_codes:
        assert normalize_project_code(raw) == exp_models.normalize_project_code(raw)
        assert project_scope_tag(raw) == exp_models.project_scope_tag(raw)
        tag = project_scope_tag(raw)
        assert len(tag) <= MAX_SCOPE_TAG_LEN
        assert validate_scope_tag(tag) == tag

    invalid_codes = [
        "",
        "   ",
        "a",
        "-bad",
        "_bad",
        "bad/slash",
        "bad:colon",
        "a" * 49,
    ]
    for raw in invalid_codes:
        with pytest.raises(ValueError):
            normalize_project_code(raw)
        with pytest.raises(ValueError):
            exp_models.normalize_project_code(raw)
        with pytest.raises(ValueError):
            project_scope_tag(raw)

    assert validate_scope_tag("public") == "public"
    assert validate_scope_tag(" internal ") == "internal"
    assert validate_scope_tag("project:pa66-fr_01") == "project:pa66-fr_01"

    for bad_tag in (
        "",
        "   ",
        "project:",
        "project:a",
        "project:UPPER",
        "project:../escape",
        "public\x00evil",
        "bad tag",
        "x" * (MAX_SCOPE_TAG_LEN + 1),
    ):
        with pytest.raises(ValueError):
            validate_scope_tag(bad_tag)


def test_authority_tier_ranking_and_derivation() -> None:
    ordered = [
        "expert_verified",
        "tds_standard",
        "lab_internal_project",
        "peer_reviewed_paper",
        "patent_disclosure",
        "unverified_other",
    ]
    ranks = [AUTHORITY_TIER_RANK[tier] for tier in ordered]
    assert ranks == sorted(ranks)
    assert len(set(ranks)) == len(ordered)

    # expert_verified always wins regardless of doc_type or scope
    assert derive_authority_tier("PATENT", "expert_verified", "public") == "expert_verified"
    assert derive_authority_tier("OTHER", "EXPERT_VERIFIED", "project:p1") == "expert_verified"
    assert derive_authority_tier("LAB_EXPERIMENT", "expert_verified", "project:p1") == "expert_verified"

    assert derive_authority_tier("LAB_EXPERIMENT", "model_extracted", "project:pa66") == "lab_internal_project"
    assert derive_authority_tier("LAB_EXPERIMENT", "model_extracted", "public") == "unverified_other"
    assert derive_authority_tier("TDS", "model_extracted", "public") == "tds_standard"
    assert derive_authority_tier("PAPER", "model_extracted", "public") == "peer_reviewed_paper"
    assert derive_authority_tier("PATENT", "model_extracted", "public") == "patent_disclosure"
    assert derive_authority_tier("PROJECT_REPORT", "model_extracted", "project:pa66") == "unverified_other"
    assert derive_authority_tier(None, None, None) == "unverified_other"


def test_egress_helpers_and_context() -> None:
    assert parse_allowlist_hosts(None) == ()
    assert parse_allowlist_hosts("") == ()
    assert parse_allowlist_hosts("API.One.COM, api.two.com\nAPI.ONE.COM  api.three.com") == (
        "api.one.com",
        "api.two.com",
        "api.three.com",
    )
    assert parse_allowlist_hosts(["HostA.com, HostB.com", "hosta.com"]) == (
        "hosta.com",
        "hostb.com",
    )

    assert resolve_private_egress_policy(None, "local_dev") == "dev_allow"
    assert resolve_private_egress_policy(None, "production") == "allowlist"
    assert resolve_private_egress_policy("block", "local_dev") == "block"
    assert resolve_private_egress_policy("DEV_ALLOW", "production") == "dev_allow"
    assert resolve_private_egress_policy("allowlist", "local_dev") == "allowlist"
    with pytest.raises(ValueError):
        resolve_private_egress_policy("permit_all", "production")

    assert ACTIVE_EGRESS_SCOPE.get() is None
    with egress_scope_context("project:outer"):
        assert ACTIVE_EGRESS_SCOPE.get() == "project:outer"
        with egress_scope_context("public"):
            assert ACTIVE_EGRESS_SCOPE.get() == "public"
        assert ACTIVE_EGRESS_SCOPE.get() == "project:outer"
    assert ACTIVE_EGRESS_SCOPE.get() is None


def test_egress_three_state_policy_matrix(caplog: pytest.LogCaptureFixture) -> None:
    # public always allowed across all policies
    for policy in ("block", "allowlist", "dev_allow"):
        enforce_private_egress_policy(
            "https://unlisted.example.org/v1",
            scope_tag="public",
            policy=policy,
            allowlist_hosts=(),
            provider_name="dashscope",
        )

    # dev_allow allows private scope and warns only once per (provider, scope)
    egress_mod._WARNED_DEV_ALLOW_KEYS.clear()
    with caplog.at_level(logging.WARNING, logger=egress_mod.logger.name):
        for _ in range(3):
            enforce_private_egress_policy(
                "https://dashscope.aliyuncs.com/v1",
                scope_tag="project:warn_once_test",
                policy=None,
                deployment_profile="local_dev",
                provider_name="dashscope_test",
            )
    warnings = [r for r in caplog.records if "warn_once_test" in r.getMessage()]
    assert len(warnings) == 1

    # block fails closed on project:*, internal, and None
    for non_public in ("project:secret", "internal", None):
        with pytest.raises(PrivateEgressBlockedError) as exc_info:
            enforce_private_egress_policy(
                "https://api.allowed.example/v1",
                scope_tag=non_public,
                policy="block",
                allowlist_hosts="api.allowed.example",
                provider_name="mineru",
            )
        err = exc_info.value
        assert err.provider == "mineru"
        assert err.scope_tag == non_public
        assert err.target_host == "api.allowed.example"
        assert err.policy == "block"

    # allowlist allows exact hostname ignoring case & port
    enforce_private_egress_policy(
        "https://API.Allowed.Example:8443/v1/chat",
        scope_tag="project:secret",
        policy=None,
        deployment_profile="production",
        allowlist_hosts="api.allowed.example, internal.gw.local",
        provider_name="llm",
    )

    # allowlist fails closed on scope_tag=None when host not allowed
    with pytest.raises(PrivateEgressBlockedError) as exc_info:
        enforce_private_egress_policy(
            "https://evil.example.com/v1",
            scope_tag=None,
            policy="allowlist",
            allowlist_hosts="api.allowed.example",
            provider_name="llm",
        )
    assert exc_info.value.scope_tag is None
    assert exc_info.value.target_host == "evil.example.com"
    assert exc_info.value.policy == "allowlist"

    # allowlist rejects suffix/prefix spoofing and missing host
    for bad_url in (
        "https://evil-api.allowed.example/v1",
        "https://api.allowed.example.evil.com/v1",
        "not-a-valid-url",
    ):
        with pytest.raises(PrivateEgressBlockedError):
            enforce_private_egress_policy(
                bad_url,
                scope_tag="project:secret",
                policy="allowlist",
                allowlist_hosts="api.allowed.example",
                provider_name="llm",
            )


def test_config_profile_defaults_overrides_and_pg_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GATEWAY_REJECT_PYPDF_FALLBACK", raising=False)
    monkeypatch.delenv("GATEWAY_PRIVATE_EGRESS_POLICY", raising=False)
    monkeypatch.delenv("GATEWAY_DEPLOYMENT_PROFILE", raising=False)

    dev_cfg = Settings(_env_file=None)
    assert dev_cfg.gateway_reject_pypdf_fallback is False
    assert dev_cfg.effective_private_egress_policy == "dev_allow"
    assert dev_cfg.pg_max_connections_budget == 100
    dev_cfg.validate_pg_connection_budget()

    prod_cfg = Settings(_env_file=None, gateway_deployment_profile="production")
    assert prod_cfg.gateway_reject_pypdf_fallback is True
    assert prod_cfg.effective_private_egress_policy == "allowlist"

    # Explicit overrides must never be overwritten by profile defaults
    prod_explicit_false = Settings(
        _env_file=None,
        gateway_deployment_profile="production",
        gateway_reject_pypdf_fallback=False,
        gateway_private_egress_policy="block",
    )
    assert prod_explicit_false.gateway_reject_pypdf_fallback is False
    assert prod_explicit_false.effective_private_egress_policy == "block"

    dev_explicit_true = Settings(
        _env_file=None,
        gateway_deployment_profile="local_dev",
        gateway_reject_pypdf_fallback=True,
        gateway_private_egress_allowlist_hosts="DashScope.AliyunCS.com, mineru.net",
    )
    assert dev_explicit_true.gateway_reject_pypdf_fallback is True
    assert dev_explicit_true.private_egress_allowlist_hosts_tuple == (
        "dashscope.aliyuncs.com",
        "mineru.net",
    )

    # Blank env strings fall back to profile default
    monkeypatch.setenv("GATEWAY_REJECT_PYPDF_FALLBACK", "   ")
    monkeypatch.setenv("GATEWAY_PRIVATE_EGRESS_POLICY", "")
    prod_blank_env = Settings(_env_file=None, gateway_deployment_profile="production")
    assert prod_blank_env.gateway_reject_pypdf_fallback is True
    assert prod_blank_env.effective_private_egress_policy == "allowlist"

    # PG connection budget enforcement
    over_budget = Settings(
        _env_file=None,
        pg_pool_max_size=30,
        gateway_workers=4,
        pg_max_connections_budget=100,
    )
    with pytest.raises(ValueError, match="PG connection budget exceeded"):
        over_budget.validate_pg_connection_budget()

    at_budget = Settings(
        _env_file=None,
        pg_pool_max_size=25,
        gateway_workers=4,
        pg_max_connections_budget=100,
    )
    at_budget.validate_pg_connection_budget()


def test_auth_module_decoupled_from_experiments() -> None:
    text = AUTH_PATH.read_text(encoding="utf-8")
    tree = ast.parse(text, filename=str(AUTH_PATH))
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if "experiments" in alias.name:
                    hits.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if "experiments" in mod:
                hits.append((node.lineno, mod))
    assert not hits, f"auth.py must not import experiments: {hits}"
    assert "experiments" not in text

    ci_text = CI_PATH.read_text(encoding="utf-8")
    assert "len(PROPERTY_VOCABULARY) == 33" in ci_text
    assert "awr|scipy|sklearn|cryptography" in ci_text
    assert "src/polymer_kb/contracts" in ci_text


def test_compose_gateway_preserves_production_profile_defaults() -> None:
    import yaml

    compose_path = ROOT / "docker-compose.gateway.yml"
    doc = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    gw_env = doc["services"]["gateway"]["environment"]
    assert gw_env["GATEWAY_REJECT_PYPDF_FALLBACK"] == "${GATEWAY_REJECT_PYPDF_FALLBACK:-}"
    assert gw_env["GATEWAY_PRIVATE_EGRESS_POLICY"] == "${GATEWAY_PRIVATE_EGRESS_POLICY:-}"
    assert (
        gw_env["GATEWAY_PRIVATE_EGRESS_ALLOWLIST_HOSTS"]
        == "${GATEWAY_PRIVATE_EGRESS_ALLOWLIST_HOSTS:-}"
    )
    assert gw_env["PG_MAX_CONNECTIONS_BUDGET"] == "${PG_MAX_CONNECTIONS_BUDGET:-100}"

    # Verify empty env values let production profile resolve fail-closed defaults
    prod_cfg = Settings(
        _env_file=None,
        gateway_deployment_profile="production",
        gateway_reject_pypdf_fallback="",  # type: ignore[arg-type]
        gateway_private_egress_policy="",  # type: ignore[arg-type]
    )
    assert prod_cfg.gateway_reject_pypdf_fallback is True
    assert prod_cfg.effective_private_egress_policy == "allowlist"
