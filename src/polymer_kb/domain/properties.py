"""Polymer property vocabulary, unit whitelist, and value normalization (PRD §3.5)."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from polymer_kb.domain.intervals import InvalidIntervalError, parse_value_expression

Converter = Callable[[float], float]

UL94_RATINGS = frozenset({"V-0", "V-1", "V-2", "HB", "5VA", "5VB"})
UL94_ORDER: Mapping[str, int] = MappingProxyType(
    {
        "5VA": 5,
        "5VB": 4,
        "V-0": 3,
        "V-1": 2,
        "V-2": 1,
        "HB": 0,
    }
)

_SUPERSCRIPT_DIGITS = {
    "⁰": "0",
    "¹": "1",
    "²": "2",
    "³": "3",
    "⁴": "4",
    "⁵": "5",
    "⁶": "6",
    "⁷": "7",
    "⁸": "8",
    "⁹": "9",
    "⁻": "-",
    "⁺": "+",
}
_TEMPERATURE_PROPERTIES = frozenset(
    {
        "hdt",
        "glass_transition_temp",
        "melting_temp",
        "glow_wire_ignition_temp",
        "glow_wire_flammability_index",
        "vicat_softening_temp",
    }
)
_CTE_EXP_RE = re.compile(r"^(?:10\^(-?\d+)|1e(-?\d+))/(k|degc|c)$")
_CTE_BARE_RE = re.compile(r"^(?:1/)?(?:k|c|degc)(?:\^-1)?$|^/(?:k|c|degc)$")
_CTE_PPM = frozenset({"ppm/k", "ppm/degc", "ppm/c"})
_ENUM_UNIT_KEYS = frozenset({"", "-", "1", "enum", "ul94", "ul94rating"})
_UL94_RE = re.compile(r"V-?([0-9])")


class UnsupportedUnitError(ValueError):
    """Source unit is outside the property whitelist."""

    def __init__(
        self,
        property_name_std: str,
        raw_unit: str | None,
        message: str | None = None,
    ) -> None:
        self.property_name_std = property_name_std
        self.raw_unit = raw_unit
        detail = message or f"unit {raw_unit!r} is not allowed for {property_name_std}"
        super().__init__(detail)


class OutOfPhysicalBoundsError(ValueError):
    """A converted SI endpoint is outside the property's physical bounds."""

    def __init__(
        self,
        property_name_std: str,
        si_lower: float | None,
        si_upper: float | None,
        message: str,
    ) -> None:
        self.property_name_std = property_name_std
        self.si_lower = si_lower
        self.si_upper = si_upper
        super().__init__(message)


class UnknownPropertyError(ValueError):
    """``property_name_std`` is not in the 33-item vocabulary."""

    def __init__(self, property_name_std: str) -> None:
        self.property_name_std = property_name_std
        super().__init__(f"unknown property_name_std: {property_name_std!r}")


@dataclass(frozen=True, slots=True)
class PropertySpec:
    """One standard property: category, SI unit, whitelist, bounds, and epsilon."""

    category: str
    property_name_std: str
    si_unit: str
    allowed_units: tuple[str, ...]
    physical_min: float | None
    physical_max: float | None
    abs_eps: float | None
    enum_values: frozenset[str] | None = None
    rejected_units: tuple[str, ...] = ()
    extended_min: float | None = None
    extended_max: float | None = None
    exclusive_min: bool = False

    @property
    def is_enum(self) -> bool:
        return self.enum_values is not None


@dataclass(frozen=True, slots=True)
class PropertyNormalizationResult:
    """Normalized value, or a marked rejection that must not be auto-admitted."""

    property_name_std: str
    raw_value_str: str
    raw_unit: str | None
    value_relation: str
    si_unit: str | None
    si_lower: float | None
    si_upper: float | None
    si_lower_inclusive: bool
    si_upper_inclusive: bool
    is_approximate: bool
    enum_value_std: str | None
    ok: bool
    failure_reason: str | None = None
    failure_code: str | None = None
    si_mean: float | None = None
    si_sd: float | None = None

    def raise_for_status(self) -> None:
        """Raise when the value is not admissible.

        Physical-bound failures raise ``OutOfPhysicalBoundsError``. Other
        marked rejections raise ``ValueError``.
        """

        if self.ok:
            return
        if self.failure_code == "out_of_physical_bounds":
            raise OutOfPhysicalBoundsError(
                self.property_name_std,
                self.si_lower,
                self.si_upper,
                self.failure_reason or "out of physical bounds",
            )
        raise ValueError(self.failure_reason or self.failure_code or "normalization failed")


def _multiply(factor: float) -> Converter:
    def convert(value: float) -> float:
        return value * factor

    return convert


def _divide(divisor: float) -> Converter:
    def convert(value: float) -> float:
        return value / divisor

    return convert


def _identity(value: float) -> float:
    return value


def _fahrenheit_to_celsius(value: float) -> float:
    return (value - 32.0) * 5.0 / 9.0


def _kelvin_to_celsius(value: float) -> float:
    return value - 273.15


_STRESS_UNITS: dict[str, Converter] = {
    "mpa": _identity,
    "gpa": _multiply(1000.0),
    "psi": _multiply(0.00689476),
}
_PERCENT = {"%": _identity}

