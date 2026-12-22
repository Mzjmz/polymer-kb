"""Four thin FastMCP tools over ``PolymerKBService``.

Importing this module does not open PostgreSQL or Milvus. The default
service builds a retriever on the first retrieval call. ``python -m
polymer_kb.mcp.server`` serves the tools on stdio by default, or on
streamable HTTP when ``--transport http`` is supplied.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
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
from polymer_kb.runtime import (
    PROFILES,
    build_runtime,
    redact_secrets,
    resolve_profile_target,
)

DocTypeName = Literal["TDS", "PAPER", "PATENT", "LAB_EXPERIMENT", "PROJECT_REPORT"]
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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polymer_kb.mcp.server",
        description="Serve the four polymer-kb FastMCP tools over stdio or streamable HTTP.",
    )
    parser.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--path", default="/mcp")
    parser.add_argument("--profile", choices=PROFILES, default="v1")
    parser.add_argument("--db-name", default=None)
    parser.add_argument("--collection", default=None)
    parser.add_argument(
        "--direct",
        action="store_true",
        help="Ignore HTTP(S)_PROXY (trust_env=False) for domestic endpoints.",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Disable Mode B stage-2 answer verification.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Serve the four tools on stdio (default) or streamable HTTP."""

    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except argparse.ArgumentError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2
    except SystemExit as exc:
        code = exc.code
        if code is None or code == 0:
            return 0
        return code if isinstance(code, int) else 2

    is_default_stdio = (
        args.transport == "stdio"
        and args.profile == "v1"
        and args.db_name is None
        and args.collection is None
        and not args.direct
        and not args.no_verify
    )
    if is_default_stdio:
        try:
            mcp.run(transport="stdio")
            return 0
        except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
            print(redact_secrets(f"{type(exc).__name__}: {exc}"), file=sys.stderr)
            return 1

    try:
        target = resolve_profile_target(
            profile=args.profile,
            db_name=args.db_name,
            collection=args.collection,
        )
    except ValueError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2

    handle = None
    try:
        handle = build_runtime(
            target,
            direct=bool(args.direct),
            enable_verification=not args.no_verify,
        )
        server = create_mcp_server(handle.service)
        if args.transport == "http":
            server.run(
                transport="streamable-http",
                host=args.host,
                port=args.port,
                path=args.path,
            )
        else:
            server.run(transport="stdio")
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        print(redact_secrets(f"{type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1
    finally:
        if handle is not None:
            try:
                handle.close()
            except Exception as exc:  # noqa: BLE001 - closing must not hide result
                print(redact_secrets(f"{type(exc).__name__}: {exc}"), file=sys.stderr)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["create_mcp_server", "main", "mcp"]
