"""Pre-insert grade identity boundaries (PRD §4.2).

``resolve_or_create_grade_id`` may add a missing trademark and normalize
spaces, hyphens, and ``®`` / ``™`` / ``©``. It must not fold a comparison
grade into the document primary, and it must not fold an unregistered color
or variant suffix into the base grade.

``GradeStore`` is an in-memory registry whose rows match ``material_grades``
and ``entity_aliases``. ``export_rows`` is the handoff for a later PostgreSQL
writer; this module does not open a database connection.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Literal

from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.domain.identity import (
    extract_exact_tokens,
    extract_grade_model_tokens,
)

_MARKS = ("®", "™", "©")
_POLYMER_FAMILIES = POLYMER_FAMILIES
_GENERIC_HEADERS = frozenset(
    {
        "value",
        "typical",
        "typ",
        "min",
        "max",
        "nominal",
        "nom",
        "dry",
        "dam",
        "cond",
        "conditioned",
        "典型值",
        "干态",
        "湿态",
    }
)
_LABEL_WORDS = _GENERIC_HEADERS | frozenset(
    {
        "minimum",
        "maximum",
        "最小值",
        "最大值",
        "标称值",
    }
)
_COLOR_PREFIXES = (
    "NC",
    "BK",
    "WT",
    "WH",
    "RD",
    "BL",
    "GY",
    "GN",
    "YE",
    "YL",
    "OR",
    "BN",
    "BG",
    "NA",
    "IV",
    "NT",
    "BR",
)
_COLOR_RE = re.compile(rf"(?i)^(?:{'|'.join(_COLOR_PREFIXES)})\d{{2,4}}$")
_TRAILING_COLOR_RE = re.compile(
    rf"(?i)^(?P<base>.+?)(?:\s+|-)+(?P<color>(?:{'|'.join(_COLOR_PREFIXES)})\d{{2,4}})$"
)
_HEADER_SPLIT_RE = re.compile(r"[\s/|+,，、]+")
_LABEL_UNIT_PAREN_RE = re.compile(
    r"^(?P<label>.+?)\s*[\(（]\s*(?P<unit>[^()（）]+)\s*[\)）]\s*$"
)
_STANDARD_LABEL_RE = re.compile(
    r"(?i)^\s*(?:ISO|ASTM|IEC|DIN|JIS|GB/T|GB|UL|EN)(?:\b|[\d./-])"
)
_SHORT_SAMPLE_RE = re.compile(
    r"^(?:(?i:neat|pure|blank|virgin|unfilled|control)\s+)?"
    r"[A-Z]{2,12}(?:[-.][A-Z]{2,12})*$"
)
# Paper-local labels. Commercial trademarks and unique formulations do not match.
_GENERIC_SERIES_RE = re.compile(r"^[A-Za-z]{1,2}-?\d{1,2}$")
_GENERIC_RESIN_RE = re.compile(
    r"(?i)^(?:(?:neat|pure|virgin|unfilled)\s+)?"
    r"(?:PA66|PEEK|PBAT|PVDF|PDMS|PLA|TPU|PSU|PET|ABS|PVC|PA6|"
    r"PC|PE|PP|PS|PU|PI|PA|EP|CA|GG)$"
)
_NON_GRADE_DIRECTION_OR_PLACEHOLDER = frozenset(
    {
        # Test directions
        "md",
        "td",
        "ld",
        "wd",
        "cd",
        "zd",
        "nd",
        "rd",
        "ed",
        "md/td",
        "md-td",
        "machine direction",
        "transverse direction",
        "longitudinal",
        "transverse",
        "parallel",
        "perpendicular",
        "flow",
        "cross-flow",
        "cross flow",
        "normal",
        "in-plane",
        "out-of-plane",
        "纵向",
        "横向",
        "平行",
        "垂直",
        "流动方向",
        "垂直流动方向",
        # Generic placeholders / statistical labels
        "control",
        "blank",
        "reference",
        "ref",
        "baseline",
        "average",
        "mean",
        "avg",
        "std",
        "sd",
        "cv",
        "rsd",
        "total",
        "overall",
        "n/a",
        "na",
        "n/d",
        "tbd",
        "nr",
        "nc",
        "nf",
        "ns",
        "none",
        "unknown",
        "unspecified",
        "对照",
        "对照组",
        "空白",
        "空白组",
        "参比",
        "平均值",
        "标准差",
        "未指定",
    }
)
_PURE_NUMBER_RE = re.compile(r"^\d+(?:[.,]\d+)?$")
_BARE_ANGLE_RE = re.compile(r"^[±+\-]?\d+(?:\.\d+)?\s*°$")
_ONE_LETTER_RE = re.compile(r"^[A-Za-z]$")
_NON_GRADE_LEADING_CHARS = frozenset(
    {
        ")",
        "(",
        ".",
        ",",
        "/",
        "$",
        "*",
        "=",
        "+",
        "-",
        "–",
        "—",
        ">",
        "<",
        "≥",
        "≤",
        "~",
        ":",
        ";",
        "#",
        "%",
    }
)
_NON_GRADE_VALUES_TOKEN_RE = re.compile(r"(?i)(?<![A-Za-z])values\d*(?![A-Za-z])")
_SPACED_SCI_NOTATION_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+$")
_PURE_RATIO_PCT_RE = re.compile(
    r"(?i)^\d+(?:\.\d+)?(?:\s*/\s*\d+(?:\.\d+)?)*\s*(?:wt\.?\s*%|vol\.?\s*%|mol\.?\s*%|%|phr)$"
)
_NON_GRADE_SUBSTRINGS: tuple[str, ...] = (
    "hdt/af",
    "hdt/bf",
    "hdt/cf",
    "hdt/a",
    "hdt/b",
    "hdt-a",
    "hdt-b",
    "hdt a",
    "hdt b",
    "hdt ",
    "hdt,",
    "heat deflection",
    "charpy",
    "izod",
    "vicat",
    "shrinkage",
    "relative permittivity",
    "dielectric constant",
    "dissipation factor",
    "water absorption",
    "moisture absorption",
    "volume resistivity",
    "surface resistivity",
    "thermal conductivity",
    "tensile modulus",
    "tensile strength",
    "flexural modulus",
    "flexural strength",
    "melt flow",
    "melt volume",
    "sim. to iso",
    "similar to iso",
    "unnotch",
    "v-notch",
    "edgew",
    "flatw",
    "unannealed",
    "sp=",
)
_FREQ_UNIT_START_RE = re.compile(r"(?i)^(?:hz|khz|mhz|ghz)(?:\b|[\s(\d])")
_FREQ_OR_TIME_SUFFIX_RE = re.compile(
    r"(?:"
    r"(?i:(?:^|\s|\d)(?:hz|khz|mhz|ghz)\s*$)"
    r"|(?i:^\d+(?:\.\d+)?(?:\s+(?:h|hrs?|hours?)|hours?|h)\s*$)"
    r"|(?i:(?:/\s*\d+(?:\.\d+)?\s*(?:hrs?|hours?|h)|\b(?:after|for|soaked|immersed|water|conditioned|at)\s+\d+(?:\.\d+)?\s*(?:hrs?|hours?|h))\s*$)"
    r"|(?i:(?:^|[\s/\-])\d+(?:\.\d+)?\s*hours?\s*$)"
    r"|(?i:(?:^|[\s/\-])\d+(?:\.\d+)?\s+hrs\s*$)"
    r"|(?:^|[\s/\-])\d+(?:\.\d+)?(?:\s+(?:hr|h)|h)\s*$"
    r"|(?i:(?:^|[\s/\-])(?:24|48|72|96|120|168|240|336|500|1000|2000|5000)\s*(?:hrs?|h)\s*$)"
    r"|(?i:(?:%\s*rh\b|\d+\s+rh\s*$))"
    r")"
)
_TRAILING_FR_RATING_RE = re.compile(
    r"(?i)^(?P<prefix>.+?)\s+(?:HB|V-?[012]|5VA|5VB)$"
)
_BARE_FR_RATING_RE = re.compile(r"(?i)^(?:HB|V-?[012]|5VA|5VB)$")
_EMPTY_PARENS_RE = re.compile(r"\(\s*\)|（\s*）")
_STANDARD_BODIES = frozenset({"iso", "astm", "iec", "ul", "din", "en", "jis", "gb"})
_ACADEMIC_HEADER_KEYS = frozenset(
    {
        "material",
        "materials",
        "sample",
        "samples",
        "specimen",
        "specimens",
        "formulation",
        "formulations",
        "grade",
        "grades",
        "composition",
        "rating",
        "ul-94",
        "ul94",
        "ul.94",
        "ul-94 rating",
        "ul94 rating",
        "loi",
        "layer/component",
        "fragment type",
        "material composition",
        "property",
        "properties",
        "unit",
        "units",
        "standard",
        "standards",
        "method",
        "methods",
        "test",
        "test method",
        "item",
        "name",
        "parameter",
        "样品",
        "试样",
        "配方",
        "牌号",
        "材料",
        "等级",
        "阻燃等级",
        "测试项目",
        "指标",
        "体系",
        "属性",
        "性能",
        "项目",
        "单位",
        "标准",
        "名称",
        "experimental",
        "numerical",
        "theoretical",
        "calculated",
        "measured",
        "predicted",
        "simulated",
        "literature",
        "reference",
        "ref",
        "reported",
        "average",
        "mean",
        "median",
        "range",
        "result",
        "results",
        "data",
        "condition",
        "conditions",
        "temperature",
        "humidity",
        "frequency",
        "thickness",
        "load",
        "time",
        "speed",
        "rate",
        "note",
        "notes",
        "remark",
        "remarks",
        "source",
        "control",
        "blank",
        "unmodified",
        "values",
        "numerical value",
        "experimental value",
        "experimental/numerical value",
        "数值",
        "测试值",
        "实验值",
        "计算值",
        "平均值",
        "对照组",
        "空白",
    }
)
_UNIT_BODIES = frozenset(
    {
        "%",
        "％",
        "s",
        "sec",
        "mpa",
        "gpa",
        "kpa",
        "psi",
        "mm",
        "cm",
        "nm",
        "m",
        "hz",
        "n",
        "j",
        "kj",
        "g",
        "degc",
        "c",
        "phr",
        "wt%",
        "wt.%",
        "ohm",
        "kg/m3",
        "kg/m³",
        "g/cm3",
        "g/cm³",
        "kj/m2",
        "kj/m²",
        "j/m",
        "j/m2",
        "j/m²",
        "ppm/k",
        "ppm/°c",
        "ppm/degc",
        "ppm/c",
        "w/mk",
        "w/m·k",
        "w/(m·k)",
        "kn/m",
        "n/mm",
        "n/mm2",
        "g/10min",
        "g/mol",
        "kg/mol",
        "k/min",
        "°c/min",
        "degc/min",
        "c/min",
        "mm/min",
        "m/s",
        "pa·s",
        "mpa·s",
        "kv/mm",
        "ohm·cm",
        "ohm*cm",
        "ω·cm",
        "s/cm",
        "s/m",
        "%rh",
        "vol.%",
        "vol%",
        "mol%",
        "mg/g",
        "ml/g",
        "mv",
        "mah/g",
    }
)
_UNIT_STEMS = frozenset(
    {
        "kg",
        "g",
        "mg",
        "ml",
        "kj",
        "j",
        "n",
        "kn",
        "pa",
        "mpa",
        "w",
        "m",
        "mm",
        "cm",
        "s",
        "min",
        "k",
        "mol",
        "ohm",
        "kv",
        "mv",
        "mah",
        "ppm",
        "c",
        "degc",
    }
)

MatchKind = Literal[
    "approved_alias",
    "trademark_completion",
    "independent_grade",
    "generic_column",
    "unresolved",
]


@dataclass(frozen=True, slots=True)
class DocumentGradeContext:
    """Primary grade of the document being ingested, plus the current table mode.

    ``is_single_grade_table`` is per table. A multi-grade table must not inherit
    ``primary_grade_id`` for a column that has no grade token of its own.
    ``allow_sample_codes`` is for academic papers. Commercial TDS leaves it
    false so a short label such as ``EP`` stays unresolved.
    ``scope_generic_samples_by_doc`` prefixes ambiguous paper labels with
    ``doc_id`` so ``S1`` or ``PEEK`` from two papers do not share a grade.
    It defaults to false, which keeps direct unit tests on the unscoped name.
    """

    primary_grade_id: str | None = None
    primary_canonical_grade: str | None = None
    is_single_grade_table: bool = False
    polymer_family: str = "MULTI"
    manufacturer: str | None = None
    doc_id: str | None = None
    allow_sample_codes: bool = False
    scope_generic_samples_by_doc: bool = False

    def __post_init__(self) -> None:
        if self.polymer_family not in _POLYMER_FAMILIES:
            raise ValueError(f"unsupported polymer_family: {self.polymer_family!r}")


@dataclass(frozen=True, slots=True)
class GradeRecord:
    """One ``material_grades`` row."""

    grade_id: str
    canonical_grade: str
    polymer_family: str
    manufacturer: str | None
    base_grade_code: str | None
    color_variant_code: str | None
    exact_tokens: str

    def to_row(self) -> dict[str, Any]:
        return {
            "grade_id": self.grade_id,
            "canonical_grade": self.canonical_grade,
            "polymer_family": self.polymer_family,
            "manufacturer": self.manufacturer,
            "base_grade_code": self.base_grade_code,
            "color_variant_code": self.color_variant_code,
            "exact_tokens": self.exact_tokens,
        }


@dataclass(frozen=True, slots=True)
class AliasRecord:
    """One ``entity_aliases`` row. Only ``approved`` rows are eligible."""

    alias_text: str
    alias_normalized: str
    grade_id: str
    alias_type: str = "grade_alias"
    approved: bool = True
    scope_tag: str | None = None

    def to_row(self) -> dict[str, Any]:
        return {
            "grade_id": self.grade_id,
            "alias_text": self.alias_text,
            "alias_normalized": self.alias_normalized,
            "alias_type": self.alias_type,
            "approved": self.approved,
            "scope_tag": self.scope_tag,
        }


@dataclass(frozen=True, slots=True)
class GradeResolution:
    """Outcome of one column-header or raw-grade resolution."""

    raw_grade: str | None
    resolved: bool
    grade_id: str | None
    canonical_grade: str | None
    base_grade_code: str | None
    color_variant_code: str | None
    exact_tokens: str | None
    polymer_family: str | None
    manufacturer: str | None
    match_kind: MatchKind
    created: bool
    failure_reason: str | None = None


class GradeStore:
    """In-memory grade and approved-alias registry.

    Lookup and insert use the same columns a PostgreSQL adapter will persist.
    Call :meth:`export_rows` to copy the registry into ``material_grades`` and
    ``entity_aliases`` later. No connection is opened here.
    """

    def __init__(self) -> None:
        self._grades: dict[str, GradeRecord] = {}
        self._by_canonical: dict[str, str] = {}
        self._aliases: dict[str, AliasRecord] = {}

    def get(self, grade_id: str) -> GradeRecord | None:
        return self._grades.get(grade_id)

    def find_by_canonical(self, canonical_grade: str) -> GradeRecord | None:
        grade_id = self._by_canonical.get(_canonical_key(canonical_grade))
        if grade_id is None:
            return None
        return self._grades.get(grade_id)

    def find_approved_alias(self, raw_grade: str) -> GradeRecord | None:
        record = self._aliases.get(alias_key(raw_grade))
        if record is None or not record.approved:
            return None
        return self._grades.get(record.grade_id)

    def register_grade(
        self,
        *,
        canonical_grade: str,
        grade_id: str | None = None,
        polymer_family: str = "MULTI",
        manufacturer: str | None = None,
        base_grade_code: str | None = None,
        color_variant_code: str | None = None,
        exact_tokens: str | None = None,
    ) -> GradeRecord:
        """Insert a grade, or return the row that already owns this canonical name."""

        if polymer_family not in _POLYMER_FAMILIES:
            raise ValueError(f"unsupported polymer_family: {polymer_family!r}")
        canonical = " ".join(canonical_grade.split())
        if not canonical:
            raise ValueError("canonical_grade is required")
        existing = self.find_by_canonical(canonical)
        if existing is not None:
            return existing
        resolved_id = grade_id or make_grade_id(canonical)
        if resolved_id in self._grades:
            current = self._grades[resolved_id]
            if _canonical_key(current.canonical_grade) != _canonical_key(canonical):
                raise ValueError(
                    f"grade_id {resolved_id!r} is already bound to "
                    f"{current.canonical_grade!r}"
                )
            return current
        tokens = (
            exact_tokens
            if exact_tokens is not None
            else " ".join(extract_exact_tokens(canonical))
        )
        record = GradeRecord(
            grade_id=resolved_id,
            canonical_grade=canonical,
            polymer_family=polymer_family,
            manufacturer=manufacturer,
            base_grade_code=base_grade_code,
            color_variant_code=color_variant_code,
            exact_tokens=tokens,
        )
        self._grades[resolved_id] = record
        self._by_canonical[_canonical_key(canonical)] = resolved_id
        return record

    def register_alias(
        self,
        alias_text: str,
        grade_id: str,
        *,
        approved: bool = True,
        alias_type: str = "grade_alias",
        scope_tag: str | None = None,
    ) -> AliasRecord:
        """Map a cleaned alias surface onto an existing ``grade_id``."""

        if grade_id not in self._grades:
            raise ValueError(f"unknown grade_id: {grade_id!r}")
        key = alias_key(alias_text)
        if not key:
            raise ValueError("alias_text is empty after cleaning")
        clean_scope = (
            scope_tag.strip() or None
            if isinstance(scope_tag, str)
            else None
        )
        record = AliasRecord(
            alias_text=" ".join(str(alias_text).split()),
            alias_normalized=key,
            grade_id=grade_id,
            alias_type=alias_type,
            approved=approved,
            scope_tag=clean_scope,
        )
        self._aliases[key] = record
        return record

    def export_rows(self, *, scope_tag: str | None = None) -> dict[str, list[dict[str, Any]]]:
        """Rows shaped for ``material_grades`` and ``entity_aliases``."""

        grades = [
            self._grades[grade_id].to_row()
            for grade_id in sorted(self._grades)
        ]
        aliases: list[dict[str, Any]] = []
        default_scope = (
            scope_tag.strip() or None
            if isinstance(scope_tag, str)
            else None
        )
        for key in sorted(self._aliases):
            row = self._aliases[key].to_row()
            if not (isinstance(row.get("scope_tag"), str) and row["scope_tag"].strip()):
                row["scope_tag"] = default_scope
            aliases.append(row)
        return {"material_grades": grades, "entity_aliases": aliases}


def make_grade_id(canonical_grade: str) -> str:
    """``grade_`` plus the first 12 hex chars of ``sha256(canonical.lower())``."""

    digest = hashlib.sha256(canonical_grade.lower().encode("utf-8")).hexdigest()
    return f"grade_{digest[:12]}"


def clean_grade_surface(raw: str | None) -> str:
    """Drop trademark marks and collapse whitespace. Case is preserved."""

    if raw is None:
        return ""
    text = str(raw)
    for mark in _MARKS:
        text = text.replace(mark, " ")
    text = text.replace("–", "-").replace("—", "-").replace("−", "-")
    return " ".join(text.split())


def alias_key(raw: str | None) -> str:
    """Exact alias key: cleaned surface, casefolded."""

    return clean_grade_surface(raw).casefold()


def resolve_or_create_grade_id(
    raw_grade: str | None,
    doc_context: DocumentGradeContext,
    store: GradeStore,
) -> GradeResolution:
    """Resolve one raw grade or column header to a ``grade_id``.

    Order is fixed by PRD §4.2:

    1. An approved ``entity_aliases`` hit on the cleaned surface wins.
    2. Same core model token and no extra color suffix completes the document
       trademark (``70G33L`` → ``Zytel 70G33L``) and reuses ``primary_grade_id``.
    3. A different core token (``70G30HSL``) or an unregistered color suffix
       (``NC010``, ``BK031``) gets its own ``grade_id``.
    4. An empty or generic value/state header binds ``primary_grade_id`` only
       when ``is_single_grade_table`` is true. Otherwise the result is unresolved.

    With ``allow_sample_codes``, a formulation that contains ``+``, ``/``,
    ``wt.%``, ``wt%``, or ``phr`` keeps that cleaned surface as its own grade.
    A short letter code such as ``EP`` or ``Neat EP`` does too. Property
    headers, units, and standards stay unresolved. The flag defaults to false,
    so commercial TDS behavior is unchanged.

    When ``scope_generic_samples_by_doc`` is also set, a generic specimen
    (``S1``, ``EP``, ``PEEK``, ``Neat EP``) is stored as ``"{label} [{doc_id}]"``.
    Unique formulations and trademarked grades stay unscoped.
    """

    cleaned = clean_grade_surface(raw_grade)
    if cleaned:
        aliased = store.find_approved_alias(cleaned)
        if aliased is not None:
            return _from_record(raw_grade, aliased, "approved_alias", created=False)

    if not cleaned or _is_generic_header(cleaned):
        return _bind_generic(raw_grade, doc_context, store)

    if _is_non_grade_header(cleaned):
        return _unresolved(raw_grade, "missing_grade_identifier")
    if doc_context.allow_sample_codes and _is_composite_formulation(cleaned):
        return _register_academic_sample(raw_grade, cleaned, doc_context, store)
    if _should_scope_generic_sample(cleaned, doc_context):
        return _register_scoped_paper_sample(raw_grade, cleaned, doc_context, store)

    peeled, color = _peel_color(cleaned)
    models = _model_tokens(peeled)
    if not models:
        if doc_context.allow_sample_codes and _is_short_sample_code(cleaned):
            return _register_academic_sample(raw_grade, cleaned, doc_context, store)
        return _unresolved(raw_grade, "missing_grade_identifier")

    primary_models = _model_tokens(doc_context.primary_canonical_grade or "")
    brand = _brand_for_canonical(peeled, doc_context.primary_canonical_grade)
    same_model = bool(primary_models) and sorted(models) == sorted(primary_models)
    if same_model and color is None and brand.compatible:
        return _complete_primary(raw_grade, doc_context, store)

    canonical = _build_canonical(brand.text, models, color)
    base_code = " ".join(models)
    record, created = _register_independent(
        store,
        doc_context,
        canonical,
        base_code,
        color,
    )
    return _from_record(raw_grade, record, "independent_grade", created=created)


def _canonical_key(canonical_grade: str) -> str:
    return " ".join(canonical_grade.split()).casefold()


def _is_color_code(token: str) -> bool:
    return _COLOR_RE.fullmatch(token) is not None


def _is_label_word(word: str) -> bool:
    key = word.casefold().strip().strip(".")
    return key in _LABEL_WORDS or key in _GENERIC_HEADERS


def _is_generic_header(cleaned: str) -> bool:
    key = cleaned.casefold().rstrip(".")
    if key in _GENERIC_HEADERS:
        return True
    parts = [part.strip(".") for part in _HEADER_SPLIT_RE.split(key) if part.strip(".")]
    return bool(parts) and all(part in _LABEL_WORDS or part in _GENERIC_HEADERS for part in parts)


def _peel_color(cleaned: str) -> tuple[str, str | None]:
    match = _TRAILING_COLOR_RE.fullmatch(cleaned.strip())
    if match is None:
        return cleaned, None
    base = match.group("base").strip()
    color = match.group("color").upper()
    if not base or not _model_tokens(base):
        return cleaned, None
    return base, color


def _model_tokens(text: str) -> list[str]:
    if not text:
        return []
    return [
        token
        for token in extract_grade_model_tokens(text)
        if not _is_color_code(token)
    ]


def _significant_brand(text: str) -> str:
    cleaned = clean_grade_surface(text)
    if not cleaned:
        return ""
    peeled, _color = _peel_color(cleaned)
    remainder = peeled
    for token in sorted(_model_tokens(peeled), key=len, reverse=True):
        remainder = re.sub(
            rf"(?i)(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])",
            " ",
            remainder,
        )
    words = [word for word in remainder.split() if not _is_label_word(word)]
    return " ".join(words)


@dataclass(frozen=True, slots=True)
class _BrandChoice:
    text: str
    compatible: bool


def _brand_for_canonical(peeled: str, primary_canonical: str | None) -> _BrandChoice:
    candidate_brand = _significant_brand(peeled)
    primary_brand = _significant_brand(primary_canonical or "")
    if not candidate_brand:
        return _BrandChoice(primary_brand, True)
    if primary_brand and candidate_brand.casefold() == primary_brand.casefold():
        return _BrandChoice(primary_brand, True)
    return _BrandChoice(candidate_brand, False)


def _build_canonical(brand: str, models: list[str], color: str | None) -> str:
    parts = [part for part in [brand, *models, color] if part]
    return " ".join(parts)


def _identity_codes(canonical: str) -> tuple[str | None, str | None]:
    peeled, color = _peel_color(clean_grade_surface(canonical))
    models = _model_tokens(peeled)
    base = " ".join(models) if models else None
    return base, color


def _bind_generic(
    raw_grade: str | None,
    doc_context: DocumentGradeContext,
    store: GradeStore,
) -> GradeResolution:
    if not doc_context.is_single_grade_table:
        return _unresolved(raw_grade, "missing_grade_identifier")
    if not doc_context.primary_grade_id and not doc_context.primary_canonical_grade:
        return _unresolved(raw_grade, "missing_primary_grade")
    return _complete_primary(raw_grade, doc_context, store, match_kind="generic_column")


def _complete_primary(
    raw_grade: str | None,
    doc_context: DocumentGradeContext,
    store: GradeStore,
    *,
    match_kind: MatchKind = "trademark_completion",
) -> GradeResolution:
    canonical = doc_context.primary_canonical_grade
    if not canonical:
        if doc_context.primary_grade_id is None:
            return _unresolved(raw_grade, "missing_primary_grade")
        existing = store.get(doc_context.primary_grade_id)
        if existing is None or _is_non_grade_header(
            clean_grade_surface(existing.canonical_grade)
        ):
            return _unresolved(raw_grade, "missing_primary_grade")
        return _from_record(raw_grade, existing, match_kind, created=False)
    if _is_non_grade_header(clean_grade_surface(canonical)):
        return _unresolved(raw_grade, "missing_primary_grade")

    existing = store.find_by_canonical(canonical)
    if existing is not None:
        return _from_record(raw_grade, existing, match_kind, created=False)
    if doc_context.primary_grade_id is not None:
        bound = store.get(doc_context.primary_grade_id)
        if bound is not None:
            if _is_non_grade_header(clean_grade_surface(bound.canonical_grade)):
                return _unresolved(raw_grade, "missing_primary_grade")
            return _from_record(raw_grade, bound, match_kind, created=False)
    base_code, color = _identity_codes(canonical)
    record = store.register_grade(
        grade_id=doc_context.primary_grade_id or make_grade_id(canonical),
        canonical_grade=canonical,
        polymer_family=doc_context.polymer_family,
        manufacturer=doc_context.manufacturer,
        base_grade_code=base_code,
        color_variant_code=color,
    )
    return _from_record(raw_grade, record, match_kind, created=True)


def _register_independent(
    store: GradeStore,
    doc_context: DocumentGradeContext,
    canonical: str,
    base_code: str | None,
    color: str | None,
) -> tuple[GradeRecord, bool]:
    existing = store.find_by_canonical(canonical)
    if existing is not None:
        return existing, False
    record = store.register_grade(
        grade_id=make_grade_id(canonical),
        canonical_grade=canonical,
        polymer_family=doc_context.polymer_family,
        manufacturer=doc_context.manufacturer,
        base_grade_code=base_code or None,
        color_variant_code=color,
    )
    return record, True


def _register_academic_sample(
    raw_grade: str | None,
    cleaned: str,
    doc_context: DocumentGradeContext,
    store: GradeStore,
) -> GradeResolution:
    base = cleaned if len(cleaned) <= 64 else None
    record, created = _register_independent(store, doc_context, cleaned, base, None)
    return _from_record(raw_grade, record, "independent_grade", created=created)


def _is_non_grade_header(cleaned: str) -> bool:
    compact = cleaned.strip()
    if not compact:
        return True
    if compact[0] in _NON_GRADE_LEADING_CHARS:
        return True
    if "$" in compact or "\\circ" in compact or "^{-" in compact:
        return True
    if (
        compact.count("(") != compact.count(")")
        or compact.count("（") != compact.count("）")
        or _EMPTY_PARENS_RE.search(compact) is not None
    ):
        return True
    if _NON_GRADE_VALUES_TOKEN_RE.search(compact) is not None:
        return True
    squashed = re.sub(r"\s+", "", compact)
    if _SPACED_SCI_NOTATION_RE.fullmatch(squashed) is not None:
        return True
    if _PURE_RATIO_PCT_RE.fullmatch(compact) is not None:
        return True
    folded = compact.casefold()
    if any(needle in folded for needle in _NON_GRADE_SUBSTRINGS):
        return True
    if (
        _FREQ_UNIT_START_RE.match(compact) is not None
        or _FREQ_OR_TIME_SUFFIX_RE.search(compact) is not None
    ):
        return True
    if _BARE_FR_RATING_RE.fullmatch(compact) is not None:
        return True
    fr_match = _TRAILING_FR_RATING_RE.fullmatch(compact)
    if fr_match is not None and not any(ch.isdigit() for ch in fr_match.group("prefix")):
        return True
    if (
        _PURE_NUMBER_RE.fullmatch(compact)
        or _BARE_ANGLE_RE.fullmatch(compact)
        or _ONE_LETTER_RE.fullmatch(compact)
    ):
        return True
    if _is_direction_or_placeholder(compact):
        return True
    if _is_academic_header(cleaned) or _is_label_only_phrase(cleaned):
        return True
    if _is_standard_label(cleaned) or _is_label_unit_text(cleaned):
        return True
    return _looks_like_unit_segment(cleaned)


_MD_DIRECTION_RE = re.compile(
    r"(?<![A-Za-z0-9])MD(?![A-Za-z0-9])|"
    r"\bmachine\s+direction\b|"
    r"纵向|流动方向",
    re.IGNORECASE,
)
_TD_DIRECTION_RE = re.compile(
    r"(?<![A-Za-z0-9])TD(?![A-Za-z0-9])|"
    r"\btransverse\s+direction\b|"
    r"横向|垂直方向",
    re.IGNORECASE,
)


def extract_anisotropy_direction(text: str | None) -> Literal["MD", "TD"] | None:
    """Extract unambiguous molding/film anisotropy direction (``MD`` or ``TD``).

    Returns ``None`` when neither direction is mentioned or when both ``MD``
    and ``TD`` appear together (e.g., ``"MD/TD"``).
    """

    if not text:
        return None
    has_md = _MD_DIRECTION_RE.search(text) is not None
    has_td = _TD_DIRECTION_RE.search(text) is not None
    if has_md == has_td:
        return None
    return "MD" if has_md else "TD"


def _is_direction_or_placeholder(cleaned: str) -> bool:
    key = cleaned.casefold().rstrip(".")
    return key in _NON_GRADE_DIRECTION_OR_PLACEHOLDER or cleaned in _NON_GRADE_DIRECTION_OR_PLACEHOLDER


def _is_academic_header(cleaned: str) -> bool:
    key = cleaned.casefold().rstrip(".")
    return key in _ACADEMIC_HEADER_KEYS or cleaned in _ACADEMIC_HEADER_KEYS


def _is_label_only_phrase(cleaned: str) -> bool:
    parts = [
        part.strip(".")
        for part in _HEADER_SPLIT_RE.split(cleaned.casefold())
        if part.strip(".")
    ]
    if not parts:
        return False
    return all(
        part in _ACADEMIC_HEADER_KEYS or part in _GENERIC_HEADERS or part in _LABEL_WORDS
        for part in parts
    )


def _is_standard_label(cleaned: str) -> bool:
    return _STANDARD_LABEL_RE.match(cleaned) is not None


def _is_composite_formulation(cleaned: str) -> bool:
    if len(cleaned) > 128 or not any(char.isalpha() for char in cleaned):
        return False
    if _is_non_grade_header(cleaned):
        return False
    folded = cleaned.casefold()
    return any(marker in folded for marker in ("+", "/", "wt.%", "wt%", "phr"))


def _is_generic_paper_sample(cleaned: str) -> bool:
    """True for lab series codes and bare resin abbreviations.

    ``S1``, ``E2``, ``K-1``, ``EP``, and ``Neat PEEK`` match. ``EP/10TEOPP``,
    ``PPTA-40``, ``Zytel 70G33L``, and ``HDPE 52518`` do not.
    """

    if _GENERIC_SERIES_RE.fullmatch(cleaned):
        return True
    return _GENERIC_RESIN_RE.fullmatch(cleaned) is not None


def _should_scope_generic_sample(cleaned: str, doc_context: DocumentGradeContext) -> bool:
    return bool(
        doc_context.allow_sample_codes
        and doc_context.scope_generic_samples_by_doc
        and doc_context.doc_id
        and _is_generic_paper_sample(cleaned)
    )


def _scoped_exact_tokens(scoped: str, cleaned: str, doc_id: str) -> str:
    tokens = extract_exact_tokens(scoped)
    folded = {token.casefold() for token in tokens}
    for extra in (cleaned, doc_id):
        if extra.casefold() not in folded:
            tokens.append(extra)
            folded.add(extra.casefold())
    return " ".join(tokens)


def _register_scoped_paper_sample(
    raw_grade: str | None,
    cleaned: str,
    doc_context: DocumentGradeContext,
    store: GradeStore,
) -> GradeResolution:
    doc_id = doc_context.doc_id or ""
    scoped = " ".join(f"{cleaned} [{doc_id}]".split())
    existing = store.find_by_canonical(scoped)
    if existing is not None:
        return _from_record(raw_grade, existing, "independent_grade", created=False)
    record = store.register_grade(
        grade_id=make_grade_id(scoped),
        canonical_grade=scoped,
        polymer_family=doc_context.polymer_family,
        manufacturer=doc_context.manufacturer,
        base_grade_code=cleaned,
        exact_tokens=_scoped_exact_tokens(scoped, cleaned, doc_id),
    )
    return _from_record(raw_grade, record, "independent_grade", created=True)


def _is_short_sample_code(cleaned: str) -> bool:
    if len(cleaned) > 48 or any(char.isdigit() for char in cleaned):
        return False
    if _SHORT_SAMPLE_RE.fullmatch(cleaned) is None:
        return False
    if _is_non_grade_header(cleaned):
        return False
    code = cleaned.split()[-1].casefold()
    return code not in _STANDARD_BODIES


def _is_label_unit_text(text: str) -> bool:
    collapsed = " ".join(text.split())
    paren = _LABEL_UNIT_PAREN_RE.fullmatch(collapsed)
    if (
        paren is not None
        and any(char.isalpha() for char in paren.group("label"))
        and _looks_like_unit_segment(paren.group("unit"))
    ):
        return True
    if "/" not in collapsed:
        return False
    left, right = collapsed.rsplit("/", 1)
    return any(char.isalpha() for char in left) and _looks_like_unit_segment(right)


def _unit_body(segment: str) -> str:
    folded = segment.casefold()
    return (
        folded.replace(" ", "")
        .replace("℃", "degc")
        .replace("°c", "degc")
        .replace("³", "3")
        .replace("²", "2")
        .replace("⋅", "·")
    )


def _slash_unit_stems(body: str) -> bool:
    normalized = body.replace("·", "").replace("(", "").replace(")", "").replace("*", "")
    if "/" not in normalized:
        return False
    numerator, denominator = normalized.split("/", 1)
    numerator = re.sub(r"\d+$", "", numerator)
    denominator = re.sub(r"\d+$", "", denominator)
    if not numerator or not denominator:
        return False
    return numerator in _UNIT_STEMS and denominator in _UNIT_STEMS


def _looks_like_unit_segment(segment: str) -> bool:
    raw = " ".join(segment.split()).strip().strip("$").strip()
    if not raw:
        return False
    folded = raw.casefold()
    body = _unit_body(raw)
    if body in _UNIT_BODIES or body.replace("wt.%", "wt%") in _UNIT_BODIES:
        return True
    if _slash_unit_stems(body):
        return True
    if "\\" in raw or "·" in raw or "⋅" in raw or "⁻" in raw or "²" in raw or "³" in raw:
        if any(token in folded for token in ("kj", "mpa", "gpa", "ohm", "deg", "°", "%")):
            return True
        if "\\cdot" in folded or "·" in raw or "⋅" in raw:
            return any(token in folded for token in ("kj", "j", "m", "g", "pa", "w"))
        return False
    return False


def _from_record(
    raw_grade: str | None,
    record: GradeRecord,
    match_kind: MatchKind,
    *,
    created: bool,
) -> GradeResolution:
    base = record.base_grade_code
    color = record.color_variant_code
    if base is None:
        base, inferred_color = _identity_codes(record.canonical_grade)
        color = color if color is not None else inferred_color
    return GradeResolution(
        raw_grade=raw_grade,
        resolved=True,
        grade_id=record.grade_id,
        canonical_grade=record.canonical_grade,
        base_grade_code=base,
        color_variant_code=color,
        exact_tokens=record.exact_tokens,
        polymer_family=record.polymer_family,
        manufacturer=record.manufacturer,
        match_kind=match_kind,
        created=created,
        failure_reason=None,
    )


def _unresolved(raw_grade: str | None, failure_reason: str) -> GradeResolution:
    return GradeResolution(
        raw_grade=raw_grade,
        resolved=False,
        grade_id=None,
        canonical_grade=None,
        base_grade_code=None,
        color_variant_code=None,
        exact_tokens=None,
        polymer_family=None,
        manufacturer=None,
        match_kind="unresolved",
        created=False,
        failure_reason=failure_reason,
    )