_VOLUME_RESISTIVITY_CASE_SENSITIVE_UNITS: dict[str, Converter] = {
    "tohm*cm": _multiply(1e12),
    "tohm-cm": _multiply(1e12),
    "tohmcm": _multiply(1e12),
    "gohm*cm": _multiply(1e9),
    "gohm-cm": _multiply(1e9),
    "gohmcm": _multiply(1e9),
    "Mohm*cm": _multiply(1e6),
    "Mohm-cm": _multiply(1e6),
    "Mohmcm": _multiply(1e6),
    "kohm*cm": _multiply(1e3),
    "kohm-cm": _multiply(1e3),
    "kohmcm": _multiply(1e3),
    "mohm*cm": _multiply(1e-3),
    "mohm-cm": _multiply(1e-3),
    "mohmcm": _multiply(1e-3),
    "tohm*m": _multiply(1e14),
    "tohm-m": _multiply(1e14),
    "tohmm": _multiply(1e14),
    "gohm*m": _multiply(1e11),
    "gohm-m": _multiply(1e11),
    "gohmm": _multiply(1e11),
    "Mohm*m": _multiply(1e8),
    "Mohm-m": _multiply(1e8),
    "Mohmm": _multiply(1e8),
    "kohm*m": _multiply(1e5),
    "kohm-m": _multiply(1e5),
    "kohmm": _multiply(1e5),
    "mohm*m": _multiply(1e-1),
    "mohm-m": _multiply(1e-1),
    "mohmm": _multiply(1e-1),
}

_SURFACE_RESISTIVITY_CASE_SENSITIVE_UNITS: dict[str, Converter] = {
    "tohm/sq": _multiply(1e12),
    "gohm/sq": _multiply(1e9),
    "Mohm/sq": _multiply(1e6),
    "kohm/sq": _multiply(1e3),
    "mohm/sq": _multiply(1e-3),
    "ohm/sq": _identity,
}

_FACTOR_TABLES: dict[str, dict[str, Converter]] = {
    "density": {
        "g/cm3": _identity,
        "g/cm^3": _identity,
        "gcm-3": _identity,
        "g*cm-3": _identity,
        "g/cc": _identity,
        "kg/m3": _divide(1000.0),
        "kg/m^3": _divide(1000.0),
    },
    "water_absorption_24h": dict(_PERCENT),
    "mold_shrinkage": {
        "%": _identity,
        "mm/mm": _multiply(100.0),
    },
    "tensile_strength": _STRESS_UNITS,
    "tensile_modulus": _STRESS_UNITS,
    "elongation_at_break": dict(_PERCENT),
    "flexural_strength": _STRESS_UNITS,
    "flexural_modulus": _STRESS_UNITS,
    "notched_impact_kj_m2": {
        "kj/m2": _identity,
        "kj/m^2": _identity,
        "kj*m-2": _identity,
        "kj*m^-2": _identity,
        "j/m2": _divide(1000.0),
        "j/m^2": _divide(1000.0),
    },
    "notched_impact_j_m": {
        "j/m": _identity,
        "ft*lb/in": _multiply(53.3786),
        "ft-lb/in": _multiply(53.3786),
        "ftlb/in": _multiply(53.3786),
        "ft*lbf/in": _multiply(53.3786),
        "ft-lbf/in": _multiply(53.3786),
        "ftlbf/in": _multiply(53.3786),
    },
    "volume_resistivity": {
        "ohm*cm": _identity,
        "ohm-cm": _identity,
        "ohmcm": _identity,
        "ohm*m": _multiply(100.0),
        "ohm-m": _multiply(100.0),
        "ohmm": _multiply(100.0),
    },
    "melt_flow_rate": {
        "g/10min": _identity,
        "dg/min": _identity,
    },
    "limiting_oxygen_index": {
        "%": _identity,
        "vol%": _identity,
    },
    "comparative_tracking_index": {
        "v": _identity,
        "volt": _identity,
        "volts": _identity,
    },
    "flexural_strain": dict(_PERCENT),
    "compressive_strength": _STRESS_UNITS,
    "unnotched_impact_kj_m2": {
        "kj/m2": _identity,
        "kj/m^2": _identity,
        "kj*m-2": _identity,
        "kj*m^-2": _identity,
        "kjm-2": _identity,
        "kjm^-2": _identity,
        "mj/mm2": _identity,
        "mj/mm^2": _identity,
        "j/m2": _divide(1000.0),
        "j/m^2": _divide(1000.0),
    },
    "unnotched_impact_j_m": {
        "j/m": _identity,
        "j/cm": _multiply(100.0),
        "ft*lb/in": _multiply(53.37866),
        "ft-lb/in": _multiply(53.37866),
        "ftlb/in": _multiply(53.37866),
        "ft*lbf/in": _multiply(53.37866),
        "ft-lbf/in": _multiply(53.37866),
        "ftlbf/in": _multiply(53.37866),
        "kgf*cm/cm": _multiply(98.0665),
        "kgf-cm/cm": _multiply(98.0665),
        "kgfcm/cm": _multiply(98.0665),
    },
    "shore_hardness_d": {
        "shored": _identity,
        "shore-d": _identity,
        "hd": _identity,
        "scaled": _identity,
        "scale-d": _identity,
    },
    "shore_hardness_a": {
        "shorea": _identity,
        "shore-a": _identity,
        "ha": _identity,
        "scalea": _identity,
        "scale-a": _identity,
    },
    "surface_resistivity": {
        "ohm/sq": _identity,
        "ohm/□": _identity,
    },
    "dielectric_strength": {
        "kv/mm": _identity,
        "kvmm-1": _identity,
        "kvmm^-1": _identity,
        "kv*mm-1": _identity,
        "kv*mm^-1": _identity,
        "mv/m": _identity,
        "mvm-1": _identity,
        "mvm^-1": _identity,
        "mv*m-1": _identity,
        "mv*m^-1": _identity,
        "v/mil": _multiply(0.0393700787),
        "kv/cm": _multiply(0.1),
        "v/mm": _multiply(0.001),
    },
    "thermal_conductivity": {
        "w/(m*k)": _identity,
        "w/(mk)": _identity,
        "w/m*k": _identity,
        "w/mk": _identity,
        "wm-1k-1": _identity,
        "wm^-1k^-1": _identity,
        "w*m^-1*k^-1": _identity,
        "w*m-1*k-1": _identity,
        "w/(m*degc)": _identity,
        "w/m*degc": _identity,
        "w/mdegc": _identity,
        "w/m*c": _identity,
        "btu*in/(h*ft^2*degf)": _multiply(0.1442279),
        "btu*in/(h*ft2*degf)": _multiply(0.1442279),
        "btu*in/(h*ft^2*f)": _multiply(0.1442279),
        "btu*in/(h*ft2*f)": _multiply(0.1442279),
        "btu*in/(hr*ft^2*degf)": _multiply(0.1442279),
        "btu*in/(hr*ft2*degf)": _multiply(0.1442279),
        "btu*in/(hr*ft^2*f)": _multiply(0.1442279),
        "btu*in/(hr*ft2*f)": _multiply(0.1442279),
    },
}


