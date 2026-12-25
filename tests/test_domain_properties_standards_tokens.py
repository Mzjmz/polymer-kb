"""Property vocabulary, standard families, and exact-token symmetry."""

from __future__ import annotations

import pytest

from polymer_kb.domain.conditions import cond_field_equal
from polymer_kb.domain.identity import extract_exact_tokens
from polymer_kb.domain.intervals import DEFAULT_REL_EPS, InvalidIntervalError, compute_tol
from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    UL94_RATINGS,
    OutOfPhysicalBoundsError,
    UnknownPropertyError,
    UnsupportedUnitError,
    normalize_property_value,
)
from polymer_kb.domain.standards import normalize_test_standard

_PROPERTY_ORDER = (
    "density",
    "water_absorption_24h",
    "mold_shrinkage",
    "tensile_strength",
    "tensile_modulus",
    "elongation_at_break",
    "flexural_strength",
    "flexural_modulus",
    "notched_impact_kj_m2",
    "notched_impact_j_m",
    "hdt",
    "glass_transition_temp",
    "melting_temp",
    "cte",
    "volume_resistivity",
    "dielectric_constant",
    "ul94_rating",
)


def test_vocabulary_covers_seventeen_prd_properties() -> None:
    assert tuple(PROPERTY_VOCABULARY)[:17] == _PROPERTY_ORDER
    assert len(PROPERTY_VOCABULARY) == 26
    expected = {
        "density": ("Physical", "g/cm3", 0.8, 3.5, 1e-4),
        "water_absorption_24h": ("Physical", "%", 0.0, 15.0, 1e-4),
        "mold_shrinkage": ("Physical", "%", 0.01, 5.0, 1e-4),
        "tensile_strength": ("Mechanical", "MPa", 5.0, 500.0, 1e-4),
        "tensile_modulus": ("Mechanical", "MPa", 50.0, 60000.0, 1e-3),
        "elongation_at_break": ("Mechanical", "%", 0.1, 1000.0, 1e-4),
        "flexural_strength": ("Mechanical", "MPa", 10.0, 600.0, 1e-4),
        "flexural_modulus": ("Mechanical", "MPa", 50.0, 60000.0, 1e-3),
        "notched_impact_kj_m2": ("Mechanical", "kJ/m2", 0.5, 200.0, 1e-4),
        "notched_impact_j_m": ("Mechanical", "J/m", 5.0, 2000.0, 1e-3),
        "hdt": ("Thermal", "degC", 30.0, 350.0, 1e-4),
        "glass_transition_temp": ("Thermal", "degC", -120.0, 350.0, 1e-4),
        "melting_temp": ("Thermal", "degC", 50.0, 420.0, 1e-4),
        "cte": ("Thermal", "ppm/K", 1.0, 300.0, 1e-4),
        "volume_resistivity": ("Electrical", "Ohm*cm", 1e6, 1e19, 0.0),
        "dielectric_constant": ("Electrical", "dimensionless", 1.5, 20.0, 1e-4),
    }
    for name, (category, unit, low, high, eps) in expected.items():
        spec = PROPERTY_VOCABULARY[name]
        assert spec.category == category
        assert spec.si_unit == unit
        assert spec.physical_min == low
        assert spec.physical_max == high
        assert spec.abs_eps == eps
        assert spec.allowed_units
        assert spec.enum_values is None
    ul94 = PROPERTY_VOCABULARY["ul94_rating"]
    assert ul94.category == "Flame"
    assert ul94.si_unit == "enum"
    assert ul94.abs_eps is None
    assert ul94.enum_values == UL94_RATINGS
    assert UL94_RATINGS == frozenset({"V-0", "V-1", "V-2", "HB", "5VA", "5VB"})
    assert "J/m" in PROPERTY_VOCABULARY["notched_impact_kj_m2"].rejected_units
    assert "kJ/m²" in PROPERTY_VOCABULARY["notched_impact_j_m"].rejected_units


