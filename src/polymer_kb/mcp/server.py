"""Four thin FastMCP tools over ``PolymerKBService``.

Importing this module does not open PostgreSQL or Milvus. The default
service builds a retriever on the first retrieval call. ``python -m
polymer_kb.mcp.server`` serves the tools on stdio.
"""

from __future__ import annotations

from typing import Literal

from fastmcp import FastMCP

from polymer_kb.api.schemas import (
    EvidenceSourceResponse,
    LiteratureSearchRequest,
    LiteratureSearchResponse,
    ResolveEntityResponse,
)
from polymer_kb.api.service import PolymerKBService
from polymer_kb.query.models import (
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)

DocTypeName = Literal["TDS", "PAPER", "PATENT"]
TrustLevelName = Literal["model_extracted", "expert_verified"]


def create_mcp_server(service: PolymerKBService | None = None) -> FastMCP:
    """Register the four PRD tools. Pass ``service`` in tests."""

    resolved = service if service is not None else PolymerKBService()
    mcp = FastMCP(
        "polymer-kb",
        instructions=(
            "Resolve polymer grades, query gated properties, search literature, "
            "and open one evidence block."
        ),
    )

    @mcp.tool
    def resolve_material_entity(
        query: str,
        polymer_family: str | None = None,
        manufacturer: str | None = None,
        limit: int = 10,
    ) -> ResolveEntityResponse:
        """Resolve a grade by canonical name, approved alias, or exact token."""

        return resolved.resolve_material_entity(
            query,
            polymer_family=polymer_family,
            manufacturer=manufacturer,
            limit=limit,
        )

    @mcp.tool
    def query_structured_properties(
        predicates: list[PropertyPredicate],
        grade: str | None = None,
        polymer_family: str | None = None,
        manufacturer: str | None = None,
        allow_cross_doc_join: bool = False,
        caller_scope_filter: str = "public",
        min_trust_level: TrustLevelName | None = None,
    ) -> GatedQueryResult:
        """Query gated properties. The body is one MultiPropertyFilterQuery."""

        structured = MultiPropertyFilterQuery(
            predicates=predicates,
            grade=grade,
            polymer_family=polymer_family,
            manufacturer=manufacturer,
            allow_cross_doc_join=allow_cross_doc_join,
            caller_scope_filter=caller_scope_filter,
            min_trust_level=min_trust_level,
        )
        return resolved.query_structured_properties(structured)

    @mcp.tool
    def search_literature_evidence(
        query: str,
        caller_scope_filter: str = "public",
        polymer_family: str | None = None,
        doc_type: DocTypeName | None = None,
        grade: str | None = None,
        include_property_cards: bool = True,
        top_k: int = 5,
    ) -> LiteratureSearchResponse:
        """Search Mode B literature. Raw table numbers stay unverified."""

        request = LiteratureSearchRequest(
            query=query,
            caller_scope_filter=caller_scope_filter,
            polymer_family=polymer_family,
            doc_type=doc_type,
            grade=grade,
            include_property_cards=include_property_cards,
            top_k=top_k,
        )
        return resolved.search_literature_evidence(request)

    @mcp.tool
    def get_evidence_source(
        block_id: str,
        prop_id: str | None = None,
        caller_scope_filter: str = "public",
    ) -> EvidenceSourceResponse:
        """Open one block in the caller scope, with a fact or an audit row."""

        return resolved.get_evidence_source(
            block_id,
            prop_id=prop_id,
            caller_scope_filter=caller_scope_filter,
        )

    return mcp


mcp = create_mcp_server()


def main() -> None:
    """Serve the four tools on stdio."""

    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()


__all__ = ["create_mcp_server", "main", "mcp"]