def _spec(
    category: str,
    property_name_std: str,
    si_unit: str,
    allowed_units: tuple[str, ...],
    physical_min: float | None,
    physical_max: float | None,
    abs_eps: float | None,
    enum_values: frozenset[str] | None = None,
    rejected_units: tuple[str, ...] = (),
    extended_min: float | None = None,
    extended_max: float | None = None,
    exclusive_min: bool = False,
) -> PropertySpec:
    return PropertySpec(
        category=category,
        property_name_std=property_name_std,
        si_unit=si_unit,
        allowed_units=allowed_units,
        physical_min=physical_min,
        physical_max=physical_max,
        abs_eps=abs_eps,
        enum_values=enum_values,
        rejected_units=rejected_units,
        extended_min=extended_min,
        extended_max=extended_max,
        exclusive_min=exclusive_min,
    )


PROPERTY_VOCABULARY: Mapping[str, PropertySpec] = MappingProxyType(
    {
        spec.property_name_std: spec
        for spec in (
            _spec(
                "Physical",
                "density",
                "g/cm3",
                (
                    "g/cm³",
                    "g/cm3",
                    "g cm-3",
                    "g·cm-3",
                    "g·cm⁻³",
                    "kg/m³ (÷1000)",
                    "kg/m3 (÷1000)",
                    "g/cc",
                ),
                0.8,
                3.5,
                1e-4,
            ),
            _spec(
                "Physical",
                "water_absorption_24h",
                "%",
                ("%",),
                0.0,
                15.0,
                1e-4,
            ),
            _spec(
                "Physical",
                "mold_shrinkage",
                "%",
                ("%", "mm/mm (×100)"),
                0.01,
                5.0,
                1e-4,
            ),
            _spec(
                "Mechanical",
                "tensile_strength",
                "MPa",
                ("MPa", "GPa (×1000)", "psi (×0.00689476)"),
                5.0,
                500.0,
                1e-4,
                extended_max=3500.0,
            ),
            _spec(
                "Mechanical",
                "tensile_modulus",
                "MPa",
                ("MPa", "GPa (×1000)", "psi (×0.00689476)"),
                50.0,
                60000.0,
                1e-3,
                extended_max=300000.0,
            ),
            _spec(
                "Mechanical",
                "elongation_at_break",
                "%",
                ("%",),
                0.1,
                1000.0,
                1e-4,
            ),
            _spec(
                "Mechanical",
                "flexural_strength",
                "MPa",
                ("MPa", "GPa (×1000)", "psi (×0.00689476)"),
                10.0,
                600.0,
                1e-4,
            ),
            _spec(
                "Mechanical",
                "flexural_modulus",
                "MPa",
                ("MPa", "GPa (×1000)", "psi (×0.00689476)"),
                50.0,
                60000.0,
                1e-3,
                extended_max=250000.0,
            ),
            _spec(
                "Mechanical",
                "notched_impact_kj_m2",
                "kJ/m2",
                (
                    "kJ/m²",
                    "kJ/m2",
                    "kJ·m⁻²",
                    "kJ·m^-2",
                    "kJ·m-2",
                    "kJ*m^-2",
                    "J/m² (÷1000)",
                    "J/m2 (÷1000)",
                ),
                0.5,
                200.0,
                1e-4,
                rejected_units=("J/m", "ft·lb/in"),
            ),
            _spec(
                "Mechanical",
                "notched_impact_j_m",
                "J/m",
                ("J/m", "ft·lb/in (×53.3786)"),
                5.0,
                2000.0,
                1e-3,
                rejected_units=("kJ/m²", "J/m²"),
            ),
            _spec(
                "Thermal",
                "hdt",
                "degC",
                ("°C", "°F ((F-32)×5/9)", "K (-273.15)"),
                30.0,
                350.0,
                1e-4,
            ),
            _spec(
                "Thermal",
                "glass_transition_temp",
                "degC",
                ("°C", "°F ((F-32)×5/9)", "K (-273.15)"),
                -120.0,
                350.0,
                1e-4,
                extended_max=450.0,
            ),
            _spec(
                "Thermal",
                "melting_temp",
                "degC",
                ("°C", "°F ((F-32)×5/9)", "K (-273.15)"),
                50.0,
                420.0,
                1e-4,
            ),
            _spec(
                "Thermal",
                "cte",
                "ppm/K",
                (
                    "ppm/K",
                    "ppm/°C",
                    "10⁻⁶/K (×1)",
                    "10^-6/K (×1)",
                    "1e-6/K (×1)",
                    "10⁻⁵/K (×10)",
                    "10^-5/K (×10)",
                    "1e-5/K (×10)",
                    "10⁻⁴/K (×100)",
                    "10^-4/K (×100)",
                    "1e-4/K (×100)",
                ),
                1.0,
                300.0,
                1e-4,
                rejected_units=("/K", "/°C", "1/K"),
            ),
            _spec(
                "Electrical",
                "volume_resistivity",
                "Ohm*cm",
                (
                    "Ω·cm",
                    "Ω·m (×100)",
                    "Ohm·m (×100)",
                    "Ohm*m (×100)",
                    "TΩ·cm (×1e12)",
                    "GΩ·cm (×1e9)",
                    "MΩ·cm (×1e6)",
                    "kΩ·cm (×1e3)",
                    "mΩ·cm (×1e-3)",
                ),
                1e6,
                1e19,
                0.0,
                extended_min=1e-2,
            ),
            _spec(
                "Electrical",
                "dielectric_constant",
                "dimensionless",
                ("dimensionless",),
                1.5,
                20.0,
                1e-4,
            ),
            _spec(
                "Flame",
                "ul94_rating",
                "enum",
                ("V-0", "V-1", "V-2", "HB", "5VA", "5VB"),
                None,
                None,
                None,
                enum_values=UL94_RATINGS,
            ),
            _spec(
                "Processing",
                "melt_flow_rate",
                "g/10min",
                ("g/10min", "g/10 min", "dg/min"),
                0.01,
                1000.0,
                0.005,
                rejected_units=("cm³/10min", "cm3/10min", "ml/10min"),
            ),
            _spec(
                "Flame",
                "limiting_oxygen_index",
                "%",
                ("%", "vol%"),
                10.0,
                100.0,
                0.2,
            ),
            _spec(
                "Electrical",
                "comparative_tracking_index",
                "V",
                ("V", "volt", "volts"),
                50.0,
                600.0,
                5.0,
            ),
            _spec(
                "Flame",
                "glow_wire_ignition_temp",
                "degC",
                ("°C", "°F ((F-32)×5/9)", "K (-273.15)"),
                300.0,
                960.0,
                5.0,
                extended_max=1100.0,
            ),
            _spec(
                "Flame",
                "glow_wire_flammability_index",
                "degC",
                ("°C", "°F ((F-32)×5/9)", "K (-273.15)"),
                300.0,
                960.0,
                5.0,
                extended_max=1100.0,
            ),
            _spec(
                "Thermal",
                "vicat_softening_temp",
                "degC",
                ("°C", "°F ((F-32)×5/9)", "K (-273.15)"),
                30.0,
                450.0,
                1.0,
            ),
            _spec(
                "Mechanical",
                "flexural_strain",
                "%",
                ("%",),
                0.05,
                50.0,
                0.01,
            ),
            _spec(
                "Mechanical",
                "compressive_strength",
                "MPa",
                ("MPa", "GPa (×1000)", "psi (×0.00689476)"),
                1.0,
                1000.0,
                0.5,
                extended_max=2000.0,
            ),
            _spec(
                "Electrical",
                "dissipation_factor",
                "1",
                ("", "-", "1", "dimensionless"),
                1e-6,
                1.0,
                1e-6,
            ),
            _spec(
                "Mechanical",
                "unnotched_impact_kj_m2",
                "kJ/m2",
                (
                    "kJ/m²",
                    "kJ/m2",
                    "kJ·m⁻²",
                    "kJ·m^-2",
                    "kJ·m-2",
                    "kJ*m^-2",
                    "kJ m-2",
                    "mJ/mm²",
                    "mJ/mm2",
                    "J/m² (÷1000)",
                    "J/m2 (÷1000)",
                ),
                0.0,
                500.0,
                1e-4,
                rejected_units=("J/m", "ft·lb/in", "ft-lb/in", "J/cm", "kgf·cm/cm"),
                exclusive_min=True,
            ),
            _spec(
                "Mechanical",
                "unnotched_impact_j_m",
                "J/m",
                (
                    "J/m",
                    "J/cm (×100)",
                    "ft-lb/in (×53.37866)",
                    "ft·lbf/in (×53.37866)",
                    "kgf·cm/cm (×98.0665)",
                ),
                0.0,
                5000.0,
                1e-3,
                rejected_units=("kJ/m²", "kJ/m2", "J/m²", "J/m2", "mJ/mm²", "mJ/mm2"),
                exclusive_min=True,
            ),
            _spec(
                "Mechanical",
                "shore_hardness_d",
                "Shore D",
                ("Shore D", "HD", "Scale D"),
                0.0,
                100.0,
                0.5,
                rejected_units=(
                    "Shore A",
                    "HA",
                    "Scale A",
                    "Shore OO",
                    "Rockwell",
                    "HRM",
                    "HRR",
                    "HRB",
                ),
            ),
            _spec(
                "Mechanical",
                "shore_hardness_a",
                "Shore A",
                ("Shore A", "HA", "Scale A"),
                0.0,
                100.0,
                0.5,
                rejected_units=(
                    "Shore D",
                    "HD",
                    "Scale D",
                    "Shore OO",
                    "Rockwell",
                    "HRM",
                    "HRR",
                    "HRB",
                ),
            ),
            _spec(
                "Electrical",
                "surface_resistivity",
                "Ohm/sq",
                (
                    "Ohm/sq",
                    "Ω/sq",
                    "Ohm/□",
                    "Ω/□",
                    "TOhm/sq (×1e12)",
                    "GOhm/sq (×1e9)",
                    "MOhm/sq (×1e6)",
                    "kOhm/sq (×1e3)",
                    "mOhm/sq (×1e-3)",
                ),
                1e-6,
                1e22,
                0.0,
                rejected_units=(
                    "Ohm·cm",
                    "Ohm*cm",
                    "Ω·cm",
                    "Ohm·m",
                    "Ohm*m",
                    "Ω·m",
                ),
            ),
            _spec(
                "Electrical",
                "dielectric_strength",
                "kV/mm",
                (
                    "kV/mm",
                    "kV mm-1",
                    "MV/m (×1)",
                    "V/mil (×0.0393700787)",
                    "kV/cm (×0.1)",
                    "V/mm (×0.001)",
                ),
                0.0,
                500.0,
                1e-4,
                exclusive_min=True,
            ),
            _spec(
                "Thermal",
                "thermal_conductivity",
                "W/(m*K)",
                (
                    "W/(m*K)",
                    "W/m·K",
                    "W/mK",
                    "W/(m·K)",
                    "W m-1K-1",
                    "W·m^-1·K^-1",
                    "BTU·in/(h·ft²·°F) (×0.1442279)",
                ),
                0.0,
                500.0,
                1e-4,
                exclusive_min=True,
            ),
        )
    }
)


