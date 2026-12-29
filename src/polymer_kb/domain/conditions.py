"""NULL-aware test-condition equality (PRD §3.5).

NULL is never coerced to 0. ``0.0`` compared with ``None`` is a different
condition, not a match.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

ConditionState = Literal["dry", "conditioned", "unspecified"]

NULLABLE_CONDITION_FIELDS: tuple[str, ...] = (
    "condition_temp_c",
    "condition_humidity_pct",
    "condition_thickness_mm",
    "condition_load_mpa",
    "condition_frequency_hz",
    "specimen_code",
    "test_standard_family",
)
EXTENDED_CONDITION_FIELDS: tuple[str, ...] = (
    "condition_load_kg",
    "condition_direction",
)
ALL_CONDITION_FIELDS: tuple[str, ...] = NULLABLE_CONDITION_FIELDS + EXTENDED_CONDITION_FIELDS

TEMP_ABS_TOL_C = 2.0
HUMIDITY_ABS_TOL_PCT = 5.0
THICKNESS_ABS_TOL_MM = 0.05
LOAD_ABS_TOL_MPA = 0.05
LOAD_ABS_TOL_KG = 0.05
FREQUENCY_REL_TOL = 0.05
VALID_DIRECTIONS: frozenset[str] = frozenset({"MD", "TD", "ISO", "IN_PLANE", "THROUGH_PLANE"})

_ABS_TOLERANCES = {
    "condition_temp_c": TEMP_ABS_TOL_C,
    "condition_humidity_pct": HUMIDITY_ABS_TOL_PCT,
    "condition_thickness_mm": THICKNESS_ABS_TOL_MM,
    "condition_load_mpa": LOAD_ABS_TOL_MPA,
    "condition_load_kg": LOAD_ABS_TOL_KG,
}
_EXACT_FIELDS = frozenset({"specimen_code", "test_standard_family", "condition_direction"})
_ROLE_BUCKETS = {
    "typical": "typical_or_nominal",
    "nominal": "typical_or_nominal",
    "min": "min",
    "max": "max",
    "unspecified": "unspecified",
}


@dataclass(frozen=True, slots=True)
class TestCondition:
    """One comparable test-condition key. Nullable fields default to NULL."""

    condition_state: ConditionState = "unspecified"
    condition_temp_c: float | None = None
    condition_humidity_pct: float | None = None
    condition_thickness_mm: float | None = None
    condition_load_mpa: float | None = None
    condition_load_kg: float | None = None
    condition_frequency_hz: float | None = None
    condition_direction: str | None = None
    specimen_code: str | None = None
    test_standard_family: str | None = None

    def __post_init__(self) -> None:
        if self.condition_state not in {"dry", "conditioned", "unspecified"}:
            raise ValueError(f"unsupported condition_state: {self.condition_state!r}")
        if self.condition_direction is not None:
            normalized = str(self.condition_direction).strip().upper()
            if normalized not in VALID_DIRECTIONS:
                raise ValueError(
                    f"unsupported condition_direction: {self.condition_direction!r}"
                )
            object.__setattr__(self, "condition_direction", normalized)


def cond_field_equal(field_name: str, a: Any, b: Any) -> bool:
    """Three-way NULL equality for one of the seven nullable condition columns.

    1. Both NULL → True.
    2. Exactly one NULL → False, including ``0.0`` versus ``None``.
    3. Both present → absolute or relative tolerance, or exact string equality.
    """

    if field_name not in ALL_CONDITION_FIELDS:
        raise ValueError(f"unknown condition field: {field_name}")
    if a is None and b is None:
        return True
    if (a is None) != (b is None):
        return False
    if field_name in _EXACT_FIELDS:
        return a == b
    if field_name == "condition_frequency_hz":
        left = float(a)
        right = float(b)
        scale = max(abs(left), abs(right))
        return abs(left - right) <= FREQUENCY_REL_TOL * scale + 1e-12
    tolerance = _ABS_TOLERANCES[field_name]
    return abs(float(a) - float(b)) <= tolerance + 1e-9


def conditions_equal(c1: TestCondition, c2: TestCondition) -> bool:
    """True when state matches and every nullable column matches."""

    if c1.condition_state != c2.condition_state:
        return False
    return all(
        cond_field_equal(field_name, getattr(c1, field_name), getattr(c2, field_name))
        for field_name in ALL_CONDITION_FIELDS
    )


def value_role_bucket(role: str) -> str:
    """Map a value role onto the conflict-equivalence bucket.

    ``typical`` and ``nominal`` share ``typical_or_nominal``. ``min`` and
    ``max`` stay independent. ``unspecified`` is its own bucket and is not
    auto-admitted.
    """

    key = role.strip().lower()
    try:
        return _ROLE_BUCKETS[key]
    except KeyError as exc:
        raise ValueError(f"unknown value_role: {role!r}") from exc
