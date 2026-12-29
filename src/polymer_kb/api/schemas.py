"""HTTP and MCP payloads for Stage 4.

Request bodies that already exist as query contracts are reused. New models
only describe transport fields the gate and the retriever do not own.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from polymer_kb.experiments.models import ExperimentAdviseResult, ProjectAnalysisSnapshot
from polymer_kb.query.models import GatedPropertyFact, GatedQueryResult, MultiPropertyFilterQuery
from polymer_kb.query.retriever import EvidenceRole, ExperimentId
from polymer_kb.query.router import RouteMode

TrustLevelName = Literal["model_extracted", "expert_verified"]
DocTypeName = Literal["TDS", "PAPER", "PATENT", "LAB_EXPERIMENT", "PROJECT_REPORT"]
EntityMatchKind = Literal["exact_canonical", "approved_alias", "exact_token"]

_INVISIBLE_FORMAT_RE = re.compile(r"[\u200b\u200c\u200d\u2060\ufeff]+")


def _validate_query_text(value: str) -> str:
    if "\x00" in value:
        raise ValueError("query must not contain NUL bytes")
    if not _INVISIBLE_FORMAT_RE.sub("", value).strip():
        raise ValueError("query must not be empty or contain only invisible characters")
    return value


QueryText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=4000),
    AfterValidator(_validate_query_text),
]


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

    query: QueryText
    caller_scope_filter: str = "public"
    polymer_family: str | None = None
    doc_type: DocTypeName | None = None
    grade: str | None = None
    include_property_cards: bool = True
    top_k: int = Field(default=5, ge=1, le=50)
    experiment_id: ExperimentId | None = None
    allow_taxonomy_analogy: bool = False


class LiteratureSearchResponse(BaseModel):
    """Literature hits with evidence roles left explicit."""

    query: str
    abstained: bool
    abstention_reason: str | None = None
    experiment_id: str | None = None
    results: list[EvidenceItemPayload] = Field(default_factory=list)
    fallback_mode: str | None = None
    analogy_suggestions: list[dict[str, Any]] = Field(default_factory=list)


class RoutedQueryRequest(BaseModel):
    """One routed question. Explicit overrides win over the experiment row."""

    query: QueryText
    structured_query: MultiPropertyFilterQuery | None = None
    caller_scope_filter: str = "public"
    allow_cross_doc_join: bool = False
    min_trust_level: TrustLevelName | None = None
    experiment_id: ExperimentId | None = None
    top_k: int = Field(default=5, ge=1, le=50)
    include_property_cards: bool | None = None
    enable_mode_a_routing: bool | None = None
    fetch_mode_a_supplementary_context: bool = True
    include_conflicts: bool = False
    allow_taxonomy_analogy: bool = False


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
    fallback_mode: str | None = None
    analogy_suggestions: list[dict[str, Any]] = Field(default_factory=list)


class AdjacentBlockContext(BaseModel):
    """One adjacent in-scope parsed block around the requested evidence block."""

    relation: Literal["prev", "next"]
    block_id: str
    block_type: str
    page_no: int
    reading_order_idx: int
    content_text: str | None = None
    content_latex: str | None = None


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
    reading_order_idx: int | None = None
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
    adjacent_blocks: list[AdjacentBlockContext] = Field(default_factory=list)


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


class ConversationTurnPayload(BaseModel):
    """One compact historical turn sent for stateless multi-turn follow-ups."""

    query: QueryText
    answer_summary: str = Field(default="", max_length=500)
    mode: str | None = None
    grades: list[str] = Field(default_factory=list, max_length=20)
    polymer_families: list[str] = Field(default_factory=list, max_length=10)
    properties: list[str] = Field(default_factory=list, max_length=20)
    condition_state: str | None = None


class AnswerRequest(RoutedQueryRequest):
    """Routed question whose answer is synthesized from the retrieval result."""

    fetch_mode_a_supplementary_context: bool = False
    verify_answer: bool | None = None
    conversation_history: list[ConversationTurnPayload] = Field(
        default_factory=list,
        max_length=20,
    )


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
    resolved_query: str | None = None
    verification_status: Literal["verified_pass", "verified_patched", "skipped", "fallback"] | None = None
    verification_patch_count: int = 0
    fallback_mode: str | None = None
    analogy_suggestions: list[dict[str, Any]] = Field(default_factory=list)


class ProjectListEntry(BaseModel):
    """Summary row for one in-scope experiment project."""

    project_id: str
    project_code: str
    scope_tag: str
    title: str
    polymer_family: str
    status: str
    run_count: int = 0
    notes: str | None = None


class ProjectListResponse(BaseModel):
    """Projects visible under ``caller_scope_filter``."""

    caller_scope_filter: str
    projects: list[ProjectListEntry] = Field(default_factory=list)


class ExperimentAdviseRequest(BaseModel):
    """Mode D request asking for the next experiment proposal."""

    query: QueryText
    caller_scope_filter: str = "public"
    include_literature: bool = True
    top_k: int = Field(default=5, ge=1, le=20)


class CatalogCapabilities(BaseModel):
    """Server feature flags exposed to catalog/portal consumers."""

    mcp_http_enabled: bool = True
    mcp_endpoint: str = "/mcp"
    openai_compat_enabled: bool = False
    auth_mode: Literal["none", "api_key"] = "none"


class CatalogCounts(BaseModel):
    """Scope-filtered headline counts for the knowledge base."""

    documents_ready: int = 0
    documents_total: int = 0
    grades_total: int = 0
    active_blocks: int = 0
    searchable_properties: int = 0
    open_reviews: int = 0
    outbox_pending: int = 0


class CatalogFamilySummary(BaseModel):
    """Per-polymer-family counts within the caller scope."""

    polymer_family: str
    document_count: int = 0
    grade_count: int = 0
    searchable_property_count: int = 0


class CatalogDocTypeSummary(BaseModel):
    """Latest-revision document count grouped by ``doc_type``."""

    doc_type: str
    document_count: int = 0


class CatalogPropertyVocabularyItem(BaseModel):
    """One authoritative property definition from ``PROPERTY_VOCABULARY``."""

    property_name_std: str
    category: str
    si_unit: str
    is_enum: bool = False
    enum_values: list[str] = Field(default_factory=list)


class CatalogOverviewResponse(BaseModel):
    """Scope-isolated catalog overview for discovery UIs and agents."""

    scope_tag: str
    profile: str = "v1"
    db_name: str | None = None
    collection_name: str = "polymer_knowledge_chunks"
    capabilities: CatalogCapabilities = Field(default_factory=CatalogCapabilities)
    counts: CatalogCounts = Field(default_factory=CatalogCounts)
    family_distribution: list[CatalogFamilySummary] = Field(default_factory=list)
    doc_type_distribution: list[CatalogDocTypeSummary] = Field(default_factory=list)
    polymer_families: list[str] = Field(default_factory=list)
    property_vocabulary: list[CatalogPropertyVocabularyItem] = Field(default_factory=list)


class CatalogDocumentItem(BaseModel):
    """One catalog document row with active block and searchable property counts."""

    doc_id: str
    file_name: str | None = None
    doc_type: str
    polymer_family: str
    manufacturer: str | None = None
    doc_revision: str
    is_latest_revision: bool
    parse_status: str
    scope_tag: str
    active_block_count: int = 0
    searchable_property_count: int = 0
    created_at: datetime | None = None


class CatalogDocumentsResponse(BaseModel):
    """Paginated list of scope-isolated catalog documents."""

    scope_tag: str
    total: int = 0
    limit: int = 20
    offset: int = 0
    items: list[CatalogDocumentItem] = Field(default_factory=list)


class CatalogGradeItem(BaseModel):
    """One grade visible through at least one in-scope document property."""

    grade_id: str
    canonical_grade: str
    polymer_family: str
    manufacturer: str | None = None
    base_grade_code: str | None = None
    color_variant_code: str | None = None
    document_count: int = 0
    searchable_property_count: int = 0


class CatalogGradesResponse(BaseModel):
    """Paginated list of scope-isolated catalog grades."""

    scope_tag: str
    total: int = 0
    limit: int = 20
    offset: int = 0
    items: list[CatalogGradeItem] = Field(default_factory=list)


class ImportIssuePayload(BaseModel):
    """One validation issue produced during experiment workbook import."""

    severity: str
    sheet: str | None = None
    run_code: str | None = None
    field: str | None = None
    message: str


class ProjectImportResponse(BaseModel):
    """Result payload for ``POST /api/v1/projects/import``."""

    project_code: str
    project_id: str
    scope_tag: str
    dry_run: bool
    valid: bool
    runs_imported: int = 0
    properties_imported: int = 0
    outcomes_imported: int = 0
    outbox_enqueued: int = 0
    issues: list[ImportIssuePayload] = Field(default_factory=list)
    sync_summary: dict[str, Any] | None = None
    warnings: list[str] = Field(default_factory=list)


class ReviewQueueItemPayload(BaseModel):
    """One scope-isolated row from ``review_queue`` joined with property metadata."""

    review_id: int
    prop_id: str | None = None
    block_id: str | None = None
    doc_id: str
    file_name: str | None = None
    scope_tag: str
    reason_code: str
    is_safe_deferral: bool = False
    status: str
    reviewer_note: str | None = None
    payload_json: Any = None
    created_at: datetime | None = None
    resolved_at: datetime | None = None
    grade_id: str | None = None
    canonical_grade: str | None = None
    property_name_std: str | None = None
    review_status: str | None = None
    trust_level: str | None = None
    raw_value_str: str | None = None
    raw_unit: str | None = None
    value_role: str | None = None
    condition_state: str | None = None
    test_standard_raw: str | None = None
    test_standard_family: str | None = None
    condition_temp_c: float | None = None
    condition_thickness_mm: float | None = None
    condition_frequency_hz: float | None = None
    condition_load_mpa: float | None = None
    condition_load_kg: float | None = None
    condition_direction: str | None = None
    conflict_group_id: str | None = None
    si_lower: float | None = None
    si_upper: float | None = None


class ReviewQueueResponse(BaseModel):
    """Paginated list of scope-isolated review-queue items."""

    scope_tag: str
    status: str
    total: int = 0
    limit: int = 20
    offset: int = 0
    items: list[ReviewQueueItemPayload] = Field(default_factory=list)


ClearableReviewField = Literal[
    "test_standard_raw",
    "condition_temp_c",
    "condition_thickness_mm",
    "condition_frequency_hz",
    "condition_load_mpa",
    "condition_load_kg",
    "condition_direction",
]


class AuthMeResponse(BaseModel):
    """Caller identity and effective role/scope capabilities for ``GET /api/v1/auth/me``."""

    authenticated: bool
    auth_mode: Literal["none", "api_key"]
    caller_id: str
    role: Literal["reader", "reviewer", "admin"]
    allowed_scopes: list[str] = Field(default_factory=list)
    auth_method: Literal["none", "api_key", "oidc"]
    can_write: bool
    can_admin: bool


class OidcBrowserConfigResponse(BaseModel):
    """Non-sensitive browser OIDC Authorization Code + PKCE (S256) configuration."""

    enabled: bool
    authorization_endpoint: str | None = None
    token_endpoint: str | None = None
    client_id: str | None = None
    scopes: list[str] = Field(default_factory=list)
    redirect_path: str = "/"
    pkce_method: Literal["S256"] = "S256"


class ReviewDecisionRequest(BaseModel):
    """Reviewer action body for ``POST /api/v1/review/{review_id}/decision``."""

    action: Literal["approve", "edit_approve", "reject", "dismiss"]
    caller_scope_filter: str = Field(default="public", max_length=100)
    raw_value_str: str | None = Field(default=None, max_length=256)
    raw_unit: str | None = Field(default=None, max_length=64)
    value_role: Literal["typical", "nominal", "min", "max", "unspecified"] | None = None
    condition_state: Literal["dry", "conditioned", "unspecified"] | None = None
    test_standard_raw: str | None = Field(default=None, max_length=128)
    condition_temp_c: float | None = Field(default=None, allow_inf_nan=False)
    condition_thickness_mm: float | None = Field(default=None, allow_inf_nan=False)
    condition_frequency_hz: float | None = Field(default=None, allow_inf_nan=False)
    condition_load_mpa: float | None = Field(default=None, allow_inf_nan=False)
    condition_load_kg: float | None = Field(default=None, allow_inf_nan=False)
    condition_direction: Literal["MD", "TD", "ISO", "IN_PLANE", "THROUGH_PLANE"] | None = None
    clear_fields: list[ClearableReviewField] = Field(default_factory=list)
    reviewer_note: str = Field(default="", max_length=2000)
    supersede_existing: list[str] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def _reject_clear_field_conflicts(self) -> ReviewDecisionRequest:
        for field_name in self.clear_fields:
            if getattr(self, field_name) is not None:
                raise ValueError(
                    f"field {field_name!r} cannot be both set and included in clear_fields"
                )
        return self


class ReviewDecisionResponse(BaseModel):
    """Outcome payload for ``POST /api/v1/review/{review_id}/decision``."""

    review_id: int
    action: str
    prop_id: str | None = None
    review_status: str
    trust_level: str | None = None
    conflict_group_id: str | None = None
    outbox_seq_ids: list[int] = Field(default_factory=list)
    rechecked_singleton_ids: list[str] = Field(default_factory=list)
    restored_auto_approved_ids: list[str] = Field(default_factory=list)
    demoted_pending_ids: list[str] = Field(default_factory=list)
    secondary_conflict_groups: list[dict[str, Any]] = Field(default_factory=list)


class ReviewBatchItemFailure(BaseModel):
    """Per-item failure detail for ``POST /api/v1/review-queue/batch-decide``."""

    review_id: int
    code: str
    detail: str


class ReviewBatchDecideRequest(BaseModel):
    """Batch reviewer action body for ``POST /api/v1/review-queue/batch-decide``."""

    review_ids: list[int] = Field(min_length=1, max_length=200)
    action: Literal["approve", "reject", "dismiss"]
    note: str | None = Field(default=None, max_length=2000)
    reviewer_id: str | None = Field(default=None, max_length=200)
    allow_v1_write: bool = False
    sync: bool = False

    @field_validator("review_ids")
    @classmethod
    def _validate_and_dedupe_review_ids(cls, value: list[int]) -> list[int]:
        deduped: list[int] = []
        seen: set[int] = set()
        for item in value:
            if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
                raise ValueError("review_ids entries must be positive integers")
            if item not in seen:
                seen.add(item)
                deduped.append(item)
        if not deduped:
            raise ValueError("review_ids must contain at least one positive integer")
        return deduped


class ReviewBatchDecideResponse(BaseModel):
    """Outcome payload for ``POST /api/v1/review-queue/batch-decide``.

    ``requested_count`` is the deduplicated count of requested ``review_ids``.
    """

    action: Literal["approve", "reject", "dismiss"]
    requested_count: int
    succeeded_ids: list[int] = Field(default_factory=list)
    skipped_ids: list[int] = Field(default_factory=list)
    failed: list[ReviewBatchItemFailure] = Field(default_factory=list)
    synced_docs: int = 0
    warnings: list[str] = Field(default_factory=list)


__all__ = [
    "AdjacentBlockContext",
    "AnswerCitationPayload",
    "AnswerRequest",
    "AnswerResponse",
    "AuthMeResponse",
    "CatalogCapabilities",
    "CatalogCounts",
    "CatalogDocTypeSummary",
    "CatalogDocumentItem",
    "CatalogDocumentsResponse",
    "CatalogFamilySummary",
    "CatalogGradeItem",
    "CatalogGradesResponse",
    "CatalogOverviewResponse",
    "CatalogPropertyVocabularyItem",
    "ClearableReviewField",
    "ConversationTurnPayload",
    "DocumentRevisionEntry",
    "DocumentRevisionsResponse",
    "EntityRelationSummary",
    "EvidenceItemPayload",
    "EvidenceSourceResponse",
    "ExperimentAdviseRequest",
    "ExperimentAdviseResult",
    "HealthResponse",
    "ImportIssuePayload",
    "LiteratureSearchRequest",
    "LiteratureSearchResponse",
    "MaterialEntityMatch",
    "OidcBrowserConfigResponse",
    "ProjectAnalysisSnapshot",
    "ProjectImportResponse",
    "ProjectListEntry",
    "ProjectListResponse",
    "ReadinessResponse",
    "ResolveEntityResponse",
    "ReviewBatchDecideRequest",
    "ReviewBatchDecideResponse",
    "ReviewBatchItemFailure",
    "ReviewDecisionRequest",
    "ReviewDecisionResponse",
    "ReviewQueueItemPayload",
    "ReviewQueueResponse",
    "RouteDecisionPayload",
    "RoutedQueryRequest",
    "RoutedQueryResponse",
]