@pytest.mark.parametrize(
    ("name", "raw", "unit", "expected"),
    [
        ("density", "1.14", "g/cm3", 1.14),
        ("density", "1.14", "g/cm³", 1.14),
        ("density", "1.14", "g/cc", 1.14),
        ("density", "1140", "kg/m³", 1.14),
        ("water_absorption_24h", "1.5", "%", 1.5),
        ("mold_shrinkage", "0.2", "%", 0.2),
        ("mold_shrinkage", "0.002", "mm/mm", 0.2),
        ("tensile_strength", "185", "MPa", 185.0),
        ("tensile_strength", "0.185", "GPa", 185.0),
        ("tensile_strength", "1000", "psi", 6.89476),
        ("tensile_modulus", "10000", "MPa", 10000.0),
        ("tensile_modulus", "10", "GPa", 10000.0),
        ("elongation_at_break", "3.5", "%", 3.5),
        ("flexural_strength", "200", "MPa", 200.0),
        ("flexural_modulus", "8", "GPa", 8000.0),
        ("notched_impact_kj_m2", "10", "kJ/m²", 10.0),
        ("notched_impact_kj_m2", "8000", "J/m2", 8.0),
        ("notched_impact_j_m", "100", "J/m", 100.0),
        ("notched_impact_j_m", "10", "ft·lb/in", 533.786),
        ("hdt", "220", "°C", 220.0),
        ("hdt", "428", "°F", 220.0),
        ("hdt", "493.15", "K", 220.0),
        ("glass_transition_temp", "-40", "°C", -40.0),
        ("melting_temp", "260", "degC", 260.0),
        ("cte", "20", "ppm/K", 20.0),
        ("cte", "20", "ppm/°C", 20.0),
        ("volume_resistivity", "1e14", "Ω·cm", 1e14),
        ("volume_resistivity", "1e12", "Ω·m", 1e14),
        ("dielectric_constant", "3.2", None, 3.2),
        ("dielectric_constant", "3.2", "dimensionless", 3.2),
    ],
)
def test_whitelist_conversions(name: str, raw: str, unit: str | None, expected: float) -> None:
    result = normalize_property_value(name, raw, unit)
    assert result.ok is True
    assert result.failure_reason is None
    assert result.si_unit == PROPERTY_VOCABULARY[name].si_unit
    assert result.si_lower == pytest.approx(expected)
    assert result.si_upper == pytest.approx(expected)
    assert result.enum_value_std is None


def test_range_and_inequality_flags_survive_conversion() -> None:
    span = normalize_property_value("tensile_strength", "110-125", "MPa")
    assert span.ok is True
    assert span.value_relation == "range_closed"
    assert span.si_lower == pytest.approx(110.0)
    assert span.si_upper == pytest.approx(125.0)
    assert span.si_lower_inclusive is True
    assert span.si_upper_inclusive is True

    greater = normalize_property_value("tensile_strength", "> 220", "MPa")
    assert greater.value_relation == "gt"
    assert greater.si_lower == pytest.approx(220.0)
    assert greater.si_upper is None
    assert greater.si_lower_inclusive is False

    approximate = normalize_property_value("hdt", "~185", "°C")
    assert approximate.value_relation == "approx"
    assert approximate.is_approximate is True
    assert approximate.si_lower == pytest.approx(185.0)


def test_impact_units_are_not_cross_converted() -> None:
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("notched_impact_kj_m2", "10", "J/m")
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("notched_impact_kj_m2", "2", "ft·lb/in")
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("notched_impact_j_m", "8", "kJ/m²")
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("notched_impact_j_m", "8", "J/m²")
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("density", "1.14", "lb/ft3")


