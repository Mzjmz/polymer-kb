"""Shared polymer-kb service used by FastAPI and FastMCP.

Both transports call these methods. SQL and retrieval decisions live here,
not in the route or tool wrappers. A default ``HybridRetriever`` is built
on first use so importing the API does not open PostgreSQL or Milvus.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any

from psycopg.rows import dict_row

from polymer_kb.api.schemas import (
    DocumentRevisionEntry,
    DocumentRevisionsResponse,
    EntityRelationSummary,
    EvidenceItemPayload,
    EvidenceSourceResponse,
    HealthResponse,
    LiteratureSearchRequest,
    LiteratureSearchResponse,
    MaterialEntityMatch,
    ResolveEntityResponse,
    RouteDecisionPayload,
    RoutedQueryRequest,
    RoutedQueryResponse,
)
from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect
from polymer_kb.domain.identity import extract_exact_tokens
from polymer_kb.ingestion.grade_resolver import alias_key
from polymer_kb.query.models import (
    CellCitation,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
    MultiPropertyFilterQuery,
)
from polymer_kb.query.pg_gate import execute_pg_gate
from polymer_kb.query.reranker import dashscope_reranker
from polymer_kb.query.retriever import (
    EvidenceItem,
    HybridRetriever,
    QueryResponse,
    RetrievalConfig,
)
from polymer_kb.sync import create_index_store
from polymer_kb.sync.worker import dashscope_embedder

_KIND_RANK = {"exact_canonical": 0, "approved_alias": 1, "exact_token": 2}
_NOT_FOUND = "not_found_or_out_of_scope"


def build_default_retriever(database_url: str | None = None) -> HybridRetriever:
    """Build the production retriever from process settings.

    ``settings.retrieval_backend`` selects Milvus or the PostgreSQL fallback.
    Called only when a service method needs retrieval and no retriever was
    injected.
    """

    settings = get_settings()
    url = database_url or settings.database_url
    store = create_index_store(settings, database_url=url)
    client = DashScopeClient(
        settings.llm_cache_dir,
        api_key=settings.dashscope_api_key,
        base_url=settings.dashscope_base_url,
    )
    return HybridRetriever(
        index_store=store,
        embed_fn=dashscope_embedder(client),
        rerank_fn=dashscope_reranker(client),
        database_url=url,
        conn=None,
    )


class PolymerKBService:
    """Application service over L1–L4 tables and ``HybridRetriever``."""

    def __init__(
        self,
        *,
        database_url: str | None = None,
        conn: Any = None,
        retriever: HybridRetriever | None = None,
        retriever_factory: Callable[[], HybridRetriever] | None = None,
    ) -> None:
        self._database_url = database_url
        self._conn = conn
        self._retriever = retriever
        self._retriever_factory = retriever_factory

    def health(self) -> HealthResponse:
        """Return liveness without touching PostgreSQL or Milvus."""

        return HealthResponse()

    def resolve_material_entity(
        self,
        query: str,
        *,
        polymer_family: str | None = None,
        manufacturer: str | None = None,
        limit: int = 10,
    ) -> ResolveEntityResponse:
        """Match a grade by canonical name, approved alias, or exact tokens.

        Token equality uses ``extract_exact_tokens`` on the whole surface.
        ``70G33`` does not match ``70G33L``. An unapproved color suffix such
        as ``NC010`` stays a different grade unless an approved alias says so.
        """

        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        family = _blank_to_none(polymer_family)
        maker = _blank_to_none(manufacturer)
        text = query if isinstance(query, str) else str(query)
        response = ResolveEntityResponse(
            query=text,
            polymer_family=family,
            manufacturer=maker,
        )
        if not text.strip():
            return response
        with self._connection() as conn:
            grades = _fetchall(
                conn,
                """
                SELECT grade_id, canonical_grade, polymer_family, manufacturer,
                       base_grade_code, color_variant_code
                FROM material_grades
                WHERE (%(polymer_family)s::text IS NULL
                       OR UPPER(polymer_family) = UPPER(%(polymer_family)s))
                  AND (%(manufacturer)s::text IS NULL
                       OR LOWER(BTRIM(manufacturer)) = LOWER(BTRIM(%(manufacturer)s)))
                ORDER BY canonical_grade, grade_id
                """,
                {"polymer_family": family, "manufacturer": maker},
            )
            aliases = _fetchall(
                conn,
                """
                SELECT ea.grade_id, ea.alias_text, ea.alias_normalized, ea.approved
                FROM entity_aliases ea
                JOIN material_grades mg ON mg.grade_id = ea.grade_id
                WHERE ea.approved IS TRUE
                  AND (%(polymer_family)s::text IS NULL
                       OR UPPER(mg.polymer_family) = UPPER(%(polymer_family)s))
                  AND (%(manufacturer)s::text IS NULL
                       OR LOWER(BTRIM(mg.manufacturer)) = LOWER(BTRIM(%(manufacturer)s)))
                """,
                {"polymer_family": family, "manufacturer": maker},
            )
        by_grade: dict[str, list[dict[str, Any]]] = {}
        for alias in aliases:
            if not alias.get("approved"):
                continue
            by_grade.setdefault(str(alias["grade_id"]), []).append(alias)
        found: list[MaterialEntityMatch] = []
        for grade in grades:
            kind = _match_grade(text, grade, by_grade.get(str(grade["grade_id"]), []))
            if kind is None:
                continue
            match_kind, matched_text = kind
            found.append(
                MaterialEntityMatch(
                    grade_id=str(grade["grade_id"]),
                    canonical_grade=str(grade["canonical_grade"]),
                    polymer_family=str(grade["polymer_family"]),
                    manufacturer=_text_or_none(grade.get("manufacturer")),
                    base_grade_code=_text_or_none(grade.get("base_grade_code")),
                    color_variant_code=_text_or_none(grade.get("color_variant_code")),
                    match_kind=match_kind,
                    matched_text=matched_text,
                )
            )
        found.sort(
            key=lambda item: (
                _KIND_RANK[item.match_kind],
                item.canonical_grade,
                item.grade_id,
            )
        )
        chosen = found[:limit]
        if not chosen:
            return response
        with self._connection() as conn:
            relations = _relations_for(conn, [item.grade_id for item in chosen])
        for item in chosen:
            item.relations = [
                relation
                for relation in relations
                if item.grade_id in {relation.source_grade_id, relation.target_grade_id}
            ]
        response.matches = chosen
        return response

    def query_structured_properties(
        self,
        query: MultiPropertyFilterQuery,
    ) -> GatedQueryResult:
        """Run the PostgreSQL hard gate for one structured query."""

        return execute_pg_gate(
            query,
            conn=self._conn,
            database_url=self._database_url,
        )

    def routed_query(self, request: RoutedQueryRequest) -> RoutedQueryResponse:
        """Route one question and map the retriever response."""

        config = _retrieval_config(
            experiment_id=request.experiment_id,
            top_k=request.top_k,
            include_property_cards=request.include_property_cards,
            enable_mode_a_routing=request.enable_mode_a_routing,
            fetch_mode_a_supplementary_context=request.fetch_mode_a_supplementary_context,
        )
        response = self._require_retriever().query(
            request.query,
            structured_query=request.structured_query,
            caller_scope_filter=request.caller_scope_filter,
            allow_cross_doc_join=request.allow_cross_doc_join,
            min_trust_level=request.min_trust_level,
            config=config,
        )
        return _routed_response(response)

    def search_literature_evidence(
        self,
        request: LiteratureSearchRequest,
    ) -> LiteratureSearchResponse:
        """Run Mode B retrieval. ``grade`` filters ``canonical_grade``."""

        config = _retrieval_config(
            experiment_id=request.experiment_id,
            top_k=request.top_k,
            include_property_cards=request.include_property_cards,
            enable_mode_a_routing=False,
            fetch_mode_a_supplementary_context=None,
        )
        result = self._require_retriever().search_literature(
            request.query,
            caller_scope_filter=request.caller_scope_filter,
            config=config,
            polymer_family=_blank_to_none(request.polymer_family),
            doc_type=request.doc_type,
            canonical_grade=_blank_to_none(request.grade),
        )
        return LiteratureSearchResponse(
            query=request.query,
            abstained=result.abstained,
            abstention_reason=result.abstention_reason,
            experiment_id=config.experiment_id,
            results=[_evidence_payload(item) for item in result.items],
        )

    def get_evidence_source(
        self,
        block_id: str,
        *,
        prop_id: str | None = None,
        caller_scope_filter: str = "public",
    ) -> EvidenceSourceResponse:
        """Return one in-scope block. A missing or foreign scope is not found.

        A searchable ``prop_id`` becomes a ``GatedPropertyFact``. A row that
        exists on the block but is outside ``v_searchable_properties`` is
        returned only as ``property_audit``.
        """

        missing = EvidenceSourceResponse(
            found=False,
            reason=_NOT_FOUND,
            block_id=block_id,
        )
        with self._connection() as conn:
            row = _fetchone(
                conn,
                """
                SELECT pb.block_id, pb.doc_id, pb.is_active_parse, pb.page_no,
                       pb.page_span, pb.block_type, pb.section_path, pb.bbox,
                       pb.content_text, pb.content_html, pb.content_latex,
                       pb.table_grid_json, pb.linked_footnote_ids,
                       pb.linked_footnote_text, pb.is_cross_page_merged,
                       pb.merge_audit_json,
                       rd.doc_revision, rd.is_latest_revision, rd.doc_type,
                       rd.polymer_family, rd.manufacturer, rd.scope_tag,
                       rd.file_name, rd.source_url, rd.parser_fingerprint,
                       rd.parse_status
                FROM parsed_blocks pb
                JOIN raw_documents rd ON pb.doc_id = rd.doc_id
                WHERE pb.block_id = %(block_id)s
                  AND rd.scope_tag = %(scope)s
                """,
                {"block_id": block_id, "scope": caller_scope_filter},
            )
            if row is None:
                return missing
            fact: GatedPropertyFact | None = None
            audit: dict[str, Any] | None = None
            if prop_id:
                searchable = _fetchone(
                    conn,
                    """
                    SELECT *
                    FROM v_searchable_properties
                    WHERE prop_id = %(prop_id)s
                      AND block_id = %(block_id)s
                      AND scope_tag = %(scope)s
                    """,
                    {
                        "prop_id": prop_id,
                        "block_id": block_id,
                        "scope": caller_scope_filter,
                    },
                )
                if searchable is not None:
                    fact = _fact_from_searchable_row(searchable)
                else:
                    hidden = _fetchone(
                        conn,
                        """
                        SELECT mp.prop_id, mp.review_status, mp.trust_level,
                               mp.conflict_group_id, mp.is_latest_revision,
                               mp.value_role, rd.doc_revision
                        FROM material_properties mp
                        JOIN raw_documents rd ON mp.doc_id = rd.doc_id
                        WHERE mp.prop_id = %(prop_id)s
                          AND mp.block_id = %(block_id)s
                          AND rd.scope_tag = %(scope)s
                        """,
                        {
                            "prop_id": prop_id,
                            "block_id": block_id,
                            "scope": caller_scope_filter,
                        },
                    )
                    if hidden is not None:
                        audit = {
                            "prop_id": str(hidden["prop_id"]),
                            "review_status": str(hidden["review_status"]),
                            "trust_level": str(hidden["trust_level"]),
                            "conflict_group_id": _text_or_none(hidden.get("conflict_group_id")),
                            "is_latest_revision": bool(hidden["is_latest_revision"]),
                            "doc_revision": str(hidden["doc_revision"]),
                            "value_role": str(hidden["value_role"]),
                        }
        return EvidenceSourceResponse(
            found=True,
            reason=None,
            block_id=str(row["block_id"]),
            doc_id=str(row["doc_id"]),
            doc_revision=str(row["doc_revision"]),
            is_latest_revision=bool(row["is_latest_revision"]),
            doc_type=str(row["doc_type"]),
            polymer_family=str(row["polymer_family"]),
            manufacturer=_text_or_none(row.get("manufacturer")),
            scope_tag=str(row["scope_tag"]),
            file_name=_text_or_none(row.get("file_name")),
            source_url=_text_or_none(row.get("source_url")),
            parser_fingerprint=_text_or_none(row.get("parser_fingerprint")),
            parse_status=str(row["parse_status"]),
            is_active_parse=bool(row["is_active_parse"]),
            page_no=int(row["page_no"]),
            page_span=_as_list(row.get("page_span")),
            block_type=str(row["block_type"]),
            section_path=_text_or_none(row.get("section_path")),
            bbox=_parse_json(row.get("bbox")),
            content_text=_text_or_none(row.get("content_text")),
            content_html=_text_or_none(row.get("content_html")),
            content_latex=_text_or_none(row.get("content_latex")),
            table_grid_json=_parse_json(row.get("table_grid_json")),
            linked_footnote_ids=_as_list(row.get("linked_footnote_ids")),
            linked_footnote_text=_text_or_none(row.get("linked_footnote_text")),
            is_cross_page_merged=bool(row["is_cross_page_merged"]),
            merge_audit_json=_parse_json(row.get("merge_audit_json")),
            property_fact=fact,
            property_audit=audit,
        )

    def get_document_revisions(
        self,
        doc_id: str,
        *,
        caller_scope_filter: str = "public",
    ) -> DocumentRevisionsResponse | None:
        """List in-scope revisions that share ``revision_group_key``.

        A document outside ``caller_scope_filter`` returns ``None``. Other
        scopes in the same group are omitted.
        """

        with self._connection() as conn:
            requested = _fetchone(
                conn,
                """
                SELECT doc_id, revision_group_key
                FROM raw_documents
                WHERE doc_id = %(doc_id)s
                  AND scope_tag = %(scope)s
                """,
                {"doc_id": doc_id, "scope": caller_scope_filter},
            )
            if requested is None:
                return None
            group_key = str(requested["revision_group_key"])
            rows = _fetchall(
                conn,
                """
                SELECT rd.doc_id, rd.doc_revision, rd.is_latest_revision,
                       rd.revision_group_key, rd.sha256, rd.doc_type,
                       rd.polymer_family, rd.manufacturer, rd.scope_tag,
                       rd.file_name, rd.source_url, rd.parser_fingerprint,
                       rd.parse_status, rd.created_at,
                       (
                           SELECT COUNT(*)
                           FROM parsed_blocks pb
                           WHERE pb.doc_id = rd.doc_id
                       ) AS total_block_count,
                       (
                           SELECT COUNT(*)
                           FROM parsed_blocks pb
                           WHERE pb.doc_id = rd.doc_id
                             AND pb.is_active_parse
                       ) AS active_block_count
                FROM raw_documents rd
                WHERE rd.revision_group_key = %(group_key)s
                  AND rd.scope_tag = %(scope)s
                ORDER BY rd.created_at ASC, rd.doc_id ASC
                """,
                {"group_key": group_key, "scope": caller_scope_filter},
            )
            doc_ids = [str(row["doc_id"]) for row in rows]
            counts: dict[str, dict[str, int]] = {item: {} for item in doc_ids}
            if doc_ids:
                grouped = _fetchall(
                    conn,
                    """
                    SELECT doc_id, review_status, COUNT(*)::int AS n
                    FROM material_properties
                    WHERE doc_id = ANY(%(doc_ids)s)
                    GROUP BY doc_id, review_status
                    ORDER BY doc_id, review_status
                    """,
                    {"doc_ids": doc_ids},
                )
                for item in grouped:
                    counts[str(item["doc_id"])][str(item["review_status"])] = int(item["n"])
        revisions = [
            DocumentRevisionEntry(
                doc_id=str(row["doc_id"]),
                doc_revision=str(row["doc_revision"]),
                is_latest_revision=bool(row["is_latest_revision"]),
                revision_group_key=str(row["revision_group_key"]),
                sha256=str(row["sha256"]),
                doc_type=str(row["doc_type"]),
                polymer_family=str(row["polymer_family"]),
                manufacturer=_text_or_none(row.get("manufacturer")),
                scope_tag=str(row["scope_tag"]),
                file_name=_text_or_none(row.get("file_name")),
                source_url=_text_or_none(row.get("source_url")),
                parser_fingerprint=_text_or_none(row.get("parser_fingerprint")),
                parse_status=str(row["parse_status"]),
                created_at=row["created_at"],
                active_block_count=int(row["active_block_count"]),
                total_block_count=int(row["total_block_count"]),
                property_status_counts=counts.get(str(row["doc_id"]), {}),
            )
            for row in rows
        ]
        latest = [item.doc_id for item in revisions if item.is_latest_revision]
        return DocumentRevisionsResponse(
            requested_doc_id=doc_id,
            revision_group_key=group_key,
            latest_doc_id=latest[-1] if latest else None,
            total_revisions=len(revisions),
            revisions=revisions,
        )

    def _require_retriever(self) -> HybridRetriever:
        if self._retriever is not None:
            return self._retriever
        if self._retriever_factory is not None:
            self._retriever = self._retriever_factory()
            return self._retriever
        self._retriever = build_default_retriever(self._database_url)
        return self._retriever

    @contextmanager
    def _connection(self) -> Iterator[Any]:
        if self._conn is not None:
            yield self._conn
            return
        with connect(self._database_url) as conn:
            yield conn


def _retrieval_config(
    *,
    experiment_id: str | None,
    top_k: int | None,
    include_property_cards: bool | None,
    enable_mode_a_routing: bool | None,
    fetch_mode_a_supplementary_context: bool | None,
) -> RetrievalConfig:
    if experiment_id is None:
        config = RetrievalConfig()
    else:
        config = RetrievalConfig.for_experiment(experiment_id)  # type: ignore[arg-type]
    changes: dict[str, Any] = {}
    if top_k is not None:
        changes["top_k"] = top_k
    if include_property_cards is not None:
        changes["include_property_cards"] = include_property_cards
    if enable_mode_a_routing is not None:
        changes["enable_mode_a_routing"] = enable_mode_a_routing
    if fetch_mode_a_supplementary_context is not None:
        changes["fetch_mode_a_supplementary_context"] = fetch_mode_a_supplementary_context
    if not changes:
        return config
    return replace(config, **changes)


def _routed_response(response: QueryResponse) -> RoutedQueryResponse:
    route = response.route
    return RoutedQueryResponse(
        query=response.query,
        route=RouteDecisionPayload(
            mode=route.mode,
            triggered_mode_a=route.triggered_mode_a,
            trigger_reasons=list(route.trigger_reasons),
            has_mechanism_intent=route.has_mechanism_intent,
            routing_enabled=route.routing_enabled,
        ),
        abstained=response.abstained,
        abstention_reason=response.abstention_reason,
        experiment_id=response.experiment_id,
        gated_structured_facts=response.gated_structured_facts,
        supplementary_context=[
            _evidence_payload(item) for item in response.supplementary_context
        ],
        mechanism_context=[_evidence_payload(item) for item in response.mechanism_context],
    )


def _evidence_payload(item: EvidenceItem) -> EvidenceItemPayload:
    return EvidenceItemPayload(
        chunk_id=item.chunk_id,
        chunk_kind=item.chunk_kind,
        block_type=item.block_type,
        evidence_role=item.evidence_role,
        can_promote_numbers_as_verified_fact=item.can_promote_numbers_as_verified_fact,
        doc_id=item.doc_id,
        block_id=item.block_id,
        doc_type=item.doc_type,
        polymer_family=item.polymer_family,
        canonical_grade=item.canonical_grade,
        page_no=item.page_no,
        bbox_json=item.bbox_json,
        trust_level=item.trust_level,
        scope_tag=item.scope_tag,
        header_context=item.header_context,
        body_text=item.body_text,
        footnote_text=item.footnote_text,
        retrieval_score=item.retrieval_score,
        rerank_score=item.rerank_score,
        channels=list(item.channels),
    )


def _fact_from_searchable_row(row: dict[str, Any]) -> GatedPropertyFact:
    """Render one view row as a direct lookup, not a predicate match."""

    conditions = ConditionEcho(
        test_standard_raw=_text_or_none(row.get("test_standard_raw")),
        test_standard_family=_text_or_none(row.get("test_standard_family")),
        specimen_code=_text_or_none(row.get("specimen_code")),
        condition_state=row.get("condition_state"),
        condition_temp_c=row.get("condition_temp_c"),
        condition_humidity_pct=row.get("condition_humidity_pct"),
        condition_load_mpa=row.get("condition_load_mpa"),
        condition_thickness_mm=row.get("condition_thickness_mm"),
        condition_frequency_hz=row.get("condition_frequency_hz"),
        condition_extra_json=_as_object(row.get("condition_extra_json")),
    )
    citation = CellCitation(
        doc_id=str(row["doc_id"]),
        block_id=str(row["block_id"]),
        evidence_quote=_text_or_none(row.get("evidence_quote")),
        evidence_page=row.get("evidence_page"),
        evidence_bbox=_parse_json(row.get("evidence_bbox")),
        source_row_idx=row.get("source_row_idx"),
        source_col_idx=row.get("source_col_idx"),
        bound_col_header=_text_or_none(row.get("bound_col_header")),
        bound_footnote_markers=_as_list(row.get("bound_footnote_markers")),
    )
    return GatedPropertyFact(
        prop_id=str(row["prop_id"]),
        doc_id=str(row["doc_id"]),
        doc_revision=str(row["doc_revision"]),
        block_id=str(row["block_id"]),
        grade_id=str(row["grade_id"]),
        canonical_grade=str(row["canonical_grade"]),
        polymer_family=str(row["polymer_family"]),
        manufacturer=_text_or_none(row.get("manufacturer")),
        property_category=str(row["property_category"]),
        property_name_std=str(row["property_name_std"]),
        property_name_raw=_text_or_none(row.get("property_name_raw")),
        value_role=str(row["value_role"]),
        raw_value_str=_text_or_none(row.get("raw_value_str")),
        raw_unit=_text_or_none(row.get("raw_unit")),
        value_relation=str(row["value_relation"]),
        si_lower=row.get("si_lower"),
        si_lower_inclusive=bool(row["si_lower_inclusive"]),
        si_upper=row.get("si_upper"),
        si_upper_inclusive=bool(row["si_upper_inclusive"]),
        is_approximate=bool(row["is_approximate"]),
        si_unit=_text_or_none(row.get("si_unit")),
        enum_value_std=_text_or_none(row.get("enum_value_std")),
        trust_level=str(row["trust_level"]),
        review_status=str(row["review_status"]),
        scope_tag=str(row["scope_tag"]),
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=conditions,
        citation=citation,
    )


def _match_grade(
    query: str,
    grade: dict[str, Any],
    aliases: list[dict[str, Any]],
) -> tuple[str, str] | None:
    query_key = alias_key(query)
    canonical = str(grade["canonical_grade"])
    if query_key and query_key == alias_key(canonical):
        return "exact_canonical", canonical
    for alias in aliases:
        if not alias.get("approved"):
            continue
        normalized = str(alias.get("alias_normalized") or "")
        if query_key and query_key == alias_key(normalized):
            return "approved_alias", str(alias.get("alias_text") or normalized)
    if _exact_token_match(query, canonical):
        return "exact_token", " ".join(query.split())
    return None


def _exact_token_match(query: str, canonical: str) -> bool:
    """True only when both surfaces emit the same exact-token set.

    Set equality rejects a truncated prefix (``70G33`` versus ``70G33L``)
    and an extra color token (``NC010``) that was not registered as an alias.
    """

    query_tokens = extract_exact_tokens(query)
    grade_tokens = extract_exact_tokens(canonical)
    if not query_tokens or not grade_tokens:
        return False
    return set(query_tokens) == set(grade_tokens)


def _relations_for(conn: Any, grade_ids: list[str]) -> list[EntityRelationSummary]:
    rows = _fetchall(
        conn,
        """
        SELECT er.relation_id, er.source_grade_id, er.target_grade_id,
               er.relation_type, er.doc_id, er.metadata_json,
               src.canonical_grade AS source_canonical_grade,
               tgt.canonical_grade AS target_canonical_grade
        FROM entity_relations er
        JOIN material_grades src ON src.grade_id = er.source_grade_id
        JOIN material_grades tgt ON tgt.grade_id = er.target_grade_id
        WHERE er.source_grade_id = ANY(%(ids)s)
           OR er.target_grade_id = ANY(%(ids)s)
        ORDER BY er.relation_id
        """,
        {"ids": grade_ids},
    )
    return [
        EntityRelationSummary(
            relation_id=int(row["relation_id"]),
            source_grade_id=str(row["source_grade_id"]),
            target_grade_id=str(row["target_grade_id"]),
            relation_type=str(row["relation_type"]),
            doc_id=_text_or_none(row.get("doc_id")),
            metadata_json=_as_object(row.get("metadata_json")),
            source_canonical_grade=_text_or_none(row.get("source_canonical_grade")),
            target_canonical_grade=_text_or_none(row.get("target_canonical_grade")),
        )
        for row in rows
    ]


def _fetchall(conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, params)
        return list(cursor.fetchall())


def _fetchone(conn: Any, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
    rows = _fetchall(conn, sql, params)
    if not rows:
        return None
    return rows[0]


def _blank_to_none(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _text_or_none(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _parse_json(value: Any) -> Any:
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        return json.loads(text)
    return value


def _as_object(value: Any) -> dict[str, Any]:
    parsed = _parse_json(value)
    if parsed is None:
        return {}
    if isinstance(parsed, dict):
        return parsed
    raise TypeError(f"expected a JSON object, got {type(parsed).__name__}")


def _as_list(value: Any) -> list[Any]:
    parsed = _parse_json(value)
    if parsed is None:
        return []
    if isinstance(parsed, list):
        return parsed
    raise TypeError(f"expected a JSON list, got {type(parsed).__name__}")


__all__ = ["PolymerKBService", "build_default_retriever"]
