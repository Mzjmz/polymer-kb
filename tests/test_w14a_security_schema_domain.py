"""Wave 14-A Slice A3 tests: security gates, frozen DB unbinding, sql/009, domain & zero-pred."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import patch

import pytest

from polymer_kb.api.auth import (
    AuthPolicy,
    AuthPrincipal,
    validate_public_bind_policy,
)
from polymer_kb.api.document_upload import _frozen_job_store_db_names
from polymer_kb.api.workflows import _frozen_db_names
from polymer_kb.config import Settings
from polymer_kb.db import migrate as migrate_mod
from polymer_kb.domain.conditions import TestCondition, cond_field_equal, conditions_equal
from polymer_kb.domain.families import infer_polymer_family
from polymer_kb.domain.intervals import NormalizedInterval, interval_satisfies
from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    normalize_property_value,
)
from polymer_kb.domain.standards import normalize_test_standard
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.conflicts import (
    PropertyRowSnapshot,
    same_conflict_key,
    values_conflict,
)
from polymer_kb.ingestion.extractor import ExtractedPropertyCandidate
from polymer_kb.ingestion.grade_resolver import DocumentGradeContext, GradeStore
from polymer_kb.ingestion.verifier import verify_extracted_candidate
from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate
from polymer_kb.query.pg_gate import execute_pg_gate
from polymer_kb.query.sql_builder import build_multi_property_query

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 1. [P0-3] Reverse-proxy loopback bypass & empty api_key fail-fast
# ---------------------------------------------------------------------------


def test_production_profile_blocks_loopback_insecure_config() -> None:
    # local_dev still allows loopback with auth_mode=none
    validate_public_bind_policy(
        host="127.0.0.1",
        auth_mode="none",
        deployment_profile="local_dev",
        pg_password="polymer_local_dev",
    )

    # production rejects auth_mode=none EVEN on loopback hosts
    for host in ("127.0.0.1", "localhost", "::1"):
        with pytest.raises(ValueError, match="GATEWAY_AUTH_MODE=api_key"):
            validate_public_bind_policy(
                host=host,
                auth_mode="none",
                deployment_profile="production",
                pg_password="StrongPassword!987654",
            )

    # production rejects weak DB password EVEN on loopback
    with pytest.raises(ValueError, match="PG_PASSWORD"):
        validate_public_bind_policy(
            host="127.0.0.1",
            auth_mode="api_key",
            deployment_profile="production",
            pg_password="polymer_local_dev",
            has_auth_credentials=True,
        )

    # production rejects weak database_url password EVEN on loopback
    with pytest.raises(ValueError, match="PG_PASSWORD"):
        validate_public_bind_policy(
            host="127.0.0.1",
            auth_mode="api_key",
            deployment_profile="production",
            database_url="postgresql://polymer:admin@127.0.0.1:5432/prod_db",
            pg_password="StrongPassword!987654",
            has_auth_credentials=True,
        )

    # production rejects weak minio_secret_key (e.g. minioadmin) EVEN on loopback
    with pytest.raises(ValueError, match="MINIO_SECRET_KEY"):
        validate_public_bind_policy(
            host="127.0.0.1",
            auth_mode="api_key",
            deployment_profile="production",
            pg_password="StrongPassword!987654",
            has_auth_credentials=True,
            minio_secret_key="minioadmin",
        )

    # valid production loopback config passes (requires non-empty trusted_proxies)
    validate_public_bind_policy(
        host="127.0.0.1",
        auth_mode="api_key",
        deployment_profile="production",
        pg_password="StrongPassword!987654",
        has_auth_credentials=True,
        trusted_proxies="127.0.0.1/32,::1/128",
        minio_secret_key="S3cr3tMinio!Key#2026",
    )


def test_api_key_mode_with_no_credentials_fails_fast_everywhere() -> None:
    for host in ("127.0.0.1", "0.0.0.0"):
        for profile in ("local_dev", "production"):
            with pytest.raises(ValueError, match="no API keys or OIDC credentials"):
                validate_public_bind_policy(
                    host=host,
                    auth_mode="api_key",
                    deployment_profile=profile,
                    allow_insecure_public_bind=True,
                    pg_password="StrongPassword!987654",
                    has_auth_credentials=False,
                    trusted_proxies="127.0.0.1/32",
                )

    empty_policy = AuthPolicy(mode="api_key", principals_by_key={})
    assert empty_policy.has_credentials is False
    populated_policy = AuthPolicy(
        mode="api_key",
        principals_by_key={"pk-1": AuthPrincipal(caller_id="alice", role="reader")},
    )
    assert populated_policy.has_credentials is True


def test_deploy_templates_document_production_security_baseline() -> None:
    compose = (ROOT / "docker-compose.gateway.yml").read_text(encoding="utf-8")
    assert "GATEWAY_DEPLOYMENT_PROFILE: ${GATEWAY_DEPLOYMENT_PROFILE:-production}" in compose
    assert "GATEWAY_AUTH_MODE: ${GATEWAY_AUTH_MODE:-api_key}" in compose
    assert "PG_PASSWORD: ${PG_PASSWORD:-}" in compose
    assert "MINIO_SECRET_KEY: ${MINIO_SECRET_KEY:-}" in compose
    for name in ("Caddyfile", "nginx.conf"):
        text = (ROOT / "deploy" / name).read_text(encoding="utf-8")
        assert "GATEWAY_DEPLOYMENT_PROFILE=production" in text
        assert "GATEWAY_AUTH_MODE=api_key" in text
        assert "GATEWAY_TRUSTED_PROXIES" in text


# ---------------------------------------------------------------------------
# 2. [P0-4] Unbind custom production DB & freeze polymer_kb migrations
# ---------------------------------------------------------------------------


def test_frozen_db_names_unbinds_custom_production_database() -> None:
    settings = SimpleNamespace(
        pg_database="polymer_kb_prod_v2",
        database_url="postgresql://polymer:secret@127.0.0.1:5432/polymer_kb_prod_v2",
        frozen_v1_db_names=("polymer_kb",),
    )
    frozen = _frozen_db_names(settings)
    assert frozen == {"polymer_kb"}
    assert "polymer_kb_prod_v2" not in frozen

    with patch("polymer_kb.api.document_upload.get_settings", return_value=settings):
        job_frozen = _frozen_job_store_db_names()
    assert job_frozen == frozenset({"polymer_kb"})

    # Config supports comma-separated and JSON list parsing
    s_csv = Settings(
        _env_file=None,
        frozen_v1_db_names="polymer_kb, Legacy_V1 ",  # type: ignore[arg-type]
    )
    assert s_csv.frozen_v1_db_names == ("polymer_kb", "legacy_v1")
    s_json = Settings(
        _env_file=None,
        frozen_v1_db_names='["polymer_kb", "archive_db"]',  # type: ignore[arg-type]
    )
    assert s_json.frozen_v1_db_names == ("polymer_kb", "archive_db")


def test_migrate_refuses_frozen_v1_by_dsn_and_live_current_database() -> None:
    with patch.object(migrate_mod, "connect") as mock_connect:
        with pytest.raises(RuntimeError, match="frozen database"):
            migrate_mod.apply_migrations("postgresql://polymer:pw@127.0.0.1:5432/polymer_kb")
        mock_connect.assert_not_called()

    # Hidden DSN DB name caught via SELECT current_database()
    class _FakeCursor:
        def __init__(self, db_name: str) -> None:
            self._db_name = db_name

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, sql: str) -> None:
            assert "current_database" in sql.lower()

        def fetchone(self) -> tuple[str]:
            return (self._db_name,)

    class _FakeConn:
        def __init__(self, db_name: str) -> None:
            self._db_name = db_name
            self.ddl_executed: list[str] = []

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def cursor(self) -> _FakeCursor:
            return _FakeCursor(self._db_name)

        def execute(self, sql: str) -> Any:
            self.ddl_executed.append(sql)
            raise AssertionError("must not execute DDL against frozen v1")

    fake_v1 = _FakeConn("polymer_kb")
    with (
        patch.object(migrate_mod, "connect", return_value=fake_v1),
        pytest.raises(RuntimeError, match="frozen database"),
    ):
        migrate_mod.apply_migrations("postgresql://polymer:pw@127.0.0.1:5432/")
    assert fake_v1.ddl_executed == []


# ---------------------------------------------------------------------------
# 3. [P0-6] sql/009 view column order & idempotency checks
# ---------------------------------------------------------------------------


def _extract_table_columns(sql_text: str, table_name: str) -> list[str]:
    match = re.search(
        rf"CREATE TABLE IF NOT EXISTS {re.escape(table_name)}\s*\((.*?)\n\);",
        sql_text,
        re.DOTALL,
    )
    assert match is not None
    cols: list[str] = []
    depth = 0
    for raw_line in match.group(1).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("--"):
            continue
        if depth == 0 and not line.upper().startswith(
            ("CONSTRAINT ", "UNIQUE ", "PRIMARY ", "FOREIGN ", "CHECK ")
        ):
            col_name = line.split()[0].strip(",")
            cols.append(col_name)
        depth += line.count("(") - line.count(")")
        depth = max(0, depth)
    return cols


def test_sql_009_view_preserves_exact_50_original_columns_and_appends_new_two() -> None:
    sql_001 = (ROOT / "sql" / "001_init_schema.sql").read_text(encoding="utf-8")
    sql_009 = (ROOT / "sql" / "009_condition_and_tenant_hardening.sql").read_text(
        encoding="utf-8"
    )
    mp_cols = _extract_table_columns(sql_001, "material_properties")
    expected_original = mp_cols + [
        "scope_tag",
        "doc_revision",
        "canonical_grade",
        "polymer_family",
        "manufacturer",
    ]
    assert len(expected_original) == 50

    view_match = re.search(
        r"CREATE OR REPLACE VIEW v_searchable_properties AS\s+SELECT\s+(.*?)\s+FROM material_properties",
        sql_009,
        re.DOTALL | re.IGNORECASE,
    )
    assert view_match is not None
    view_cols = [
        item.strip().rstrip(",").split(".")[-1]
        for item in view_match.group(1).splitlines()
        if item.strip()
    ]
    assert view_cols[:50] == expected_original
    assert view_cols[50:] == ["condition_load_kg", "condition_direction"]
    assert len(view_cols) == 52
    assert "ADD COLUMN IF NOT EXISTS condition_load_kg" in sql_009
    assert "ADD COLUMN IF NOT EXISTS condition_direction" in sql_009
    assert "ADD COLUMN IF NOT EXISTS scope_tag VARCHAR(128) NOT NULL DEFAULT 'public'" in sql_009
    assert "CREATE INDEX IF NOT EXISTS idx_ea_scope_alias" in sql_009
    assert "chk_mp_condition_load_kg" in sql_009
    assert "chk_mp_condition_direction" in sql_009


# ---------------------------------------------------------------------------
# 4. [P0-6] Domain science, verifier, conflicts, and open-interval overlap
# ---------------------------------------------------------------------------


def test_conditions_load_kg_and_direction_equality() -> None:
    assert cond_field_equal("condition_load_kg", 2.16, 2.16) is True
    assert cond_field_equal("condition_load_kg", 2.16, 5.0) is False
    assert cond_field_equal("condition_load_kg", 2.16, None) is False
    assert cond_field_equal("condition_direction", "MD", "MD") is True
    assert cond_field_equal("condition_direction", "MD", "TD") is False
    assert cond_field_equal("condition_direction", "MD", None) is False

    c_md = TestCondition(condition_state="dry", condition_direction="md")
    c_td = TestCondition(condition_state="dry", condition_direction="TD")
    assert c_md.condition_direction == "MD"
    assert not conditions_equal(c_md, c_td)


def test_verifier_mfr_df_mandatory_and_mold_shrinkage_direction() -> None:
    ctx = DocumentGradeContext(polymer_family="PA66", primary_canonical_grade="Zytel 70G33L")
    store = GradeStore()
    blk_df_missing = ParsedBlockDraft(
        doc_id="d1",
        block_id="b1",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=0,
        block_type="text",
        content_text="Zytel 70G33L dissipation factor 0.015.",
        content_hash="a" * 64,
    )
    cand_df = ExtractedPropertyCandidate(
        property_name_std="dissipation_factor",
        grade_raw="Zytel 70G33L",
        raw_value_str="0.015",
        raw_unit="1",
        condition_state="unspecified",
    )
    draft_df = verify_extracted_candidate(cand_df, blk_df_missing, ctx, store)
    assert draft_df.review_status == "pending_review"
    assert "missing_mandatory_condition" in draft_df.reason_codes

    # MFR missing load_kg must be downgraded to pending_review
    blk_mfr_no_load = ParsedBlockDraft(
        doc_id="d1",
        block_id="b2",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=1,
        block_type="text",
        content_text="Zytel 70G33L MFR at 275 °C is 18 g/10min.",
        content_hash="b" * 64,
    )
    cand_mfr_no_load = ExtractedPropertyCandidate(
        property_name_std="melt_flow_rate",
        grade_raw="Zytel 70G33L",
        raw_value_str="18",
        raw_unit="g/10min",
        condition_temp_c=275.0,
        condition_state="unspecified",
    )
    draft_mfr_bad = verify_extracted_candidate(cand_mfr_no_load, blk_mfr_no_load, ctx, store)
    assert draft_mfr_bad.review_status == "pending_review"
    assert "missing_mandatory_condition" in draft_mfr_bad.reason_codes

    # MFR with both temp and load_kg in evidence auto-approves & mirrors load_kg
    blk_mfr_ok = ParsedBlockDraft(
        doc_id="d1",
        block_id="b3",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=2,
        block_type="text",
        content_text="Zytel 70G33L MFR at 275 °C / 2.16 kg is 18 g/10min.",
        content_hash="c" * 64,
    )
    draft_mfr_ok = verify_extracted_candidate(cand_mfr_no_load, blk_mfr_ok, ctx, store)
    assert draft_mfr_ok.review_status == "auto_approved"
    assert draft_mfr_ok.condition_load_kg == pytest.approx(2.16)
    assert draft_mfr_ok.condition_extra_json["load_kg"] == pytest.approx(2.16)

    # Mold shrinkage MD vs TD preserved and never flagged as conflict
    blk_md = ParsedBlockDraft(
        doc_id="d1",
        block_id="b4",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=3,
        block_type="text",
        content_text="Zytel 70G33L mold shrinkage MD (flow direction) 0.3 %.",
        content_hash="d" * 64,
    )
    blk_td = ParsedBlockDraft(
        doc_id="d1",
        block_id="b5",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=4,
        block_type="text",
        content_text="Zytel 70G33L mold shrinkage TD (transverse direction) 0.8 %.",
        content_hash="e" * 64,
    )
    draft_md = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="mold_shrinkage",
            grade_raw="Zytel 70G33L",
            raw_value_str="0.3",
            raw_unit="%",
            condition_state="unspecified",
        ),
        blk_md,
        ctx,
        store,
    )
    draft_td = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="mold_shrinkage",
            grade_raw="Zytel 70G33L",
            raw_value_str="0.8",
            raw_unit="%",
            condition_state="unspecified",
        ),
        blk_td,
        ctx,
        store,
    )
    assert draft_md.condition_direction == "MD"
    assert draft_td.condition_direction == "TD"
    assert draft_md.condition_extra_json["direction"] == "MD"
    assert draft_td.condition_extra_json["direction"] == "TD"

    snap_base: dict[str, Any] = {
        "doc_id": "d1",
        "block_id": "b4",
        "grade_id": "g1",
        "property_category": "Physical",
        "property_name_std": "mold_shrinkage",
        "property_name_raw": "Mold shrinkage",
        "value_role": "typical",
        "raw_unit": "%",
        "value_relation": "exact",
        "si_lower_inclusive": True,
        "si_upper_inclusive": True,
        "is_approximate": False,
        "si_unit": "%",
        "enum_value_std": None,
        "test_standard_raw": None,
        "test_standard_family": None,
        "specimen_code": None,
        "condition_state": "dry",
        "condition_temp_c": None,
        "condition_humidity_pct": None,
        "condition_frequency_hz": None,
        "condition_thickness_mm": None,
        "condition_load_mpa": None,
        "source_row_idx": None,
        "source_col_idx": None,
        "bound_col_header": None,
        "bound_footnote_markers": (),
        "evidence_quote": None,
        "evidence_page": 1,
        "trust_level": "model_extracted",
        "review_status": "auto_approved",
        "conflict_group_id": None,
        "is_latest_revision": True,
        "verifier_report_json": {"passed": True},
        "llm_self_note": None,
        "extraction_meta_json": None,
    }
    s_md = PropertyRowSnapshot(
        prop_id="p_md",
        raw_value_str="0.3",
        si_lower=0.3,
        si_upper=0.3,
        condition_extra_json={"direction": "MD"},
        condition_direction="MD",
        **snap_base,
    )
    s_td = PropertyRowSnapshot(
        prop_id="p_td",
        raw_value_str="0.8",
        si_lower=0.8,
        si_upper=0.8,
        condition_extra_json={"direction": "TD"},
        condition_direction="TD",
        **snap_base,
    )
    assert same_conflict_key(s_md, s_td) is False
    # Confirm values would conflict if direction were identical
    s_td_same_dir = PropertyRowSnapshot(
        prop_id="p_td2",
        raw_value_str="0.8",
        si_lower=0.8,
        si_upper=0.8,
        condition_extra_json={"direction": "MD"},
        condition_direction="MD",
        **snap_base,
    )
    assert same_conflict_key(s_md, s_td_same_dir) is True
    assert values_conflict(s_md, s_td_same_dir) is True


def test_open_interval_overlap_for_gte_and_lte() -> None:
    lt_100 = NormalizedInterval(None, False, 100.0, False, value_relation="lt")
    lte_100 = NormalizedInterval(None, False, 100.0, True, value_relation="lte")
    assert interval_satisfies(lt_100, "gte", value_si=100.0, policy="overlap_candidate") is False
    assert interval_satisfies(lte_100, "gte", value_si=100.0, policy="overlap_candidate") is True

    gt_100 = NormalizedInterval(100.0, False, None, False, value_relation="gt")
    gte_100 = NormalizedInterval(100.0, True, None, False, value_relation="gte")
    assert interval_satisfies(gt_100, "lte", value_si=100.0, policy="overlap_candidate") is False
    assert interval_satisfies(gte_100, "lte", value_si=100.0, policy="overlap_candidate") is True

    q = MultiPropertyFilterQuery(
        predicates=[
            PropertyPredicate(
                property_name_std="tensile_strength",
                comparator="gte",
                value_si=100.0,
                range_match_policy="overlap_candidate",
            )
        ]
    )
    built = build_multi_property_query(q)
    assert "NOT v.si_upper_inclusive" in built.sql
    assert "v.si_upper > %(p0_t)s" in built.sql


def test_volume_resistivity_prefixes_abs_eps_and_physical_max() -> None:
    assert normalize_property_value("volume_resistivity", "1", "TΩ·cm").si_lower == pytest.approx(1e12)
    assert normalize_property_value("volume_resistivity", "1", "GΩ·cm").si_lower == pytest.approx(1e9)
    assert normalize_property_value("volume_resistivity", "10", "MΩ·cm").si_lower == pytest.approx(1e7)
    assert normalize_property_value("volume_resistivity", "10", "Mohm*cm").si_lower == pytest.approx(1e7)
    assert normalize_property_value("volume_resistivity", "1", "kΩ·cm").si_lower == pytest.approx(1e3) or (
        normalize_property_value("volume_resistivity", "1", "kΩ·cm").failure_code == "out_of_physical_bounds"
    )
    # Verify case-sensitive mΩ·cm (1e-3) vs MΩ·cm (1e6)
    res_milli = normalize_property_value(
        "volume_resistivity", "100", "mΩ·cm", allow_specialty_bounds=True
    )
    assert res_milli.si_lower == pytest.approx(0.1)
    res_mega_m = normalize_property_value("volume_resistivity", "1", "MΩ·m")
    assert res_mega_m.si_lower == pytest.approx(1e8)

    assert PROPERTY_VOCABULARY["melt_flow_rate"].abs_eps == 0.005
    assert PROPERTY_VOCABULARY["flexural_strain"].abs_eps == 0.01
    assert PROPERTY_VOCABULARY["dissipation_factor"].abs_eps == 1e-6
    assert PROPERTY_VOCABULARY["comparative_tracking_index"].physical_max == 600.0
    assert PROPERTY_VOCABULARY["glow_wire_ignition_temp"].physical_max == 960.0
    assert PROPERTY_VOCABULARY["glow_wire_flammability_index"].physical_max == 960.0
    assert normalize_property_value("comparative_tracking_index", "750", "V").ok is False
    assert normalize_property_value("glow_wire_ignition_temp", "1000", "°C").ok is False


def test_families_pa66_and_slash_alloys_and_standards() -> None:
    assert infer_polymer_family("PA 6/6 GF30") == "PA66"
    assert infer_polymer_family("PA-66 flame retardant") == "PA66"
    assert infer_polymer_family("PC/ABS blend") == "MULTI"
    assert infer_polymer_family("PC/PBT housing") == "MULTI"
    assert infer_polymer_family("PA6/ABS alloy") == "MULTI"
    assert infer_polymer_family("PA6-GF30") == "PA6"

    assert normalize_test_standard("IEC 60112:2020").family == "IEC 60112"
    assert normalize_test_standard("EN 60112").family == "IEC 60112"
    assert normalize_test_standard("EN 60695-2-12:2010").family == "IEC 60695-2-12"
    assert normalize_test_standard("IEC 60695-2-12").family == "IEC 60695-2-12"
    assert normalize_test_standard("IEC 60695-2-13").family == "IEC 60695-2-13"
    assert normalize_test_standard("ISO 1133-1").family == "ISO 1133-1"
    assert normalize_test_standard("ISO 1133-2").family == "ISO 1133-2"
    assert normalize_test_standard("ISO 527-2").family == "ISO 527"


# ---------------------------------------------------------------------------
# 5. [P0-9] Zero-predicate single-grade full-property query
# ---------------------------------------------------------------------------


def test_zero_predicate_query_contract_sql_and_pg_gate() -> None:
    # Empty predicates without grade/grades is still rejected
    with pytest.raises(ValueError, match="predicates must be non-empty"):
        MultiPropertyFilterQuery(predicates=[])

    # Single grade with zero predicates succeeds
    q = MultiPropertyFilterQuery(grade="Zytel 70G33L")
    built = build_multi_property_query(q)
    assert "FROM v_searchable_properties v" in built.sql
    assert "0 AS predicate_idx" in built.sql
    assert "'strict_guaranteed' AS match_certainty" in built.sql
    assert "WITH " not in built.sql
    assert built.params["grade"] == "Zytel 70G33L"

    sample_row = {
        "prop_id": "mp-1",
        "doc_id": "doc-1",
        "doc_revision": "1",
        "block_id": "blk-1",
        "grade_id": "g-1",
        "canonical_grade": "Zytel 70G33L",
        "polymer_family": "PA66",
        "manufacturer": "DuPont",
        "property_category": "Physical",
        "property_name_std": "density",
        "property_name_raw": "Density",
        "value_role": "typical",
        "raw_value_str": "1.39",
        "raw_unit": "g/cm³",
        "value_relation": "exact",
        "si_lower": 1.39,
        "si_lower_inclusive": True,
        "si_upper": 1.39,
        "si_upper_inclusive": True,
        "is_approximate": False,
        "si_unit": "g/cm3",
        "enum_value_std": None,
        "trust_level": "model_extracted",
        "review_status": "auto_approved",
        "scope_tag": "public",
        "test_standard_raw": "ISO 1183",
        "test_standard_family": "ISO 1183",
        "specimen_code": None,
        "condition_state": "dry",
        "condition_temp_c": 23.0,
        "condition_humidity_pct": None,
        "condition_load_mpa": None,
        "condition_thickness_mm": None,
        "condition_frequency_hz": None,
        "condition_extra_json": {},
        "evidence_quote": "1.39",
        "evidence_page": 1,
        "evidence_bbox": None,
        "source_row_idx": 1,
        "source_col_idx": 2,
        "bound_col_header": "Zytel 70G33L",
        "bound_footnote_markers": [],
        "predicate_idx": 0,
        "match_certainty": "strict_guaranteed",
    }

    class _FakeCursor:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def execute(self, sql: str, params: dict[str, Any]) -> None:
            assert "0 AS predicate_idx" in sql
            assert params["grade"] == "Zytel 70G33L"

        def fetchall(self) -> list[dict[str, Any]]:
            return [sample_row]

    class _FakeConn:
        def cursor(self, **_kwargs: Any) -> _FakeCursor:
            return _FakeCursor()

    result = execute_pg_gate(q, conn=_FakeConn())
    assert result.abstained is False
    assert len(result.rows) == 1
    assert result.rows[0].property_name_std == "density"
    assert result.rows[0].predicate_idx == 0
    assert result.rows[0].match_certainty == "strict_guaranteed"


# ---------------------------------------------------------------------------
# 6. DEV-FIX targeted regressions: M1(a)(b)(c), m4, M4, M5, m2, m5
# ---------------------------------------------------------------------------


def test_m1_production_trusted_proxies_no_bypass_and_expired_keys() -> None:
    from datetime import UTC, datetime, timedelta

    from polymer_kb.api.auth import _ApiKeyRecord

    s = Settings(_env_file=None)
    assert hasattr(s, "minio_secret_key")
    assert s.minio_secret_key == ""

    # M1(b): production loopback requires non-empty valid, non-wildcard trusted_proxies
    for bad_proxies in (None, "", "*", "0.0.0.0/0", "::/0", "not-an-ip"):
        with pytest.raises(ValueError, match="GATEWAY_TRUSTED_PROXIES"):
            validate_public_bind_policy(
                host="127.0.0.1",
                auth_mode="api_key",
                deployment_profile="production",
                pg_password="StrongPassword!987654",
                has_auth_credentials=True,
                trusted_proxies=bad_proxies,
                minio_secret_key="S3cr3tMinio!Key#2026",
            )

    # M1(c): allow_insecure_public_bind=True MUST NOT bypass production guardrails
    with pytest.raises(ValueError, match="GATEWAY_AUTH_MODE=api_key"):
        validate_public_bind_policy(
            host="127.0.0.1",
            auth_mode="none",
            deployment_profile="production",
            allow_insecure_public_bind=True,
            pg_password="StrongPassword!987654",
            trusted_proxies="127.0.0.1/32",
        )
    with pytest.raises(ValueError, match="PG_PASSWORD"):
        validate_public_bind_policy(
            host="127.0.0.1",
            auth_mode="api_key",
            deployment_profile="production",
            allow_insecure_public_bind=True,
            pg_password="",
            has_auth_credentials=True,
            trusted_proxies="127.0.0.1/32",
        )

    # m4: expired keys do not satisfy AuthPolicy.has_credentials
    expired = _ApiKeyRecord(
        principal=AuthPrincipal(caller_id="old", role="reader"),
        key_plaintext="pk-expired",
        expires_at=datetime.now(UTC) - timedelta(seconds=10),
    )
    policy_expired = AuthPolicy(mode="api_key", key_records=[expired])
    assert policy_expired.has_credentials is False

    active = _ApiKeyRecord(
        principal=AuthPrincipal(caller_id="new", role="reader"),
        key_plaintext="pk-active",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    policy_active = AuthPolicy(mode="api_key", key_records=[active])
    assert policy_active.has_credentials is True


def test_m2_frozen_db_names_always_include_polymer_kb_and_json_list() -> None:
    s_json = SimpleNamespace(
        pg_database="polymer_kb_prod",
        database_url="postgresql://u:p@127.0.0.1:5432/polymer_kb_prod",
        frozen_v1_db_names='["legacy_archive", "custom_v1"]',
    )
    assert _frozen_db_names(s_json) == {"polymer_kb", "legacy_archive", "custom_v1"}
    with patch.object(migrate_mod, "get_settings", return_value=s_json):
        assert migrate_mod._frozen_v1_names() == frozenset(
            {"polymer_kb", "legacy_archive", "custom_v1"}
        )


def test_m4_optional_009_columns_handles_dict_row_savepoint_and_schema_cache() -> None:
    from psycopg import Connection as PgConnection
    from psycopg.rows import tuple_row

    from polymer_kb.ingestion import conflicts as conflicts_mod

    class _Tx:
        def __init__(self, conn: _DictRowConn) -> None:
            self._conn = conn

        def __enter__(self) -> Self:
            self._conn.tx_depth += 1
            return self

        def __exit__(self, *_exc: object) -> None:
            self._conn.tx_depth -= 1

    class _Cur:
        def __init__(self, conn: _DictRowConn, row_factory: Any) -> None:
            self._conn = conn
            self._row_factory = row_factory
            self._rows: list[Any] = []

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def execute(self, sql: str, _params: Any = None) -> None:
            self._conn.executed.append((sql, self._row_factory))
            if self._conn.raise_probe and "information_schema" in sql:
                raise RuntimeError("boom")
            if "SELECT current_schema()" in sql:
                val = self._conn.schema_name
                self._rows = [(val,)] if self._row_factory is tuple_row else [{"current_schema": val}]
            else:
                cols = self._conn.cols_by_schema.get(self._conn.schema_name, ())
                self._rows = (
                    [(c,) for c in cols]
                    if self._row_factory is tuple_row
                    else [{"column_name": c} for c in cols]
                )

        def fetchone(self) -> Any:
            return self._rows[0] if self._rows else None

        def fetchall(self) -> list[Any]:
            return list(self._rows)

    class _DictRowConn(PgConnection):  # type: ignore[type-arg]
        @property
        def autocommit(self) -> bool:
            return False

        def __init__(self) -> None:
            self.tx_depth = 0
            self.schema_name = "s_v2"
            self.cols_by_schema = {
                "s_v2": ("condition_load_kg", "condition_direction"),
                "s_v1": (),
            }
            self.executed: list[tuple[str, Any]] = []
            self.raise_probe = False

        def transaction(self) -> _Tx:
            return _Tx(self)

        def cursor(self, row_factory: Any = None, **_kw: Any) -> _Cur:
            return _Cur(self, row_factory)

    conn = _DictRowConn()
    cols_v2 = conflicts_mod._optional_009_columns(conn)
    assert cols_v2 == ("condition_load_kg", "condition_direction")
    assert all(rf is tuple_row for _sql, rf in conn.executed)
    assert conn.tx_depth == 0

    # Switching schema invalidates lookup cleanly via (conn, schema) cache key
    conn.schema_name = "s_v1"
    assert conflicts_mod._optional_009_columns(conn) == ()

    # Error falls back safely without raising
    conn.schema_name = "s_err"
    conn.raise_probe = True
    assert conflicts_mod._optional_009_columns(conn) == ()


def test_m5_direction_hallucination_load_kg_and_address_guards() -> None:
    ctx = DocumentGradeContext(polymer_family="PA66", primary_canonical_grade="Zytel 70G33L")
    store = GradeStore()

    # Hallucinated MD when text has no direction -> condition_direction_unverified
    blk_no_dir = ParsedBlockDraft(
        doc_id="d1",
        block_id="b_nodir",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=0,
        block_type="text",
        content_text="Zytel 70G33L mold shrinkage 0.3 % (Columbia, MD 21045).",
        content_hash="1" * 64,
    )
    cand_md = ExtractedPropertyCandidate(
        property_name_std="mold_shrinkage",
        grade_raw="Zytel 70G33L",
        raw_value_str="0.3",
        raw_unit="%",
        condition_state="unspecified",
        condition_extra_json={"direction": "MD"},
    )
    draft_unver = verify_extracted_candidate(cand_md, blk_no_dir, ctx, store)
    assert draft_unver.review_status == "pending_review"
    assert "condition_direction_unverified" in draft_unver.reason_codes

    # Contradictory MD when text explicitly states TD -> condition_direction_mismatch
    blk_td_only = ParsedBlockDraft(
        doc_id="d1",
        block_id="b_tdonly",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=1,
        block_type="text",
        content_text="Zytel 70G33L mold shrinkage TD 0.8 %.",
        content_hash="2" * 64,
    )
    draft_mismatch = verify_extracted_candidate(
        cand_md.model_copy(update={"raw_value_str": "0.8"}),
        blk_td_only,
        ctx,
        store,
    )
    assert draft_mismatch.review_status == "pending_review"
    assert "condition_direction_mismatch" in draft_mismatch.reason_codes

    # Lowercase "md" does not trigger MD direction
    blk_lower = ParsedBlockDraft(
        doc_id="d1",
        block_id="b_low",
        parser_run_id="r1",
        page_no=1,
        reading_order_idx=2,
        block_type="text",
        content_text="Zytel 70G33L mold shrinkage 0.5 % (note md suffix).",
        content_hash="3" * 64,
    )
    draft_low = verify_extracted_candidate(
        ExtractedPropertyCandidate(
            property_name_std="mold_shrinkage",
            grade_raw="Zytel 70G33L",
            raw_value_str="0.5",
            raw_unit="%",
            condition_state="unspecified",
        ),
        blk_lower,
        ctx,
        store,
    )
    assert draft_low.condition_direction is None

    # Compound kg units (kg/m3, kg/cm2, kgf) must NOT be extracted as MFR load_kg
    for bad_text in (
        "Zytel 70G33L MFR 18 g/10min at 275 °C, density 1390 kg/m3.",
        "Zytel 70G33L MFR 18 g/10min at 275 °C, load 5 kg/cm2.",
        "Zytel 70G33L MFR 18 g/10min at 275 °C, 5 kgf.",
    ):
        blk_bad_kg = ParsedBlockDraft(
            doc_id="d1",
            block_id="b_badkg",
            parser_run_id="r1",
            page_no=1,
            reading_order_idx=3,
            block_type="text",
            content_text=bad_text,
            content_hash="4" * 64,
        )
        draft_bad_kg = verify_extracted_candidate(
            ExtractedPropertyCandidate(
                property_name_std="melt_flow_rate",
                grade_raw="Zytel 70G33L",
                raw_value_str="18",
                raw_unit="g/10min",
                condition_temp_c=275.0,
                condition_state="unspecified",
            ),
            blk_bad_kg,
            ctx,
            store,
        )
        assert draft_bad_kg.condition_load_kg is None
        assert "missing_mandatory_condition" in draft_bad_kg.reason_codes


def test_m5_resistivity_mixed_case_cm_suffix() -> None:
    assert normalize_property_value("volume_resistivity", "1", "MΩ·Cm").si_lower == pytest.approx(
        1e6
    )
    assert normalize_property_value("volume_resistivity", "1", "GΩ·Cm").si_lower == pytest.approx(
        1e9
    )
    assert normalize_property_value(
        "volume_resistivity", "1000", "kΩ·Cm", allow_specialty_bounds=True
    ).si_lower == pytest.approx(1e6)
    assert normalize_property_value(
        "volume_resistivity", "100", "mΩ·Cm", allow_specialty_bounds=True
    ).si_lower == pytest.approx(0.1)