def test_cte_scale_is_required_and_applied() -> None:
    for unit in ("/K", "/°C", "1/K", "K^-1"):
        with pytest.raises(UnsupportedUnitError, match="scale factor"):
            normalize_property_value("cte", "20", unit)

    micro = normalize_property_value("cte", "12", "10⁻⁵/K")
    ascii_micro = normalize_property_value("cte", "12", "10^-5/°C")
    scientific = normalize_property_value("cte", "12", "1e-5/K")
    hundred = normalize_property_value("cte", "2", "10⁻⁴/K")
    ppm = normalize_property_value("cte", "12", "10⁻⁶/K")
    assert micro.ok and ascii_micro.ok and scientific.ok
    assert micro.si_lower == pytest.approx(120.0)
    assert ascii_micro.si_lower == pytest.approx(120.0)
    assert scientific.si_lower == pytest.approx(120.0)
    assert hundred.si_lower == pytest.approx(200.0)
    assert ppm.si_lower == pytest.approx(12.0)

    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("cte", "2", "10^-7/K")


def test_volume_resistivity_uses_pure_relative_epsilon() -> None:
    spec = PROPERTY_VOCABULARY["volume_resistivity"]
    assert spec.abs_eps == 0.0
    assert compute_tol(10.0, property_name_std="volume_resistivity") == pytest.approx(
        DEFAULT_REL_EPS * 10.0
    )
    assert compute_tol(10.0) == pytest.approx(1e-4)


def test_physical_bounds_are_marked_and_not_admitted() -> None:
    too_light = normalize_property_value("density", "0.1", "g/cm³")
    assert too_light.ok is False
    assert too_light.failure_code == "out_of_physical_bounds"
    assert too_light.si_lower == pytest.approx(0.1)
    assert "density" in (too_light.failure_reason or "")
    with pytest.raises(OutOfPhysicalBoundsError):
        too_light.raise_for_status()

    straddling = normalize_property_value("water_absorption_24h", "0-20", "%")
    assert straddling.ok is False
    assert straddling.si_upper == pytest.approx(20.0)

    on_bound = normalize_property_value("density", "0.8", "g/cm3")
    assert on_bound.ok is True
    assert on_bound.si_lower == pytest.approx(0.8)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("V-0", "V-0"),
        ("V0", "V-0"),
        ("v-0", "V-0"),
        ("V 0", "V-0"),
        ("V-1", "V-1"),
        ("V-2", "V-2"),
        ("HB", "HB"),
        ("hb", "HB"),
        ("5VA", "5VA"),
        ("5va", "5VA"),
        ("5VB", "5VB"),
    ],
)
def test_ul94_whitelist(raw: str, expected: str) -> None:
    result = normalize_property_value("ul94_rating", raw, None)
    assert result.ok is True
    assert result.value_relation == "enum"
    assert result.enum_value_std == expected
    assert result.si_lower is None
    assert result.si_upper is None


@pytest.mark.parametrize("raw", ["V-3", "V-4", "5VC", "V0-extra"])
def test_ul94_illegal_ratings_are_rejected(raw: str) -> None:
    result = normalize_property_value("ul94_rating", raw, None)
    assert result.ok is False
    assert result.enum_value_std is None
    assert result.si_lower is None
    assert result.si_upper is None
    assert result.failure_code == "unsupported_enum"


def test_plus_minus_and_bounded_open_do_not_become_closed_intervals() -> None:
    plus_minus = normalize_property_value("tensile_strength", "185 ± 5", "MPa")
    assert plus_minus.value_relation == "plus_minus_unsupported"
    assert plus_minus.si_lower is None
    assert plus_minus.si_upper is None
    assert plus_minus.ok is False

    slash = normalize_property_value("tensile_strength", "185 +/- 5", "MPa")
    assert slash.value_relation == "plus_minus_unsupported"
    assert slash.si_lower is None

    for raw in ("(100, 200]", "[100, 200)", "(100, 200)"):
        opened = normalize_property_value("tensile_strength", raw, "MPa")
        assert opened.value_relation == "bounded_open_unsupported"
        assert opened.si_lower is None
        assert opened.si_upper is None
        assert opened.ok is False

    with pytest.raises(InvalidIntervalError, match="reversed"):
        normalize_property_value("tensile_strength", "200-100", "MPa")


