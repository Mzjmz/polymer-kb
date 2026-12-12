"""Structured property queries and the PostgreSQL hard gate."""

from polymer_kb.query.models import (
    CellCitation,
    ConditionBucketGroup,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.pg_gate import execute_pg_gate
from polymer_kb.query.sql_builder import BuiltQuery, build_multi_property_query

__all__ = [
    "BuiltQuery",
    "CellCitation",
    "ConditionBucketGroup",
    "ConditionEcho",
    "GatedPropertyFact",
    "GatedQueryResult",
    "MultiPropertyFilterQuery",
    "PropertyPredicate",
    "build_multi_property_query",
    "execute_pg_gate",
]