def get_property_spec(property_name_std: str) -> PropertySpec:
    try:
        return PROPERTY_VOCABULARY[property_name_std]
    except KeyError as exc:
        raise UnknownPropertyError(property_name_std) from exc


def abs_eps_for(property_name_std: str) -> float:
    """Absolute epsilon used by ``compute_tol``. Enum properties have none."""

    spec = get_property_spec(property_name_std)
    if spec.abs_eps is None:
        raise ValueError(f"{property_name_std} has no abs_eps")
    return spec.abs_eps


_SPECIALTY_BOUND_FAMILIES: dict[str, frozenset[str]] = {
    "glass_transition_temp": frozenset({"PI", "PBI", "PEEK"}),
    "tensile_strength": frozenset({"CFRP"}),
    "tensile_modulus": frozenset({"CFRP"}),
    "flexural_modulus": frozenset({"CFRP"}),
    "volume_resistivity": frozenset({"CNT", "GRAPHENE"}),
}


def normalize_property_value(
    property_name_std: str,
    raw_value_str: str,
    raw_unit: str | None = None,
    *,
    allow_plus_minus: bool = False,
    allow_specialty_bounds: bool = False,
    polymer_family: str | None = None,
) -> PropertyNormalizationResult:
    """Convert one raw value into SI bounds, an enum, or a marked rejection.

    Unknown source units raise ``UnsupportedUnitError`` (including ``J/m`` on
    ``notched_impact_kj_m2``, area units on ``notched_impact_j_m``, and a CTE
    unit that omits its scale factor). By default ``±`` and bounded open
    intervals return null SI bounds. When ``allow_plus_minus=True``, valid
    ``mean ± sd`` values are converted to closed SI intervals and also expose
    affine-safe ``si_mean`` and ``si_sd``. Endpoints outside the physical window
    come back with ``ok=False`` and ``failure_reason`` set; they are not
    admitted quietly.
    """

    spec = get_property_spec(property_name_std)
    if spec.is_enum:
        return _normalize_enum(spec, raw_value_str, raw_unit)

    parse_source = raw_value_str
    try:
        parsed = parse_value_expression(parse_source, allow_plus_minus=allow_plus_minus)
    except InvalidIntervalError:
        stripped = _strip_matching_trailing_unit(
            raw_value_str,
            raw_unit,
            spec.property_name_std,
        )
        if stripped is None:
            raise
        parse_source = stripped
        parsed = parse_value_expression(parse_source, allow_plus_minus=allow_plus_minus)
    if parsed.value_relation in {"plus_minus_unsupported", "bounded_open_unsupported"}:
        return _rejected_expression(spec, raw_value_str, raw_unit, parsed.value_relation)

    converter = _resolve_converter(spec.property_name_std, raw_unit)
    si_lower = None if parsed.raw_lower is None else converter(parsed.raw_lower)
    si_upper = None if parsed.raw_upper is None else converter(parsed.raw_upper)
    si_mean: float | None = None
    si_sd: float | None = None
    if (
        parsed.value_relation == "plus_minus"
        and si_lower is not None
        and si_upper is not None
    ):
        # Compute mean and sd from converted endpoints so affine units (degF, K)
        # scale sd without applying an additive offset.
        si_mean = (si_lower + si_upper) / 2.0
        si_sd = (si_upper - si_lower) / 2.0
    use_specialty = allow_specialty_bounds or (
        polymer_family is not None
        and polymer_family.strip().upper()
        in _SPECIALTY_BOUND_FAMILIES.get(spec.property_name_std, frozenset())
    )
    bounds_error = _bounds_error(
        spec,
        si_lower,
        si_upper,
        allow_specialty_bounds=use_specialty,
    )
    if bounds_error is not None:
        return PropertyNormalizationResult(
            property_name_std=spec.property_name_std,
            raw_value_str=raw_value_str,
            raw_unit=raw_unit,
            value_relation=parsed.value_relation,
            si_unit=spec.si_unit,
            si_lower=si_lower,
            si_upper=si_upper,
            si_lower_inclusive=parsed.lower_inc,
            si_upper_inclusive=parsed.upper_inc,
            is_approximate=parsed.is_approximate,
            enum_value_std=None,
            ok=False,
            failure_reason=str(bounds_error),
            failure_code="out_of_physical_bounds",
            si_mean=si_mean,
            si_sd=si_sd,
        )
    return PropertyNormalizationResult(
        property_name_std=spec.property_name_std,
        raw_value_str=raw_value_str,
        raw_unit=raw_unit,
        value_relation=parsed.value_relation,
        si_unit=spec.si_unit,
        si_lower=si_lower,
        si_upper=si_upper,
        si_lower_inclusive=parsed.lower_inc,
        si_upper_inclusive=parsed.upper_inc,
        is_approximate=parsed.is_approximate,
        enum_value_std=None,
        ok=True,
        si_mean=si_mean,
        si_sd=si_sd,
    )