def test_unknown_property_is_rejected() -> None:
    with pytest.raises(UnknownPropertyError):
        normalize_property_value("tensile", "10", "MPa")


@pytest.mark.parametrize(
    ("raw", "family", "specimen"),
    [
        ("ISO 527-2/1A", "ISO 527", "1A"),
        ("ISO 527-2/1B", "ISO 527", "1B"),
        ("ISO 527-1/-2 (1A)", "ISO 527", "1A"),
        ("ISO 179-1/1eA", "ISO 179", "1eA"),
        ("ISO 180/1A", "ISO 180", "1A"),
        ("ISO 75-2/Af", "ISO 75", "Af"),
        ("ASTM D638 Type I", "ASTM D638", "Type I"),
        ("ASTM D256", "ASTM D256", None),
        ("ASTM D648", "ASTM D648", None),
        ("UL 94", "UL 94", None),
        ("UL94", "UL 94", None),
        ("IEC 60250", "IEC 60250", None),
        ("IEC 62631-3-1", "IEC 62631", None),
    ],
)
def test_standard_family_and_specimen(raw: str, family: str, specimen: str | None) -> None:
    normalized = normalize_test_standard(raw)
    assert normalized.family == family
    assert normalized.specimen_code == specimen


def test_iso_527_specimens_share_a_family_and_do_not_match() -> None:
    type_1a = normalize_test_standard("ISO 527-2/1A")
    type_1b = normalize_test_standard("ISO 527-2/1B")
    assert type_1a.family == type_1b.family == "ISO 527"
    assert type_1a.specimen_code == "1A"
    assert type_1b.specimen_code == "1B"
    assert cond_field_equal("specimen_code", type_1a.specimen_code, type_1b.specimen_code) is False
    assert cond_field_equal("test_standard_family", type_1a.family, type_1b.family) is True


def test_blank_standard_is_null() -> None:
    assert normalize_test_standard(None).family is None
    assert normalize_test_standard(None).specimen_code is None
    assert normalize_test_standard("  ").family is None
    assert normalize_test_standard("").specimen_code is None


def test_exact_tokens_do_not_truncate_grades_and_stay_symmetric() -> None:
    indexed = extract_exact_tokens("Zytel® 70G33L NC010 PA66 V-0 ISO 527")
    assert indexed == ["70G33L", "NC010", "PA66", "V-0", "ISO", "527"]
    assert extract_exact_tokens("Zytel 70G33L") == ["70G33L"]
    assert "70G33" not in extract_exact_tokens("Zytel 70G33L")
    assert set(extract_exact_tokens("70G33")).isdisjoint(extract_exact_tokens("Zytel 70G33L"))

    query = extract_exact_tokens("70G33L V0 iso 527")
    assert query == ["70G33L", "V-0", "ISO", "527"]
    assert set(query).issubset(indexed)
    assert extract_exact_tokens("70G30HSL") == ["70G30HSL"]
    assert "PA6" in extract_exact_tokens("PA6 and PA66")
    assert "PA66" in extract_exact_tokens("PA6 and PA66")


def test_alias_registry_adds_canonical_tokens_without_prefixes() -> None:
    tokens = extract_exact_tokens(
        "see Zytel 70G33L",
        {"Zytel 70G33L": ["NC010", "Zytel"]},
    )
    assert "70G33L" in tokens
    assert "NC010" in tokens
    assert "ZYTEL" in tokens
    assert "70G33" not in tokens

    missed = extract_exact_tokens("Zytel 70G33L", {"70G33": ["NC010"]})
    assert missed == ["70G33L"]
    assert "NC010" not in missed

    truncated = extract_exact_tokens("Zytel 70G33L", {"70G33L": ["70G33"]})
    assert "70G33" not in truncated
    assert truncated == ["70G33L"]
