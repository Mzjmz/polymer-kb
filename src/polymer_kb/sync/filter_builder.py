"""Allowlisted Milvus filter expressions (PRD §3.4).

String values are escaped inside double quotes. A caller cannot pass a raw
expression string: unknown fields, operators, and value types raise
``ValueError`` before anything is concatenated.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

_STRING_FIELDS = frozenset(
    {
        "chunk_id",
        "chunk_kind",
        "block_type",
        "doc_id",
        "block_id",
        "doc_type",
        "polymer_family",
        "canonical_grade",
        "trust_level",
        "scope_tag",
    }
)
_INT_FIELDS = frozenset({"page_no"})
_BOOL_FIELDS = frozenset({"is_searchable", "is_noise"})
FILTER_FIELDS = _STRING_FIELDS | _INT_FIELDS | _BOOL_FIELDS
_OPS = frozenset({"eq", "neq", "in_list", "gte", "lte"})
_OP_SYMBOL = {
    "eq": "==",
    "neq": "!=",
    "gte": ">=",
    "lte": "<=",
}


def escape_milvus_string(value: str) -> str:
    """Escape one Milvus string literal. Null bytes are stripped."""

    pieces: list[str] = []
    for char in value:
        if char == "\\":
            pieces.append("\\\\")
        elif char == '"':
            pieces.append('\\"')
        elif char == "\r":
            pieces.append("\\r")
        elif char == "\n":
            pieces.append("\\n")
        elif char == "\x00":
            continue
        else:
            pieces.append(char)
    return "".join(pieces)


class MilvusFilterBuilder:
    """Fluent builder for a boolean ``and`` of allowlisted comparisons."""

    def __init__(self) -> None:
        self._clauses: list[tuple[str, str, Any]] = []

    def eq(self, field: str, value: Any) -> MilvusFilterBuilder:
        self._push("eq", field, value)
        return self

    def neq(self, field: str, value: Any) -> MilvusFilterBuilder:
        self._push("neq", field, value)
        return self

    def in_list(self, field: str, values: Sequence[Any]) -> MilvusFilterBuilder:
        self._check_field(field)
        if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
            raise ValueError("in_list values must be a sequence of scalars")  # noqa: TRY004
        items = tuple(values)
        if not items:
            raise ValueError("in_list requires at least one value")
        for item in items:
            self._check_value(field, item)
        self._clauses.append(("in_list", field, items))
        return self

    def gte(self, field: str, int_val: int) -> MilvusFilterBuilder:
        self._push_bound("gte", field, int_val)
        return self

    def lte(self, field: str, int_val: int) -> MilvusFilterBuilder:
        self._push_bound("lte", field, int_val)
        return self

    def raw_and(self, *parts: Any) -> MilvusFilterBuilder:
        """AND structured clauses. A raw expression string is rejected."""

        if not parts:
            raise ValueError("raw_and requires at least one structured clause")
        for part in parts:
            self._absorb(part)
        return self

    def build(self) -> str:
        if not self._clauses:
            raise ValueError("filter has no clauses")
        return " and ".join(_render_clause(op, field, value) for op, field, value in self._clauses)

    def _push(self, op: str, field: str, value: Any) -> None:
        self._check_field(field)
        self._check_value(field, value)
        self._clauses.append((op, field, value))

    def _push_bound(self, op: str, field: str, int_val: int) -> None:
        self._check_field(field)
        if field not in _INT_FIELDS:
            raise ValueError(f"{op} is only valid for integer fields, got {field!r}")
        if isinstance(int_val, bool) or not isinstance(int_val, int):
            raise ValueError(f"{op} requires an int")  # noqa: TRY004
        self._clauses.append((op, field, int_val))

    def _absorb(self, part: Any) -> None:
        if isinstance(part, (str, bytes)):
            raise ValueError("raw filter strings are not accepted")  # noqa: TRY004
        if isinstance(part, MilvusFilterBuilder):
            self._clauses.extend(part._clauses)
            return
        if isinstance(part, RetrievalFilter):
            part.apply(self)
            return
        if (
            isinstance(part, tuple)
            and len(part) == 3
            and isinstance(part[0], str)
            and part[0] in _OPS
            and isinstance(part[1], str)
        ):
            op, field, value = part
            if op == "eq":
                self.eq(field, value)
            elif op == "neq":
                self.neq(field, value)
            elif op == "in_list":
                self.in_list(field, value)
            elif op == "gte":
                self.gte(field, value)
            else:
                self.lte(field, value)
            return
        if isinstance(part, (list, tuple)) and part and _is_clause_group(part):
            for item in part:
                self._absorb(item)
            return
        raise ValueError("raw_and accepts only structured clauses")

    @staticmethod
    def _check_field(field: str) -> None:
        if not isinstance(field, str) or field not in FILTER_FIELDS:
            raise ValueError(f"field is not allowlisted: {field!r}")

    @staticmethod
    def _check_value(field: str, value: Any) -> None:
        if field in _BOOL_FIELDS:
            if type(value) is not bool:
                raise ValueError(f"{field} requires a bool")
            return
        if field in _INT_FIELDS:
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{field} requires an int")
            return
        if not isinstance(value, str):
            raise ValueError(f"{field} requires a string")  # noqa: TRY004


def _is_clause_group(part: tuple[Any, ...] | list[Any]) -> bool:
    return all(isinstance(item, tuple) for item in part)


def _render_clause(op: str, field: str, value: Any) -> str:
    if op == "in_list":
        rendered = ", ".join(_render_literal(field, item) for item in value)
        return f"{field} in [{rendered}]"
    symbol = _OP_SYMBOL[op]
    return f"{field} {symbol} {_render_literal(field, value)}"


def _render_literal(field: str, value: Any) -> str:
    if field in _BOOL_FIELDS:
        return "true" if value else "false"
    if field in _INT_FIELDS:
        return str(int(value))
    return f'"{escape_milvus_string(value)}"'


@dataclass(frozen=True, slots=True)
class RetrievalFilter:
    """Structured retrieval scope shared by Milvus and the PostgreSQL fallback.

    Defaults keep ``is_searchable == true`` and ``scope_tag == caller_scope_filter``.
    Both stores read these fields directly. ``to_milvus_expr`` is only the
    Milvus rendering of the same object.
    """

    is_searchable: bool = True
    caller_scope_filter: str = "public"
    chunk_kinds: tuple[str, ...] | None = None
    block_ids: tuple[str, ...] | None = None
    chunk_ids: tuple[str, ...] | None = None
    doc_id: str | None = None
    doc_type: str | None = None
    polymer_family: str | None = None
    canonical_grade: str | None = None
    trust_level: str | None = None
    exclude_noise: bool | None = None

    def __post_init__(self) -> None:
        if type(self.is_searchable) is not bool:
            raise ValueError("is_searchable must be a bool")
        if self.exclude_noise is not None and type(self.exclude_noise) is not bool:
            raise ValueError("exclude_noise must be a bool or None")
        if not isinstance(self.caller_scope_filter, str):
            raise ValueError("caller_scope_filter must be a string")  # noqa: TRY004
        for name in ("chunk_kinds", "block_ids", "chunk_ids"):
            object.__setattr__(self, name, _as_str_tuple(name, getattr(self, name)))
        for name in ("doc_id", "doc_type", "polymer_family", "canonical_grade", "trust_level"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{name} must be a string or None")

    def apply(self, builder: MilvusFilterBuilder) -> MilvusFilterBuilder:
        """Append this filter's comparisons to ``builder``."""

        builder.eq("is_searchable", self.is_searchable)
        builder.eq("scope_tag", self.caller_scope_filter)
        _apply_in(builder, "chunk_kind", self.chunk_kinds)
        _apply_in(builder, "block_id", self.block_ids)
        _apply_in(builder, "chunk_id", self.chunk_ids)
        _apply_eq(builder, "doc_id", self.doc_id)
        _apply_eq(builder, "doc_type", self.doc_type)
        _apply_eq(builder, "polymer_family", self.polymer_family)
        _apply_eq(builder, "canonical_grade", self.canonical_grade)
        _apply_eq(builder, "trust_level", self.trust_level)
        if self.exclude_noise is True:
            builder.eq("is_noise", False)
        return builder

    def to_milvus_expr(self) -> str:
        """Render this filter with ``MilvusFilterBuilder``."""

        return self.apply(MilvusFilterBuilder()).build()


def _as_str_tuple(name: str, value: Any) -> tuple[str, ...] | None:
    if value is None:
        return None
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError(f"{name} must be a sequence of strings or None")  # noqa: TRY004
    items = tuple(value)
    if any(not isinstance(item, str) for item in items):
        raise ValueError(f"{name} must contain only strings")
    if not items:
        raise ValueError(f"{name} must not be empty")
    return items


def _apply_in(builder: MilvusFilterBuilder, field: str, values: tuple[str, ...] | None) -> None:
    if values is not None:
        builder.in_list(field, values)


def _apply_eq(builder: MilvusFilterBuilder, field: str, value: str | None) -> None:
    if value is not None:
        builder.eq(field, value)