def _rejected_expression(
    spec: PropertySpec,
    raw_value_str: str,
    raw_unit: str | None,
    value_relation: str,
) -> PropertyNormalizationResult:
    return PropertyNormalizationResult(
        property_name_std=spec.property_name_std,
        raw_value_str=raw_value_str,
        raw_unit=raw_unit,
        value_relation=value_relation,
        si_unit=spec.si_unit,
        si_lower=None,
        si_upper=None,
        si_lower_inclusive=False,
        si_upper_inclusive=False,
        is_approximate=False,
        enum_value_std=None,
        ok=False,
        failure_reason=value_relation,
        failure_code=value_relation,
    )


def _normalize_enum(
    spec: PropertySpec,
    raw_value_str: str,
    raw_unit: str | None,
) -> PropertyNormalizationResult:
    if raw_unit is not None and _normalize_unit(raw_unit) not in _ENUM_UNIT_KEYS:
        raise UnsupportedUnitError(spec.property_name_std, raw_unit)
    rating = canonicalize_ul94_rating(raw_value_str)
    if rating is None:
        reason = f"unsupported ul94 rating: {raw_value_str!r}"
        return PropertyNormalizationResult(
            property_name_std=spec.property_name_std,
            raw_value_str=raw_value_str,
            raw_unit=raw_unit,
            value_relation="enum",
            si_unit=spec.si_unit,
            si_lower=None,
            si_upper=None,
            si_lower_inclusive=False,
            si_upper_inclusive=False,
            is_approximate=False,
            enum_value_std=None,
            ok=False,
            failure_reason=reason,
            failure_code="unsupported_enum",
        )
    return PropertyNormalizationResult(
        property_name_std=spec.property_name_std,
        raw_value_str=raw_value_str,
        raw_unit=raw_unit,
        value_relation="enum",
        si_unit=spec.si_unit,
        si_lower=None,
        si_upper=None,
        si_lower_inclusive=False,
        si_upper_inclusive=False,
        is_approximate=False,
        enum_value_std=rating,
        ok=True,
    )


