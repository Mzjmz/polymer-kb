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

from polymer_kb.domain.identity import extract_exact_tokens

_MARKS = ("®", "™", "©")
_POLYMER_FAMILIES = frozenset({"PA66", "PC", "EPOXY", "MULTI"})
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
    """

    primary_grade_id: str | None = None
    primary_canonical_grade: str | None = None
    is_single_grade_table: bool = False
    polymer_family: str = "MULTI"
    manufacturer: str | None = None
    doc_id: str | None = None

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

    def to_row(self) -> dict[str, Any]:
        return {
            "grade_id": self.grade_id,
            "alias_text": self.alias_text,
            "alias_normalized": self.alias_normalized,
            "alias_type": self.alias_type,
            "approved": self.approved,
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
    ) -> AliasRecord:
        """Map a cleaned alias surface onto an existing ``grade_id``."""

        if grade_id not in self._grades:
            raise ValueError(f"unknown grade_id: {grade_id!r}")
        key = alias_key(alias_text)
        if not key:
            raise ValueError("alias_text is empty after cleaning")
        record = AliasRecord(
            alias_text=" ".join(str(alias_text).split()),
            alias_normalized=key,
            grade_id=grade_id,
            alias_type=alias_type,
            approved=approved,
        )
        self._aliases[key] = record
        return record

    def export_rows(self) -> dict[str, list[dict[str, Any]]]:
        """Rows shaped for ``material_grades`` and ``entity_aliases``."""

        grades = [
            self._grades[grade_id].to_row()
            for grade_id in sorted(self._grades)
        ]
        aliases = [
            self._aliases[key].to_row()
            for key in sorted(self._aliases)
        ]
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
    """

    cleaned = clean_grade_surface(raw_grade)
    if cleaned:
        aliased = store.find_approved_alias(cleaned)
        if aliased is not None:
            return _from_record(raw_grade, aliased, "approved_alias", created=False)

    if not cleaned or _is_generic_header(cleaned):
        return _bind_generic(raw_grade, doc_context, store)

    peeled, color = _peel_color(cleaned)
    models = _model_tokens(peeled)
    if not models:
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
    return [token for token in extract_exact_tokens(text) if not _is_color_code(token)]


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
        if existing is None:
            return _unresolved(raw_grade, "missing_primary_grade")
        return _from_record(raw_grade, existing, match_kind, created=False)

    existing = store.find_by_canonical(canonical)
    if existing is not None:
        return _from_record(raw_grade, existing, match_kind, created=False)
    if doc_context.primary_grade_id is not None:
        bound = store.get(doc_context.primary_grade_id)
        if bound is not None:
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
    base_code: str,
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
        base_grade_code=base_code,
        color_variant_code=color,
    )
    return record, True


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
