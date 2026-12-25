"""Tests for W13 commercial ontology benchmark corpus and rollback E2E gate."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest

from polymer_kb.config import get_settings
from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    UnsupportedUnitError,
    normalize_property_value,
)
from polymer_kb.domain.standards import normalize_test_standard
from polymer_kb.sync.property_card import _CATEGORY_ZH_LABELS, PROPERTY_ZH_LABELS

ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = ROOT / "scripts" / "eval_w13_ontology.py"


def _load_eval_module() -> Any:
    spec = importlib.util.spec_from_file_location("eval_w13_ontology", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _stress100_url() -> str:
    parts = urlsplit(get_settings().database_url)
    return urlunsplit((parts.scheme, parts.netloc, "/polymer_kb_stress100", parts.query, parts.fragment))


def test_benchmark_schema_and_coverage() -> None:
    mod = _load_eval_module()
    rows = mod.load_benchmark()
    assert len(rows) >= 34

    families = {r["polymer_family"] for r in rows}
    props = {r["property_name_std"] for r in rows}
    assert set(mod.WAVE12_FAMILIES) <= families
    assert set(mod.WAVE12_PROPERTIES) <= props
    assert len(POLYMER_FAMILIES) == 34
    assert len(PROPERTY_VOCABULARY) == 26

    std_prefixes = {
        normalize_test_standard(r["test_standard_raw"]).family.split()[0]
        for r in rows
        if normalize_test_standard(r["test_standard_raw"]).family
    }
    assert {"ISO", "ASTM", "GB/T", "JIS", "DIN", "EN", "IEC"} <= std_prefixes

    rejects = [r for r in rows if r["expect_reject"]]
    assert len(rejects) >= 2
    assert any(r["raw_unit"] == "cm3/10min" for r in rejects)


def test_offline_ontology_pipeline_all_pass() -> None:
    mod = _load_eval_module()
    rows = mod.load_benchmark()
    report = mod.run_offline_eval(rows)
    assert report["ok"] is True, report["failures"]
    assert report["failure_count"] == 0
    assert report["wave12_families_covered"] == 17
    assert report["wave12_properties_covered"] == 9
    assert report["parse_unsupported_family_errors"] == 0
    assert report["reject_passed"] == report["reject_total"] >= 2
    assert report["route_zh_passed"] == len(rows)
    assert report["route_en_passed"] == len(rows)
    assert report["cards_passed"] == report["cards_total"]
    assert PROPERTY_VOCABULARY["melt_flow_rate"].category == "Processing"
    assert _CATEGORY_ZH_LABELS["Processing"] == "加工性能"
    for prop in mod.WAVE12_PROPERTIES:
        assert PROPERTY_ZH_LABELS.get(prop)


def test_mvr_volume_units_rejected_and_adopted_iso_unified() -> None:
    for bad_unit in ("cm3/10min", "cm³/10min", "ml/10min"):
        with pytest.raises(UnsupportedUnitError):
            normalize_property_value("melt_flow_rate", "18", bad_unit)

    assert normalize_test_standard("ASTM D638-22").family == "ASTM D638"
    assert normalize_test_standard("GB/T 3682-2018").family == "GB/T 3682"
    assert normalize_test_standard("JIS K7210").family == "JIS K 7210"
    assert normalize_test_standard("DIN EN ISO 1133").family == "ISO 1133"
    assert normalize_test_standard("DIN EN 60112").family == "EN 60112"


def test_pg_rollback_refuses_frozen_v1() -> None:
    mod = _load_eval_module()
    for blocked_dsn in (
        "postgresql://user:pass@127.0.0.1:5432/polymer_kb",
        "postgresql://user:pass@127.0.0.1:5432/polymer_kb/",
        "postgresql://user:pass@127.0.0.1:5432/%70olymer_kb",
        "postgresql://user:pass@127.0.0.1:5432/POLYMER_KB",
        "host=127.0.0.1 port=5432 dbname=polymer_kb user=postgres",
        "host=127.0.0.1 dbname=POLYMER_KB",
    ):
        with pytest.raises(ValueError, match="frozen v1"):
            mod.assert_not_frozen_v1(blocked_dsn)
    for invalid_dsn in ("", "postgresql://user:pass@127.0.0.1:5432/", "host=127.0.0.1 port=5432"):
        with pytest.raises(ValueError):
            mod.assert_not_frozen_v1(invalid_dsn)


def test_verifier_min_role_excludes_rate_and_duration_units() -> None:
    from polymer_kb.ingestion.verifier import _roles_in

    for unit_text in (
        "g/10min",
        "g/10 min",
        "g/10-min",
        "dg/min",
        "cm3/10min",
        "cm³/10min",
        "ml/10min",
        "µL/min",
        "μL/min",
        "uL/min",
        "mm/min",
        "°C/min",
        "° C/min",
        "deg C/min",
        "degC/min",
        "deg F/min",
        "K/min",
        "mPa/min",
        "psi/min",
        "lb/min",
        "J/min",
        "kJ/min",
        "%/min",
        "kN/min",
        "rad/min",
        "L/min",
        "hold 10 min",
        "Typical (g/10min)",
    ):
        assert "min" not in _roles_in(unit_text), f"false min role for {unit_text!r}"

    for role_header in (
        "50 min",
        "100 min.",
        "10 min. strength",
        "Lot L / Min",
        "Sample K / Min",
        "Batch G / Min",
        "Run In / Min",
        "Max / 10 Min",
        "Min",
        "Min.",
        "Minimum",
        "min value",
        "(min)",
        "最小值",
        "Min (g/10min)",
    ):
        assert "min" in _roles_in(role_header), f"missing min role for {role_header!r}"

    assert set(_roles_in("Max/Min")) == {"max", "min"}
    assert set(_roles_in("Typical/Min")) == {"typical", "min"}


def test_pg_rollback_e2e_ingestion_and_gate(tmp_path: Path) -> None:
    url = _stress100_url()
    try:
        conn = psycopg.connect(url, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"polymer_kb_stress100 not reachable: {exc}")
    mod = _load_eval_module()
    with conn:
        before_counts = mod._table_counts(conn)

    rows = mod.load_benchmark()
    report = mod.run_pg_rollback_eval(rows, url, tmp_path / "llm_cache")
    assert report["ok"] is True, report["failures"]
    assert report["rolled_back_cleanly"] is True
    assert report["gate_passed"] == report["gate_total"] == 33
    assert report["counts_before"] == before_counts
    assert report["counts_after"] == before_counts

    with psycopg.connect(url, connect_timeout=3) as verify_conn:
        after_counts = mod._table_counts(verify_conn)
    assert after_counts == before_counts