def canonicalize_ul94_rating(raw: str) -> str | None:
    """Map ``V0`` / ``v-0`` onto the whitelist. Illegal ratings return None."""

    compact = re.sub(r"[\s_]+", "", raw.strip().upper())
    compact = compact.replace("–", "-").replace("—", "-").replace("−", "-")
    match = _UL94_RE.fullmatch(compact)
    if match is not None:
        compact = f"V-{match.group(1)}"
    if compact in UL94_RATINGS:
        return compact
    return None


def ul94_min_rating_set(rating: str) -> tuple[str, ...]:
    """Return all UL94 ratings at least as flame-retardant as ``rating``.

    For example, ``ul94_min_rating_set("V-0")`` -> ``("5VA", "5VB", "V-0")``.
    """

    canonical = canonicalize_ul94_rating(rating)
    if canonical is None or canonical not in UL94_ORDER:
        raise ValueError(f"unsupported ul94 rating: {rating!r}")
    min_rank = UL94_ORDER[canonical]
    return tuple(
        name
        for name, rank in sorted(UL94_ORDER.items(), key=lambda item: -item[1])
        if rank >= min_rank
    )


def _bounds_error(
    spec: PropertySpec,
    si_lower: float | None,
    si_upper: float | None,
    *,
    allow_specialty_bounds: bool = False,
) -> OutOfPhysicalBoundsError | None:
    effective_min = (
        spec.extended_min
        if (allow_specialty_bounds and spec.extended_min is not None)
        else spec.physical_min
    )
    effective_max = (
        spec.extended_max
        if (allow_specialty_bounds and spec.extended_max is not None)
        else spec.physical_max
    )
    problems: list[str] = []
    if si_lower is not None and effective_min is not None:
        if spec.exclusive_min and si_lower <= effective_min:
            problems.append(f"si_lower {si_lower} <= {effective_min}")
        elif not spec.exclusive_min and si_lower < effective_min:
            problems.append(f"si_lower {si_lower} < {effective_min}")
    if si_lower is not None and effective_max is not None and si_lower > effective_max:
        problems.append(f"si_lower {si_lower} > {effective_max}")
    if si_upper is not None and effective_min is not None:
        if spec.exclusive_min and si_upper <= effective_min:
            problems.append(f"si_upper {si_upper} <= {effective_min}")
        elif not spec.exclusive_min and si_upper < effective_min:
            problems.append(f"si_upper {si_upper} < {effective_min}")
    if si_upper is not None and effective_max is not None and si_upper > effective_max:
        problems.append(f"si_upper {si_upper} > {effective_max}")
    if not problems:
        return None
    detail = "; ".join(problems)
    message = (
        f"{spec.property_name_std} outside physical bounds "
        f"[{effective_min}, {effective_max}]: {detail}"
    )
    return OutOfPhysicalBoundsError(spec.property_name_std, si_lower, si_upper, message)


