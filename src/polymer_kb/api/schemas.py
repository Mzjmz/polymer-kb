"""HTTP and MCP payloads for Stage 4.

Request bodies that already exist as query contracts are reused. New models
only describe transport fields the gate and the retriever do not own.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from polymer_kb.experiments.models import ExperimentAdviseResult, ProjectAnalysisSnapshot
from polymer_kb.query.models import GatedPropertyFact, GatedQueryResult, MultiPropertyFilterQuery
from polymer_kb.query.retriever import EvidenceRole, ExperimentId
from polymer_kb.query.router import RouteMode

TrustLevelName = Literal["model_extracted", "expert_verified"]
DocTypeName = Literal["TDS", "PAPER", "PATENT", "LAB_EXPERIMENT", "PROJECT_REPORT"]
EntityMatchKind = Literal["exact_canonical", "approved_alias", "exact_token"]


class EntityRelationSummary(BaseModel):
    """One ``entity_relations`` row touching a resolved grade."""

    relation_id: int
    source_grade_id: str
    target_grade_id: str
    relation_type: str
    doc_id: str | None = None
    metadata_json: dict[str, Any] = Field(default_factory=dict)
    source_canonical_grade: str | None = None
    target_canonical_grade: str | None = None


class MaterialEntityMatch(BaseModel):
    """One grade hit. ``match_kind`` never uses a truncated prefix."""

    grade_id: str
    canonical_grade: str
    polymer_family: str
    manufacturer: str | None = None
    base_grade_code: str | None = None
    color_variant_code: str | None = None
    match_kind: EntityMatchKind
    matched_text: str
    relations: list[EntityRelationSummary] = Field(default_factory=list)


class ResolveEntityResponse(BaseModel):
    """Entity resolution result. Grades are ordered strongest match first."""

    query: str
    polymer_family: str | None = None
    manufacturer: str | None = None
    matches: list[MaterialEntityMatch] = Field(default_factory=list)


class EvidenceItemPayload(BaseModel):
    """Typed mirror of ``EvidenceItem`` for JSON clients."""

    chunk_id: str
    chunk_kind: str
    block_type: str
    evidence_role: EvidenceRole
    can_promote_numbers_as_verified_fact: bool
    doc_id: str
    block_id: str
    doc_type: str
    polymer_family: str
    canonical_grade: str
    page_no: int
    bbox_json: Any = None
    trust_level: str
    scope_tag: str
    header_context: str
    body_text: str
    footnote_text: str
    retrieval_score: float
    rerank_score: float | None = None
    channels: list[str] = Field(default_factory=list)


class RouteDecisionPayload(BaseModel):
    """JSON form of ``RouteDecision``. Trigger reasons stay a list."""

    mode: RouteMode
    triggered_mode_a: bool
    trigger_reasons: list[str] = Field(default_factory=list)
    has_mechanism_intent: bool
    routing_enabled: bool


class LiteratureSearchRequest(BaseModel):
    """Mode B literature search. Routing stays off for this body."""

    query: str = Field(..., min_length=1, max_length=4000)
    caller_scope_filter: str = "public"
    polymer_family: str | None = None
    doc_type: DocTypeName | None = None
    grade: str | None = None
    include_property_cards: bool = True
    top_k: int = Field(default=5, ge=1, le=50)
    experiment_id: ExperimentId | None = None


class LiteratureSearchResponse(BaseModel):
    """Literature hits with evidence roles left explicit."""

    query: str
    abstained: bool
    abstention_reason: str | None = None
    experiment_id: str | None = None
    results: list[EvidenceItemPayload] = Field(default_factory=list)


class RoutedQueryRequest(BaseModel):
    """One routed question. Explicit overrides win over the experiment row."""

    query: str = Field(..., min_length=1, max_length=4000)
    structured_query: MultiPropertyFilterQuery | None = None
    caller_scope_filter: str = "public"
    allow_cross_doc_join: bool = False
    min_trust_level: TrustLevelName | None = None
    experiment_id: ExperimentId | None = None
    top_k: int = Field(default=5, ge=1, le=50)
    include_property_cards: bool | None = None
    enable_mode_a_routing: bool | None = None
    fetch_mode_a_supplementary_context: bool = True


class RoutedQueryResponse(BaseModel):
    """Routed answer. Structured facts and literature stay in separate fields."""

    query: str
    route: RouteDecisionPayload
    abstained: bool
    abstention_reason: str | None = None
    experiment_id: str | None = None
    gated_structured_facts: GatedQueryResult | None = None
    supplementary_context: list[EvidenceItemPayload] = Field(default_factory=list)
    mechanism_context: list[EvidenceItemPayload] = Field(default_factory=list)


class EvidenceSourceResponse(BaseModel):
    """One parsed block, plus an optional gated fact or a non-searchable audit."""

    found: bool
    reason: str | None = None
    block_id: str
    doc_id: str | None = None
    doc_revision: str | None = None
    is_latest_revision: bool | None = None
    doc_type: str | None = None
    polymer_family: str | None = None
    manufacturer: str | None = None
    scope_tag: str | None = None
    file_name: str | None = None
    source_url: str | None = None
    parser_fingerprint: str | None = None
    parse_status: str | None = None
    is_active_parse: bool | None = None
    page_no: int | None = None
    page_span: list[Any] = Field(default_factory=list)
    block_type: str | None = None
    section_path: str | None = None
    bbox: Any = None
    content_text: str | None = None
    content_html: str | None = None
    content_latex: str | None = None
    table_grid_json: Any = None
    linked_footnote_ids: list[Any] = Field(default_factory=list)
    linked_footnote_text: str | None = None
    is_cross_page_merged: bool | None = None
    merge_audit_json: Any = None
    property_fact: GatedPropertyFact | None = None
    property_audit: dict[str, Any] | None = None


class DocumentRevisionEntry(BaseModel):
    """One document in a revision group, with block and property counts."""

    doc_id: str
    doc_revision: str
    is_latest_revision: bool
    revision_group_key: str
    sha256: str
    doc_type: str
    polymer_family: str
    manufacturer: str | None = None
    scope_tag: str
    file_name: str | None = None
    source_url: str | None = None
    parser_fingerprint: str | None = None
    parse_status: str
    created_at: datetime
    active_block_count: int
    total_block_count: int
    property_status_counts: dict[str, int] = Field(default_factory=dict)


class DocumentRevisionsResponse(BaseModel):
    """Every in-scope revision that shares the requested document's group."""

    requested_doc_id: str
    revision_group_key: str
    latest_doc_id: str | None = None
    total_revisions: int
    revisions: list[DocumentRevisionEntry]


