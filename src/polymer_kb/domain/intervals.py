"""Single source of truth for normalized intervals (PRD §3.3).

Conflict checks and query predicates must both call this module. Empty
intervals are representable, but comparison helpers reject them so a batch
conflict scan can skip those rows before calling in.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Literal

DEFAULT_REL_EPS = 1e-6
DEFAULT_ABS_EPS = 1e-4

Comparator = Literal["eq", "gt", "gte", "lt", "lte", "between"]
SatisfyPolicy = Literal["strict_guaranteed", "overlap_candidate"]

_INEQUALITY_RELATIONS = frozenset(
    {
        "gt",
        "gte",
        "lt",
        "lte",
        "range_closed",
        "approx",
        "enum",
        "plus_minus",
        "plus_minus_unsupported",
        "bounded_open_unsupported",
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
_PLUS_MINUS_RE = re.compile(r"±|\\pm|\+\s*/\s*-")
_PLUS_MINUS_SPLIT_RE = re.compile(r"±|\+\s*/\s*-")
_OUTER_MATH_RE = re.compile(r"^\$([^$]+)\$$")
_BRACKET_RE = re.compile(r"^\s*([\[\(])\s*(.*?)\s*,\s*(.*?)\s*([\]\)])\s*$")
_COMPARATOR_RE = re.compile(r"^\s*(>=|<=|≥|≤|>|<)\s*(.+?)\s*$")
_APPROX_RE = re.compile(
    r"^\s*(?:~|≈|～|approx\.?|ca\.?|circa)\s*(.+?)\s*$",
    re.IGNORECASE,
)
_RANGE_WORD_RE = re.compile(r"\s*(?:~|～|至|到|\bto\b)\s*", re.IGNORECASE)
_SCI_MUL_RE = re.compile(
    r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+))x10\^([+-]?\d+)$",
    re.IGNORECASE,
)
_SCI_POW10_RE = re.compile(r"^([+-]?)10\^([+-]?\d+)$")
_ENDPOINT_UNIT_RE = re.compile(
    r"^\s*(?P<num>.+?)\s*(?P<unit>(?:GPa|MPa|kPa|psi|kJ/m²|kJ/m2|kJ/m\^2|kJ\s*m-2|mJ/mm²|mJ/mm2|J/m²|J/m2|J/m|J/cm|ft[·*\-]?lbf?/in|kgf[·*\-]?cm/cm|ppm/K|ppm/°C|g/cm³|g/cm3|g/cc|kg/m³|kg/m3|[TGMkm]?(?:Ω|Ohm)/(?:sq|□)|[TGMkm]?(?:Ω|Ohm)[·*\-]?(?:cm|m)|kV/mm|kV\s*mm-1|MV/m|V/mil|kV/cm|V/mm|W/\(m[·*]K\)|W/m[·*]?K|W\s*m-1\s*K-1|BTU[·*]in/\(h[·*]ft[2²][·*]°?F\)|Shore\s*[DA]|Scale\s*[DA]|H[DA]|°C|℃|°F|℉|K|%))\s*$",
    re.IGNORECASE,
)
_PLAIN_NUMBER_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_EU_DECIMAL_COMMA_RE = re.compile(
    r"^([+-]?)(?:(0),(\d{1,4})|(\d{1,3}),(\d{1,2}))((?:[eE][+-]?\d+|x10\^[+-]?\d+)?)$"
)
_COMPARATOR_RELATION = {
    ">": "gt",
    ">=": "gte",
    "≥": "gte",
    "<": "lt",
    "<=": "lte",
    "≤": "lte",
}


class InvalidIntervalError(ValueError):
    """Interval is empty, reversed, or otherwise not comparable."""


class NumericOverflowError(InvalidIntervalError):
    """Numeric literal or scientific expression overflows finite float range."""


@dataclass(frozen=True, slots=True)
class NormalizedInterval:
    """Closed, open, or half-bounded SI interval.

    ``lower is None`` means -infinity and ``upper is None`` means +infinity.
    Both bounds missing is an empty interval: it may be stored for a rejected
    expression, but it is not a comparable interval.
    """

    lower: float | None
    lower_inc: bool
    upper: float | None
    upper_inc: bool
    is_approximate: bool = False
    value_relation: str | None = None

    def __post_init__(self) -> None:
        if (
            self.lower is not None
            and self.upper is not None
            and self.lower > self.upper
        ):
            raise InvalidIntervalError(
                f"reversed interval [{self.lower}, {self.upper}]; refusing to swap endpoints"
            )

    @property
    def is_empty_bounds(self) -> bool:
        return self.lower is None and self.upper is None


@dataclass(frozen=True, slots=True)
class ParsedValueExpression:
    """Raw value text before unit conversion.

    Rejected forms keep ``raw_lower`` and ``raw_upper`` as None. They are never
    rewritten into a closed numeric interval.
    """

    value_relation: str
    raw_lower: float | None = None
    raw_upper: float | None = None
    lower_inc: bool = False
    upper_inc: bool = False
    is_approximate: bool = False
    mean_raw: float | None = None
    sd_raw: float | None = None


def compute_tol(
    target: float,
    abs_eps: float = DEFAULT_ABS_EPS,
    rel_eps: float = DEFAULT_REL_EPS,
    property_name_std: str | None = None,
) -> float:
    """Return ``max(abs_eps, rel_eps * abs(target))``.

    When ``property_name_std`` is set, its vocabulary ``abs_eps`` replaces the
    ``abs_eps`` argument. ``volume_resistivity`` therefore uses a pure relative
    epsilon (``abs_eps = 0``).
    """

    resolved_abs = abs_eps
    if property_name_std is not None:
        from polymer_kb.domain.properties import abs_eps_for

        resolved_abs = abs_eps_for(property_name_std)
    return max(resolved_abs, rel_eps * abs(target))


def strictly_left(a: NormalizedInterval, b: NormalizedInterval, tol: float) -> bool:
    """True when ``a`` is strictly left of ``b`` and the two do not touch.

    Either empty side, or a side whose lower bound is greater than its upper
    bound, raises ``InvalidIntervalError``.
    """

    _require_comparable(a)
    _require_comparable(b)
    if a.upper is None or b.lower is None:
        return False
    if a.upper_inc and b.lower_inc:
        return a.upper < b.lower - tol
    return a.upper <= b.lower


def intervals_intersect(
    i1: NormalizedInterval,
    i2: NormalizedInterval,
    tol: float,
) -> bool:
    """True when the intervals are not strictly ordered either way."""

    _require_comparable(i1)
    _require_comparable(i2)
    return not (strictly_left(i1, i2, tol) or strictly_left(i2, i1, tol))


def interval_satisfies(
    interval: NormalizedInterval,
    comparator: Comparator,
    *,
    value_si: float | None = None,
    value_si_min: float | None = None,
    value_si_max: float | None = None,
    abs_eps: float = DEFAULT_ABS_EPS,
    rel_eps: float = DEFAULT_REL_EPS,
    policy: SatisfyPolicy = "strict_guaranteed",
    allow_approximate: bool = False,
) -> bool:
    """Query truth table aligned with ``strictly_left``.

    Empty bounds are always false and do not raise. Approximate intervals are
    false unless ``allow_approximate`` is set. ``strict_guaranteed`` is the
    default zero-false-pass mode.
    """

    if comparator not in {"eq", "gt", "gte", "lt", "lte", "between"}:
        raise ValueError(f"unsupported comparator: {comparator}")
    if policy not in {"strict_guaranteed", "overlap_candidate"}:
        raise ValueError(f"unsupported interval policy: {policy}")
    if interval.is_empty_bounds:
        return False
    if interval.is_approximate and not allow_approximate:
        return False
    if policy == "strict_guaranteed":
        return _satisfies_strict(
            interval,
            comparator,
            value_si=value_si,
            value_si_min=value_si_min,
            value_si_max=value_si_max,
            abs_eps=abs_eps,
            rel_eps=rel_eps,
        )
    return _satisfies_overlap(
        interval,
        comparator,
        value_si=value_si,
        value_si_min=value_si_min,
        value_si_max=value_si_max,
        abs_eps=abs_eps,
        rel_eps=rel_eps,
    )


def parse_value_expression(
    raw_value_str: str,
    *,
    allow_plus_minus: bool = False,
) -> ParsedValueExpression:
    """Parse a raw property value. Never silently closes an open interval.

    ``185 ± 5``, LaTeX ``$13.7 \\pm 0.5$``, and bounded half-open or fully
    open intervals are explicit rejections by default. When
    ``allow_plus_minus=True``, unambiguous ``mean ± sd`` expressions with
    ``sd >= 0`` become closed intervals ``[mean - sd, mean + sd]`` with
    ``value_relation="plus_minus"``. A reversed range such as ``200-100``
    raises ``InvalidIntervalError`` instead of swapping the endpoints.
    """

    if raw_value_str is None or not str(raw_value_str).strip():
        raise InvalidIntervalError("empty value expression")
    raw = _prepare_expression(str(raw_value_str))
    if _PLUS_MINUS_RE.search(raw):
        if not allow_plus_minus:
            return ParsedValueExpression("plus_minus_unsupported")
        return _parse_plus_minus(raw)

    bracket = _BRACKET_RE.fullmatch(raw)
    if bracket is not None:
        return _parse_bracket(raw, bracket.group(1), bracket.group(2), bracket.group(3), bracket.group(4))

    compared = _COMPARATOR_RE.fullmatch(raw)
    if compared is not None:
        return _parse_comparator(compared.group(1), compared.group(2))

    approximate = _APPROX_RE.fullmatch(raw)
    if approximate is not None:
        value = _parse_number(approximate.group(1))
        return ParsedValueExpression(
            "approx",
            raw_lower=value,
            raw_upper=value,
            lower_inc=True,
            upper_inc=True,
            is_approximate=True,
        )

    try:
        value = _parse_number(raw)
    except NumericOverflowError:
        raise
    except InvalidIntervalError:
        value = None
    if value is not None:
        return ParsedValueExpression(
            "exact",
            raw_lower=value,
            raw_upper=value,
            lower_inc=True,
            upper_inc=True,
        )

    split = _split_range(raw)
    if split is not None:
        lower, upper = _parse_range_endpoints(split[0], split[1])
        if lower > upper:
            raise InvalidIntervalError(
                f"reversed range {raw!r}; refusing to swap endpoints"
            )
        return ParsedValueExpression(
            "range_closed",
            raw_lower=lower,
            raw_upper=upper,
            lower_inc=True,
            upper_inc=True,
        )
    raise InvalidIntervalError(f"unrecognized value expression: {raw!r}")


def _parse_plus_minus(raw: str) -> ParsedValueExpression:
    """Parse ``mean ± sd`` into a closed interval when unambiguous and valid."""

    parts = _PLUS_MINUS_SPLIT_RE.split(raw)
    if len(parts) != 2:
        return ParsedValueExpression("plus_minus_unsupported")
    mean_text, sd_text = parts[0].strip(), parts[1].strip()
    if not mean_text or not sd_text:
        return ParsedValueExpression("plus_minus_unsupported")
    try:
        mean = _parse_number(mean_text)
        sd = _parse_number(sd_text)
    except InvalidIntervalError:
        return ParsedValueExpression("plus_minus_unsupported")
    if not math.isfinite(mean) or not math.isfinite(sd) or sd < 0:
        return ParsedValueExpression("plus_minus_unsupported")
    low = mean if sd == 0 else mean - sd
    high = mean if sd == 0 else mean + sd
    if not math.isfinite(low) or not math.isfinite(high) or low > high:
        return ParsedValueExpression("plus_minus_unsupported")
    return ParsedValueExpression(
        "plus_minus",
        raw_lower=low,
        raw_upper=high,
        lower_inc=True,
        upper_inc=True,
        is_approximate=False,
        mean_raw=mean,
        sd_raw=sd,
    )


def _prepare_expression(raw: str) -> str:
    """Drop one outer ``$...$`` wrapper and spell LaTeX ``\\pm`` as ``±``."""

    text = raw.strip()
    wrapped = _OUTER_MATH_RE.fullmatch(text)
    if wrapped is not None:
        text = wrapped.group(1).strip()
    return text.replace("\\pm", "±")


def _require_comparable(interval: NormalizedInterval) -> None:
    if interval.is_empty_bounds:
        raise InvalidIntervalError("empty interval (lower and upper are both None)")
    if (
        interval.lower is not None
        and interval.upper is not None
        and interval.lower > interval.upper
    ):
        raise InvalidIntervalError(
            f"reversed interval [{interval.lower}, {interval.upper}]"
        )


def _tol(target: float, abs_eps: float, rel_eps: float) -> float:
    return compute_tol(target, abs_eps, rel_eps)


def _require_value(value: float | None, name: str) -> float:
    if value is None:
        raise ValueError(f"{name} is required")
    return value


def _is_exact_point(interval: NormalizedInterval) -> bool:
    if interval.is_approximate or interval.value_relation in _INEQUALITY_RELATIONS:
        return False
    if interval.value_relation not in {None, "exact"}:
        return False
    if interval.lower is None or interval.upper is None:
        return False
    if interval.lower != interval.upper:
        return False
    return interval.lower_inc and interval.upper_inc


def _satisfies_strict(
    interval: NormalizedInterval,
    comparator: Comparator,
    *,
    value_si: float | None,
    value_si_min: float | None,
    value_si_max: float | None,
    abs_eps: float,
    rel_eps: float,
) -> bool:
    if comparator == "between":
        lower_target = _require_value(value_si_min, "value_si_min")
        upper_target = _require_value(value_si_max, "value_si_max")
        return _satisfies_strict(
            interval,
            "gte",
            value_si=lower_target,
            value_si_min=None,
            value_si_max=None,
            abs_eps=abs_eps,
            rel_eps=rel_eps,
        ) and _satisfies_strict(
            interval,
            "lte",
            value_si=upper_target,
            value_si_min=None,
            value_si_max=None,
            abs_eps=abs_eps,
            rel_eps=rel_eps,
        )

    target = _require_value(value_si, "value_si")
    tolerance = _tol(target, abs_eps, rel_eps)
    if comparator == "gte":
        return interval.lower is not None and interval.lower >= target - tolerance
    if comparator == "gt":
        if interval.lower is None:
            return False
        return interval.lower > target or (
            abs(interval.lower - target) <= tolerance and not interval.lower_inc
        )
    if comparator == "lte":
        return interval.upper is not None and interval.upper <= target + tolerance
    if comparator == "lt":
        if interval.upper is None:
            return False
        return interval.upper < target or (
            abs(interval.upper - target) <= tolerance and not interval.upper_inc
        )
    if not _is_exact_point(interval) or interval.lower is None:
        return False
    return abs(interval.lower - target) <= tolerance


def _satisfies_overlap(
    interval: NormalizedInterval,
    comparator: Comparator,
    *,
    value_si: float | None,
    value_si_min: float | None,
    value_si_max: float | None,
    abs_eps: float,
    rel_eps: float,
) -> bool:
    if comparator == "between":
        lower_target = _require_value(value_si_min, "value_si_min")
        upper_target = _require_value(value_si_max, "value_si_max")
        tolerance = max(
            _tol(lower_target, abs_eps, rel_eps),
            _tol(upper_target, abs_eps, rel_eps),
        )
        query = NormalizedInterval(
            lower_target,
            True,
            upper_target,
            True,
            value_relation="range_closed",
        )
        return intervals_intersect(interval, query, tolerance)
    if comparator == "eq":
        target = _require_value(value_si, "value_si")
        point = NormalizedInterval(target, True, target, True, value_relation="exact")
        return intervals_intersect(interval, point, _tol(target, abs_eps, rel_eps))

    target = _require_value(value_si, "value_si")
    tolerance = _tol(target, abs_eps, rel_eps)
    if comparator == "gte":
        if interval.upper is None:
            return True
        if interval.upper_inc:
            return interval.upper >= target - tolerance
        return interval.upper > target
    if comparator == "gt":
        # upper == T does not meet (T, +inf), open or closed.
        return interval.upper is None or interval.upper > target
    if comparator == "lte":
        if interval.lower is None:
            return True
        if interval.lower_inc:
            return interval.lower <= target + tolerance
        return interval.lower < target
    return interval.lower is None or interval.lower < target


def _parse_bracket(
    raw: str,
    left_bracket: str,
    left_text: str,
    right_text: str,
    right_bracket: str,
) -> ParsedValueExpression:
    lower = _parse_number(left_text)
    upper = _parse_number(right_text)
    closed = left_bracket == "[" and right_bracket == "]"
    if not closed:
        return ParsedValueExpression("bounded_open_unsupported")
    if lower > upper:
        raise InvalidIntervalError(f"reversed range {raw!r}; refusing to swap endpoints")
    return ParsedValueExpression(
        "range_closed",
        raw_lower=lower,
        raw_upper=upper,
        lower_inc=True,
        upper_inc=True,
    )


def _parse_comparator(symbol: str, number_text: str) -> ParsedValueExpression:
    value = _parse_number(number_text)
    relation = _COMPARATOR_RELATION[symbol]
    if relation in {"gt", "gte"}:
        return ParsedValueExpression(
            relation,
            raw_lower=value,
            raw_upper=None,
            lower_inc=relation == "gte",
            upper_inc=False,
        )
    return ParsedValueExpression(
        relation,
        raw_lower=None,
        raw_upper=value,
        lower_inc=False,
        upper_inc=relation == "lte",
    )


def _split_range(raw: str) -> tuple[str, str] | None:
    word = _RANGE_WORD_RE.search(raw)
    if word is not None and word.start() > 0:
        left = raw[: word.start()].strip()
        right = raw[word.end() :].strip()
        if left and right:
            return left, right
    for index, char in enumerate(raw):
        if char not in "-–—−" or index == 0:
            continue
        previous = raw[index - 1]
        if previous in "eE^xX×*(/{":
            continue
        left = raw[:index]
        right = raw[index + 1 :]
        if left.strip() and right.strip():
            return left, right
    return None


def _normalize_endpoint_unit(unit: str) -> str:
    return (
        unit.strip()
        .replace("℃", "degc")
        .replace("°C", "degc")
        .replace("°c", "degc")
        .replace("℉", "degf")
        .replace("°F", "degf")
        .replace("°f", "degf")
        .replace("³", "3")
        .replace("²", "2")
        .replace("^", "")
        .replace("Ω", "ohm")
        .replace("□", "sq")
        .replace("·", "*")
        .lower()
    )


def _parse_range_endpoints(left_raw: str, right_raw: str) -> tuple[float, float]:
    try:
        return _parse_number(left_raw), _parse_number(right_raw)
    except InvalidIntervalError:
        left_match = _ENDPOINT_UNIT_RE.fullmatch(left_raw.strip())
        right_match = _ENDPOINT_UNIT_RE.fullmatch(right_raw.strip())
        left_num = left_match.group("num") if left_match else left_raw
        right_num = right_match.group("num") if right_match else right_raw
        left_unit = _normalize_endpoint_unit(left_match.group("unit")) if left_match else None
        right_unit = _normalize_endpoint_unit(right_match.group("unit")) if right_match else None
        if left_unit is not None and right_unit is not None and left_unit != right_unit:
            raise InvalidIntervalError(
                f"mismatched range units: {left_raw!r} vs {right_raw!r}"
            )
        if left_unit is None and right_unit is None:
            raise
        return _parse_number(left_num), _parse_number(right_num)


def _parse_number(raw: str) -> float:
    text = raw.strip()
    wrapped = _OUTER_MATH_RE.fullmatch(text)
    if wrapped is not None:
        text = wrapped.group(1).strip()
    text = (
        text.replace("\\times", "x")
        .replace("\\cdot", "x")
        .replace("\\,", "")
        .replace("\\ ", "")
    )
    text = text.replace(" ", "")
    text = text.replace("×", "x").replace("·", "x").replace("⋅", "x").replace("*", "x")
    text = text.replace("−", "-").replace("–", "-").replace("—", "-")
    text = re.sub(r"\^\{([+-]?\d+)\}", r"^\1", text)
    text = _apply_superscripts(text)
    eu_comma = _EU_DECIMAL_COMMA_RE.fullmatch(text)
    if eu_comma is not None:
        sign = eu_comma.group(1)
        if eu_comma.group(2) is not None:
            text = f"{sign}{eu_comma.group(2)}.{eu_comma.group(3)}{eu_comma.group(6)}"
        else:
            text = f"{sign}{eu_comma.group(4)}.{eu_comma.group(5)}{eu_comma.group(6)}"
    scientific = _SCI_MUL_RE.fullmatch(text)
    if scientific is not None:
        mantissa = float(scientific.group(1))
        exponent = int(scientific.group(2))
        try:
            value = mantissa * (10.0 ** exponent)
        except OverflowError as exc:
            raise NumericOverflowError(f"numeric overflow: {raw!r}") from exc
        if not math.isfinite(value):
            raise NumericOverflowError(f"numeric overflow: {raw!r}")
        return value
    pow10 = _SCI_POW10_RE.fullmatch(text)
    if pow10 is not None:
        sign = -1.0 if pow10.group(1) == "-" else 1.0
        try:
            value = sign * (10.0 ** int(pow10.group(2)))
        except OverflowError as exc:
            raise NumericOverflowError(f"numeric overflow: {raw!r}") from exc
        if not math.isfinite(value):
            raise NumericOverflowError(f"numeric overflow: {raw!r}")
        return value
    if _PLAIN_NUMBER_RE.fullmatch(text):
        value = float(text)
        if not math.isfinite(value):
            raise NumericOverflowError(f"numeric overflow: {raw!r}")
        return value
    raise InvalidIntervalError(f"not a number: {raw!r}")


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