def _resolve_converter(property_name_std: str, raw_unit: str | None) -> Converter:
    if property_name_std == "cte":
        factor = _cte_factor(raw_unit)
        return _multiply(factor)
    spec = PROPERTY_VOCABULARY.get(property_name_std)
    if spec is not None and spec.rejected_units and raw_unit is not None:
        rejected_keys = {
            key
            for rejected in spec.rejected_units
            for key in _unit_lookup_keys(rejected)
        }
        unit_keys = _unit_lookup_keys(raw_unit)
        if any(key in rejected_keys for key in unit_keys) or (
            property_name_std in {"shore_hardness_d", "shore_hardness_a"}
            and any(key.startswith("rockwell") for key in unit_keys)
        ):
            raise UnsupportedUnitError(
                property_name_std,
                raw_unit,
                f"unit {raw_unit!r} is explicitly rejected for {property_name_std}",
            )
    if property_name_std in _TEMPERATURE_PROPERTIES:
        return _temperature_converter(property_name_std, raw_unit)
    if property_name_std in {"dielectric_constant", "dissipation_factor"}:
        return _dimensionless_converter(property_name_std, raw_unit)
    table = _FACTOR_TABLES[property_name_std]
    if raw_unit is None:
        raise UnsupportedUnitError(property_name_std, raw_unit)
    if property_name_std == "volume_resistivity":
        cs_key = _normalize_resistivity_unit_case_sensitive(raw_unit)
        cs_converter = _VOLUME_RESISTIVITY_CASE_SENSITIVE_UNITS.get(cs_key)
        if cs_converter is not None:
            return cs_converter
    if property_name_std == "surface_resistivity":
        cs_key = _normalize_resistivity_unit_case_sensitive(raw_unit)
        cs_converter = _SURFACE_RESISTIVITY_CASE_SENSITIVE_UNITS.get(cs_key)
        if cs_converter is not None:
            return cs_converter
    for key in _unit_lookup_keys(raw_unit):
        converter = table.get(key)
        if converter is not None:
            return converter
    raise UnsupportedUnitError(property_name_std, raw_unit)


def _cte_factor(raw_unit: str | None) -> float:
    if raw_unit is None or not str(raw_unit).strip():
        raise UnsupportedUnitError(
            "cte",
            raw_unit,
            "CTE unit is missing the required scale factor",
        )
    key = _normalize_unit(raw_unit).replace("{", "").replace("}", "")
    if key in _CTE_PPM:
        return 1.0
    match = _CTE_EXP_RE.fullmatch(key)
    if match is not None:
        exponent = int(match.group(1) if match.group(1) is not None else match.group(2))
        if exponent not in {-6, -5, -4}:
            raise UnsupportedUnitError(
                "cte",
                raw_unit,
                f"CTE scale 10^{exponent} is not in {{10^-6, 10^-5, 10^-4}}",
            )
        return float(10 ** (exponent + 6))
    if _CTE_BARE_RE.fullmatch(key):
        raise UnsupportedUnitError(
            "cte",
            raw_unit,
            f"CTE unit {raw_unit!r} is missing the required scale factor",
        )
    raise UnsupportedUnitError("cte", raw_unit)


def _temperature_converter(property_name_std: str, raw_unit: str | None) -> Converter:
    if raw_unit is None:
        raise UnsupportedUnitError(property_name_std, raw_unit)
    key = _normalize_unit(raw_unit).replace("^", "")
    if key in {"degc", "c"}:
        return _identity
    if key in {"degf", "f"}:
        return _fahrenheit_to_celsius
    if key == "k":
        return _kelvin_to_celsius
    raise UnsupportedUnitError(property_name_std, raw_unit)


def _dimensionless_converter(property_name_std: str, raw_unit: str | None) -> Converter:
    if raw_unit is None:
        return _identity
    key = _normalize_unit(raw_unit)
    if key in {"", "-", "1", "dimensionless", "unitless"}:
        return _identity
    raise UnsupportedUnitError(property_name_std, raw_unit)


def _unit_lookup_keys(raw_unit: str) -> list[str]:
    primary = _normalize_unit(raw_unit)
    folded = primary.replace("^", "")
    keys: list[str] = []
    for key in (primary, folded):
        if key not in keys:
            keys.append(key)
    return keys


_LATEX_COMMAND_RE = re.compile(
    r"\\(?:operatorname|mathrm|text|rm)\s*\{([^{}]*)\}",
    re.IGNORECASE,
)
_LATEX_DEGC_RE = re.compile(
    r"\^\s*\{\s*\\circ\s*\}\s*C|\^\s*\\circ\s*C|\\circ\s*C",
    re.IGNORECASE,
)
_LATEX_DEGF_RE = re.compile(
    r"\^\s*\{\s*\\circ\s*\}\s*F|\^\s*\\circ\s*F|\\circ\s*F",
    re.IGNORECASE,
)


