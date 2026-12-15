"""Structured property queries, routing, and hybrid retrieval."""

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
from polymer_kb.query.reranker import (
    MAX_BODY_CHARS,
    MAX_FOOTNOTE_CHARS,
    MAX_HEADER_CHARS,
    RerankFn,
    dashscope_reranker,
    format_rerank_document,
    rerank_hits,
)
from polymer_kb.query.retriever import (
    EvidenceItem,
    EvidenceRole,
    HybridRetriever,
    LiteratureSearchResult,
    QueryResponse,
    RetrievalConfig,
    classify_evidence_role,
)
from polymer_kb.query.router import (
    RouteDecision,
    RouteMode,
    StructuredParseError,
    parse_structured_query,
    route_query,
)
from polymer_kb.query.sql_builder import BuiltQuery, build_multi_property_query

__all__ = [
    "MAX_BODY_CHARS",
    "MAX_FOOTNOTE_CHARS",
    "MAX_HEADER_CHARS",
    "BuiltQuery",
    "CellCitation",
    "ConditionBucketGroup",
    "ConditionEcho",
    "EvidenceItem",
    "EvidenceRole",
    "GatedPropertyFact",
    "GatedQueryResult",
    "HybridRetriever",
    "LiteratureSearchResult",
    "MultiPropertyFilterQuery",
    "PropertyPredicate",
    "QueryResponse",
    "RerankFn",
    "RetrievalConfig",
    "RouteDecision",
    "RouteMode",
    "StructuredParseError",
    "build_multi_property_query",
    "classify_evidence_role",
    "dashscope_reranker",
    "execute_pg_gate",
    "format_rerank_document",
    "parse_structured_query",
    "rerank_hits",
    "route_query",
]