class HealthResponse(BaseModel):
    """Liveness payload. It does not open PostgreSQL or Milvus."""

    status: Literal["ok"] = "ok"
    service: str = "polymer-kb"


class ReadinessResponse(BaseModel):
    """Readiness payload. ``degraded`` means PostgreSQL or the index is unavailable."""

    status: Literal["ready", "degraded"]
    postgres_ok: bool
    index_ok: bool
    retrieval_backend: str
    documents_ready: int = 0
    active_blocks: int = 0
    searchable_properties: int = 0
    outbox_pending: int = 0
    detail: str | None = None


class AnswerCitationPayload(BaseModel):
    """One citation returned by ``POST /api/v1/answer``."""

    doc_id: str
    block_id: str
    page_no: int
    evidence_role: str
    verified: bool = True
    file_name: str | None = None


class AnswerRequest(RoutedQueryRequest):
    """Routed question whose answer is synthesized from the retrieval result."""

    verify_answer: bool | None = None


class AnswerResponse(BaseModel):
    """Grounded answer. ``query_response`` is the underlying routed retrieval."""

    query: str
    route: RouteDecisionPayload
    abstained: bool
    abstention_reason: str | None = None
    answer_text: str
    structured_answer_text: str | None = None
    mechanism_answer_text: str | None = None
    citations: list[AnswerCitationPayload] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    query_response: RoutedQueryResponse


class ProjectListEntry(BaseModel):
    """Summary row for one in-scope experiment project."""

    project_id: str
    project_code: str
    scope_tag: str
    title: str
    polymer_family: str
    status: str
    run_count: int = 0


class ProjectListResponse(BaseModel):
    """Projects visible under ``caller_scope_filter``."""

    caller_scope_filter: str
    projects: list[ProjectListEntry] = Field(default_factory=list)


class ExperimentAdviseRequest(BaseModel):
    """Mode D request asking for the next experiment proposal."""

    query: str = Field(..., min_length=1, max_length=4000)
    caller_scope_filter: str = "public"
    include_literature: bool = True
    top_k: int = Field(default=5, ge=1, le=20)


__all__ = [
    "AnswerCitationPayload",
    "AnswerRequest",
    "AnswerResponse",
    "DocumentRevisionEntry",
    "DocumentRevisionsResponse",
    "EntityRelationSummary",
    "EvidenceItemPayload",
    "EvidenceSourceResponse",
    "ExperimentAdviseRequest",
    "ExperimentAdviseResult",
    "HealthResponse",
    "LiteratureSearchRequest",
    "LiteratureSearchResponse",
    "MaterialEntityMatch",
    "ProjectAnalysisSnapshot",
    "ProjectListEntry",
    "ProjectListResponse",
    "ReadinessResponse",
    "ResolveEntityResponse",
    "RouteDecisionPayload",
    "RoutedQueryRequest",
    "RoutedQueryResponse",
]