def _unwrap_latex_unit(raw: str) -> str:
    """Turn MinerU math markup into a plain unit before lookup."""

    text = raw
    for _ in range(8):
        updated = _LATEX_COMMAND_RE.sub(r"\1", text)
        if updated == text:
            break
        text = updated
    text = _LATEX_DEGC_RE.sub("degC", text)
    text = _LATEX_DEGF_RE.sub("degF", text)
    text = (
        text.replace("\\Omega", "ohm")
        .replace("\\omega", "ohm")
        .replace("\\mu", "u")
        .replace("\\cdot", "*")
        .replace("\\times", "*")
        .replace("\\,", "")
        .replace("\\ ", "")
        .replace("~", "")
    )
    return text.replace("$", "").replace("{", "").replace("}", "")


def _units_equivalent(
    property_name_std: str,
    left_unit: str,
    right_unit: str,
) -> bool:
    """True when ``left_unit`` and ``right_unit`` normalize to the same unit."""

    if not left_unit.strip() or not right_unit.strip():
        return False
    if property_name_std in {"volume_resistivity", "surface_resistivity"}:
        left_cs = _normalize_resistivity_unit_case_sensitive(left_unit)
        right_cs = _normalize_resistivity_unit_case_sensitive(right_unit)
        for token in ("-",):
            left_cs = left_cs.replace(token, "*")
            right_cs = right_cs.replace(token, "*")
        left_cs = re.sub(r"ohm(cm|m)$", r"ohm*\1", left_cs)
        right_cs = re.sub(r"ohm(cm|m)$", r"ohm*\1", right_cs)
        return left_cs == right_cs
    left_keys = set(_unit_lookup_keys(left_unit))
    right_keys = set(_unit_lookup_keys(right_unit))
    if left_keys & right_keys:
        return True
    if property_name_std in _TEMPERATURE_PROPERTIES:
        temp_aliases = {"c": "degc", "degc": "degc", "f": "degf", "degf": "degf", "k": "k"}
        left_t = {temp_aliases.get(k.replace("^", ""), k) for k in left_keys}
        right_t = {temp_aliases.get(k.replace("^", ""), k) for k in right_keys}
        return bool(left_t & right_t)
    return False


_DIMENSIONLESS_PLACEHOLDER_UNITS = frozenset({"", "1", "-", "dimensionless", "unitless"})


def _strip_matching_trailing_unit(
    raw_value_str: str,
    raw_unit: str | None,
    property_name_std: str,
) -> str | None:
    """Strip a duplicate trailing unit from ``raw_value_str`` only if it matches ``raw_unit``."""

    if raw_unit is None or not raw_unit.strip():
        return None
    if _normalize_unit(raw_unit) in _DIMENSIONLESS_PLACEHOLDER_UNITS:
        return None
    text = raw_value_str.strip()
    if not text:
        return None
    for match in re.finditer(r"\d", text):
        end = match.end()
        prefix = text[:end].rstrip()
        suffix = text[end:].strip()
        if not prefix or not suffix:
            continue
        if _units_equivalent(property_name_std, suffix, raw_unit):
            return prefix
    return None


def _normalize_unit(raw: str) -> str:
    text = _unwrap_latex_unit(raw)
    text = _apply_superscripts(text)
    text = re.sub(r"\s*/\s*", "/", text)
    text = re.sub(r"\s+", "", text)
    text = (
        text.replace("℃", "degC")
        .replace("°C", "degC")
        .replace("°F", "degF")
        .replace("℉", "degF")
        .replace("Ω", "ohm")
        .replace("ω", "ohm")
        .replace("µ", "u")
        .replace("μ", "u")
        .replace("·", "*")
        .replace("⋅", "*")
        .replace("∙", "*")
        .replace("−", "-")
        .replace("–", "-")
        .replace("—", "-")
        .replace("％", "%")
    )
    text = text.replace("ohm.", "ohm*")
    return text.lower()


def _normalize_resistivity_unit_case_sensitive(raw: str) -> str:
    """Preserve M (mega, 1e6) vs m (milli, 1e-3) before ohm lookup."""

    text = _unwrap_latex_unit(raw)
    text = _apply_superscripts(text)
    text = re.sub(r"\s+", "", text)
    text = (
        text.replace("Ω", "ohm")
        .replace("Ω", "ohm")
        .replace("ω", "ohm")
        .replace("·", "*")
        .replace("⋅", "*")
        .replace("∙", "*")
        .replace("−", "-")
        .replace("–", "-")
        .replace("—", "-")
        .replace("ohm.", "ohm*")
    )
    # Normalize "Ohm" to "ohm" and non-M/m SI prefixes without lowercasing "M" vs "m".
    text = re.sub(r"(?i)ohm", "ohm", text)
    text = re.sub(r"/(?:(?i:sq(?:uare)?\.?)|□|▫)$", "/sq", text)
    if text.startswith(("T", "t")) and text[1:].startswith("ohm"):
        text = "t" + text[1:]
    elif text.startswith(("G", "g")) and text[1:].startswith("ohm"):
        text = "g" + text[1:]
    elif text.startswith(("K", "k")) and text[1:].startswith("ohm"):
        text = "k" + text[1:]
    if re.search(r"(?i)cm$", text):
        text = text[:-2] + "cm"
    elif text.endswith("M") and not text.endswith("ohm"):
        text = text[:-1] + "m"
    return text


def _apply_superscripts(text: str) -> str:
    converted: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char not in _SUPERSCRIPT_DIGITS:
            converted.append(char)
            index += 1
            continue
        converted.append("^")
        while index < len(text) and text[index] in _SUPERSCRIPT_DIGITS:
            converted.append(_SUPERSCRIPT_DIGITS[text[index]])
            index += 1
    return "".join(converted)
