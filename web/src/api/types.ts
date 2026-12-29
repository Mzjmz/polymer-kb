/**
 * 1-to-1 TypeScript mirror of backend Pydantic schemas:
 * - src/polymer_kb/api/schemas.py
 * - src/polymer_kb/query/models.py
 */

export type PaletteId = "titanium-kapton" | "carbon-copper" | "dichroic-quartz";

export type TrustLevelName = "model_extracted" | "expert_verified";
export type DocTypeName = "TDS" | "PAPER" | "PATENT" | "LAB_EXPERIMENT" | "PROJECT_REPORT";
export type EntityMatchKind = "exact_canonical" | "approved_alias" | "exact_token";
export type RouteMode = "A" | "B" | "C";
export type VerificationStatus = "verified_pass" | "verified_patched" | "skipped" | "fallback";
export type EvidenceRole = "verified_property_card" | "literature_text" | "raw_table_context";
export type ExperimentId = "E0" | "E1" | "E2a" | "E2b" | "E3" | "E4a" | "E4b";
export type Comparator = "eq" | "gt" | "gte" | "lt" | "lte" | "between";
export type RangeMatchPolicy = "strict_guaranteed" | "overlap_candidate";
export type ValueRoleFilter = "typical_or_nominal" | "typical" | "nominal" | "min" | "max" | "any";
export type ConditionState = "dry" | "conditioned" | "unspecified";
export type MatchCertainty = "strict_guaranteed" | "possible_overlap";

export interface PropertyPredicate {
  property_name_std: string;
  comparator?: Comparator | null;
  value_si?: number | null;
  value_si_min?: number | null;
  value_si_max?: number | null;
  enum_value_std?: string | null;
  enum_values_std?: string[] | null;
  ul94_at_least?: boolean;
  thickness_envelope_max?: boolean;
  range_match_policy?: RangeMatchPolicy;
  allow_approximate?: boolean;
  value_role?: ValueRoleFilter;
  test_standard_family?: string | null;
  test_standard_raw?: string | null;
  specimen_code?: string | null;
  condition_state?: ConditionState | null;
  condition_temp_c?: number | null;
  condition_temp_tol_c?: number;
  condition_humidity_pct?: number | null;
  condition_humidity_tol_pct?: number;
  condition_load_mpa?: number | null;
  condition_load_tol_mpa?: number;
  condition_thickness_mm?: number | null;
  condition_thickness_tol_mm?: number;
  condition_frequency_hz?: number | null;
  condition_frequency_rel_tol?: number;
}

export interface MultiPropertyFilterQuery {
  grade?: string | null;
  grades?: string[] | null;
  polymer_family?: string | null;
  polymer_families?: string[] | null;
  manufacturer?: string | null;
  predicates: PropertyPredicate[];
  allow_cross_doc_join?: boolean;
  caller_scope_filter?: string;
  extra_scope_filters?: string[] | null;
  min_trust_level?: TrustLevelName | null;
  allow_partial_grade_comparison?: boolean;
  sort_by?: string | null;
  sort_direction?: "asc" | "desc";
  top_n?: number | null;
  compute_pareto?: boolean;
  enable_near_miss?: boolean;
}

export interface CellCitation {
  doc_id: string;
  block_id: string;
  evidence_quote: string | null;
  evidence_page: number | null;
  evidence_bbox: unknown;
  source_row_idx: number | null;
  source_col_idx: number | null;
  bound_col_header: string | null;
  bound_footnote_markers: unknown[];
}

export interface ConditionEcho {
  test_standard_raw: string | null;
  test_standard_family: string | null;
  specimen_code: string | null;
  condition_state: ConditionState | null;
  condition_temp_c: number | null;
  condition_humidity_pct: number | null;
  condition_load_mpa: number | null;
  condition_thickness_mm: number | null;
  condition_frequency_hz: number | null;
  condition_extra_json: Record<string, unknown>;
}

export interface GatedPropertyFact {
  prop_id: string;
  doc_id: string;
  doc_revision: string;
  block_id: string;
  grade_id: string;
  canonical_grade: string;
  polymer_family: string;
  manufacturer: string | null;
  property_category: string;
  property_name_std: string;
  property_name_raw: string | null;
  value_role: string;
  raw_value_str: string | null;
  raw_unit: string | null;
  value_relation: string;
  si_lower: number | null;
  si_lower_inclusive: boolean;
  si_upper: number | null;
  si_upper_inclusive: boolean;
  is_approximate: boolean;
  si_unit: string | null;
  enum_value_std: string | null;
  trust_level: string;
  review_status: string;
  scope_tag: string;
  match_certainty: MatchCertainty;
  predicate_idx: number;
  conditions: ConditionEcho;
  citation: CellCitation;
}

export interface ConditionBucketGroup {
  grade_id: string;
  canonical_grade: string;
  property_name_std: string;
  value_role_bucket: string;
  conditions: ConditionEcho;
  facts: GatedPropertyFact[];
  multi_source_values: boolean;
}

export interface NearMissGapItem {
  property_name_std: string;
  target_display?: string;
  actual_display?: string;
  met: boolean;
  delta_pct?: number | null;
  note?: string;
}

export interface NearMissCandidate {
  grade_id?: string;
  canonical_grade?: string;
  polymer_family?: string;
  manufacturer?: string | null;
  doc_id?: string | null;
  block_id?: string | null;
  satisfied_count?: number;
  matched_count?: number;
  total_predicates?: number;
  predicate_gaps?: string[];
  gaps?: NearMissGapItem[];
  [key: string]: unknown;
}

export interface GatedQueryResult {
  abstained: boolean;
  abstention_reason: string | null;
  allow_cross_doc_join: boolean;
  cross_document_synthesis_warning: boolean;
  multi_source_values: boolean;
  multi_condition_bucket_warning: boolean;
  rows: GatedPropertyFact[];
  allowed_block_ids: string[];
  buckets: ConditionBucketGroup[];
  near_miss_candidates?: NearMissCandidate[];
  pareto_grade_ids?: string[];
}

export interface EntityRelationSummary {
  relation_id: number;
  source_grade_id: string;
  target_grade_id: string;
  relation_type: string;
  doc_id: string | null;
  metadata_json: Record<string, unknown>;
  source_canonical_grade: string | null;
  target_canonical_grade: string | null;
}

export interface MaterialEntityMatch {
  grade_id: string;
  canonical_grade: string;
  polymer_family: string;
  manufacturer: string | null;
  base_grade_code: string | null;
  color_variant_code: string | null;
  match_kind: EntityMatchKind;
  matched_text: string;
  relations: EntityRelationSummary[];
}

export interface ResolveEntityResponse {
  query: string;
  polymer_family: string | null;
  manufacturer: string | null;
  matches: MaterialEntityMatch[];
}

export interface EvidenceItemPayload {
  chunk_id: string;
  chunk_kind: string;
  block_type: string;
  evidence_role: EvidenceRole | string;
  can_promote_numbers_as_verified_fact: boolean;
  doc_id: string;
  block_id: string;
  doc_type: string;
  polymer_family: string;
  canonical_grade: string;
  page_no: number;
  bbox_json: unknown;
  trust_level: string;
  scope_tag: string;
  header_context: string;
  body_text: string;
  footnote_text: string;
  retrieval_score: number;
  rerank_score: number | null;
  channels: string[];
}

export interface RouteDecisionPayload {
  mode: RouteMode | string;
  triggered_mode_a: boolean;
  trigger_reasons: string[];
  has_mechanism_intent: boolean;
  routing_enabled: boolean;
}

export interface RoutedQueryRequest {
  query: string;
  structured_query?: MultiPropertyFilterQuery | null;
  caller_scope_filter?: string;
  allow_cross_doc_join?: boolean;
  min_trust_level?: TrustLevelName | null;
  experiment_id?: ExperimentId | null;
  top_k?: number;
  include_property_cards?: boolean | null;
  enable_mode_a_routing?: boolean | null;
  fetch_mode_a_supplementary_context?: boolean;
}

export interface RoutedQueryResponse {
  query: string;
  route: RouteDecisionPayload;
  abstained: boolean;
  abstention_reason: string | null;
  experiment_id: string | null;
  gated_structured_facts: GatedQueryResult | null;
  supplementary_context: EvidenceItemPayload[];
  mechanism_context: EvidenceItemPayload[];
}

export interface AnswerCitationPayload {
  doc_id: string;
  block_id: string;
  page_no: number;
  evidence_role: string;
  verified: boolean;
  file_name: string | null;
}

export interface AnswerStageEvent {
  stage: "routing" | "retrieving" | "reranking" | "synthesizing" | "verifying" | string;
  label: string;
  detail?: Record<string, unknown>;
  elapsed_ms?: number;
}

export interface AnswerStructuredEvent {
  route: RouteDecisionPayload;
  gated_structured_facts: GatedQueryResult;
  structured_answer_text: string;
  citations: AnswerCitationPayload[];
  warnings: string[];
  elapsed_ms: number;
}

export interface EvidenceHighlightItem {
  doc_id: string;
  block_id: string;
  page_no: number;
  file_name?: string | null;
  evidence_role: string;
  excerpt: string;
}

export interface AnswerEvidenceEvent {
  highlights: EvidenceHighlightItem[];
  elapsed_ms: number;
}

export interface AnswerTokenEvent {
  delta: string;
  stage: string;
  elapsed_ms: number;
}

export interface AnswerRevisedEvent {
  answer_text: string;
  mechanism_answer_text?: string | null;
  verification_status?: VerificationStatus | null;
  verification_patch_count?: number;
}

export interface AnswerAbstainedEvent {
  answer_text: string;
  abstention_reason?: string | null;
  verification_status?: VerificationStatus | null;
}

export interface ConversationTurnPayload {
  query: string;
  answer_summary?: string;
  mode?: string | null;
  grades?: string[];
  polymer_families?: string[];
  properties?: string[];
  condition_state?: string | null;
}

export interface AnswerRequest extends RoutedQueryRequest {
  verify_answer?: boolean | null;
  conversation_history?: ConversationTurnPayload[];
}

export interface AnswerResponse {
  query: string;
  route: RouteDecisionPayload;
  abstained: boolean;
  abstention_reason: string | null;
  answer_text: string;
  structured_answer_text: string | null;
  mechanism_answer_text: string | null;
  citations: AnswerCitationPayload[];
  warnings: string[];
  query_response: RoutedQueryResponse;
  resolved_query?: string | null;
  verification_status?: VerificationStatus | null;
  verification_patch_count?: number;
}

export interface AdjacentBlockContext {
  relation: "prev" | "next";
  block_id: string;
  block_type: string;
  page_no: number;
  reading_order_idx: number;
  content_text: string | null;
  content_latex: string | null;
}

export interface EvidenceSourceResponse {
  found: boolean;
  reason: string | null;
  block_id: string;
  doc_id: string | null;
  doc_revision: string | null;
  is_latest_revision: boolean | null;
  doc_type: string | null;
  polymer_family: string | null;
  manufacturer: string | null;
  scope_tag: string | null;
  file_name: string | null;
  source_url: string | null;
  parser_fingerprint: string | null;
  parse_status: string | null;
  is_active_parse: boolean | null;
  page_no: number | null;
  page_span: unknown[];
  reading_order_idx?: number | null;
  block_type: string | null;
  section_path: string | null;
  bbox: unknown;
  content_text: string | null;
  content_html: string | null;
  content_latex: string | null;
  table_grid_json: unknown;
  linked_footnote_ids: unknown[];
  linked_footnote_text: string | null;
  is_cross_page_merged: boolean | null;
  merge_audit_json: unknown;
  property_fact: GatedPropertyFact | null;
  property_audit: Record<string, unknown> | null;
  adjacent_blocks?: AdjacentBlockContext[];
}

export interface DocumentRevisionEntry {
  doc_id: string;
  doc_revision: string;
  is_latest_revision: boolean;
  revision_group_key: string;
  sha256: string;
  doc_type: string;
  polymer_family: string;
  manufacturer: string | null;
  scope_tag: string;
  file_name: string | null;
  source_url: string | null;
  parser_fingerprint: string | null;
  parse_status: string;
  created_at: string;
  active_block_count: number;
  total_block_count: number;
  property_status_counts: Record<string, number>;
}

export interface DocumentRevisionsResponse {
  requested_doc_id: string;
  revision_group_key: string;
  latest_doc_id: string | null;
  total_revisions: number;
  revisions: DocumentRevisionEntry[];
}

export interface HealthResponse {
  status: "ok";
  service: string;
}

export interface ReadinessResponse {
  status: "ready" | "degraded";
  postgres_ok: boolean;
  index_ok: boolean;
  retrieval_backend: string;
  documents_ready: number;
  active_blocks: number;
  searchable_properties: number;
  outbox_pending: number;
  detail: string | null;
}

export interface CatalogCapabilities {
  mcp_http_enabled: boolean;
  mcp_endpoint: string;
  openai_compat_enabled: boolean;
  auth_mode: "none" | "api_key";
}

export interface CatalogCounts {
  documents_ready: number;
  documents_total: number;
  grades_total: number;
  active_blocks: number;
  searchable_properties: number;
  open_reviews: number;
  outbox_pending: number;
}

export interface CatalogFamilySummary {
  polymer_family: string;
  document_count: number;
  grade_count: number;
  searchable_property_count: number;
}

export interface CatalogDocTypeSummary {
  doc_type: string;
  document_count: number;
}

export interface CatalogPropertyVocabularyItem {
  property_name_std: string;
  category: string;
  si_unit: string;
  is_enum: boolean;
  enum_values: string[];
}

export interface CatalogOverviewResponse {
  scope_tag: string;
  profile: string;
  db_name: string | null;
  collection_name: string;
  capabilities: CatalogCapabilities;
  counts: CatalogCounts;
  family_distribution: CatalogFamilySummary[];
  doc_type_distribution: CatalogDocTypeSummary[];
  polymer_families: string[];
  property_vocabulary: CatalogPropertyVocabularyItem[];
}

export interface CatalogDocumentItem {
  doc_id: string;
  file_name: string | null;
  doc_type: string;
  polymer_family: string;
  manufacturer: string | null;
  doc_revision: string;
  is_latest_revision: boolean;
  parse_status: string;
  scope_tag: string;
  active_block_count: number;
  searchable_property_count: number;
  created_at: string | null;
}

export interface CatalogDocumentsResponse {
  scope_tag: string;
  total: number;
  limit: number;
  offset: number;
  items: CatalogDocumentItem[];
}

export interface CatalogGradeItem {
  grade_id: string;
  canonical_grade: string;
  polymer_family: string;
  manufacturer: string | null;
  base_grade_code: string | null;
  color_variant_code: string | null;
  document_count: number;
  searchable_property_count: number;
}

export interface CatalogGradesResponse {
  scope_tag: string;
  total: number;
  limit: number;
  offset: number;
  items: CatalogGradeItem[];
}

export type AuthTokenType = "api_key" | "bearer";
export type UserRole = "reader" | "reviewer" | "admin";

export interface AuthMeResponse {
  authenticated: boolean;
  auth_mode: "none" | "api_key";
  caller_id: string;
  role: UserRole;
  allowed_scopes: string[];
  auth_method: "none" | "api_key" | "oidc";
  can_write: boolean;
  can_admin: boolean;
}

export interface OidcBrowserConfigResponse {
  enabled: boolean;
  authorization_endpoint: string | null;
  token_endpoint: string | null;
  client_id: string | null;
  scopes: string[];
  redirect_path: string;
  pkce_method: "S256";
}

export interface ProjectCreateRequest {
  project_code: string;
  title: string;
  polymer_family: string;
  status?: "active" | "completed" | "archived";
  target_spec?: TargetSpecItem[];
  constraints?: Record<string, unknown>;
  notes?: string | null;
  allow_v1_write?: boolean;
}

export interface ProjectUpdateRequest {
  title?: string;
  polymer_family?: string;
  status?: "active" | "completed" | "archived";
  target_spec?: TargetSpecItem[];
  constraints?: Record<string, unknown>;
  notes?: string | null;
  allow_v1_write?: boolean;
}

export interface ProjectLifecycleResponse {
  project_id: string;
  project_code: string;
  scope_tag: string;
  title: string;
  polymer_family: string;
  status: "active" | "completed" | "archived";
  target_spec: TargetSpecItem[];
  constraints: Record<string, unknown>;
  notes: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface DocumentRetireResponse {
  doc_id: string;
  scope_tag: string;
  retired: boolean;
  already_retired?: boolean;
  blocks_deactivated: number;
  properties_superseded: number;
  reviews_dismissed: number;
  outbox_enqueued: number;
  synced_chunks: number;
  warnings: string[];
}

export interface StructuredError {
  kind:
    | "validation"
    | "unauthorized"
    | "forbidden"
    | "conflict"
    | "rate_limited"
    | "not_found"
    | "server"
    | "network"
    | "cancelled"
    | "degraded";
  status?: number;
  code?: string;
  requestId?: string | null;
  pageCount?: number | null;
  step: string;
  reason: string;
  impact: string;
  nextStep: string;
  retryable: boolean;
  needsCredentials?: boolean;
  rawDetail?: string;
}

export interface EvidenceTarget {
  blockId: string;
  propId?: string | null;
  sourceRowIdx?: number | null;
  sourceColIdx?: number | null;
  titleHint?: string | null;
}

export interface QaHistoryEntry {
  id: string;
  timestamp: string;
  query: string;
  verifyAnswer: boolean;
  experimentId: ExperimentId;
  topK: number;
  allowCrossDocJoin: boolean;
  mode: string;
  abstained: boolean;
  elapsedMs: number;
  requestId: string | null;
  response: AnswerResponse;
  highlights?: EvidenceHighlightItem[];
}

/* --------------------------------------------------------------------------
 * Answer Feedback & PDF Evidence Viewer (Wave 11.2)
 * -------------------------------------------------------------------------- */

export type FeedbackRating = "up" | "down" | "flag";

export interface AnswerFeedbackRequest {
  query: string;
  rating: FeedbackRating;
  caller_scope_filter?: string;
  request_id?: string | null;
  resolved_query?: string | null;
  route_mode?: string | null;
  category?: string | null;
  note?: string | null;
  answer_excerpt?: string | null;
  citations?: AnswerCitationPayload[];
  allow_v1_write?: boolean;
}

export interface AnswerFeedbackCreateResponse {
  feedback_id: number;
  created_at: string;
  scope_tag: string;
  rating: FeedbackRating;
  category?: string | null;
  request_id?: string | null;
}

export interface AnswerFeedbackItem {
  feedback_id: number;
  created_at: string;
  scope_tag: string;
  request_id?: string | null;
  query: string;
  resolved_query?: string | null;
  route_mode?: string | null;
  rating: FeedbackRating;
  category?: string | null;
  note?: string | null;
  answer_excerpt?: string | null;
  citations?: Array<Record<string, unknown>>;
  client_role?: string | null;
}

export interface AnswerFeedbackListResponse {
  scope_tag: string;
  total: number;
  limit: number;
  offset: number;
  items: AnswerFeedbackItem[];
}

export interface PdfPageImageResult {
  blobUrl: string;
  pageNo: number;
  pageCount: number;
  width: number;
  height: number;
  bboxSpace: string;
}

/* --------------------------------------------------------------------------
 * Workbench Contracts (Mode D, DoE, Clone Run, Import, Report Drafts, Review)
 * 1:1 mirror of:
 * - src/polymer_kb/experiments/models.py
 * - src/polymer_kb/experiments/clone_and_draft.py
 * - src/polymer_kb/api/schemas.py
 * - src/polymer_kb/api/wave6d.py
 * -------------------------------------------------------------------------- */

export interface ProjectListEntry {
  project_id: string;
  project_code: string;
  scope_tag: string;
  title: string;
  polymer_family: string;
  status: string;
  run_count: number;
  notes?: string | null;
}

export interface ProjectListResponse {
  caller_scope_filter: string;
  projects: ProjectListEntry[];
}

export interface TargetSpecItem {
  property_name_std: string;
  op: ">=" | "<=" | ">" | "<" | "==" | "range";
  target_value?: number | null;
  target_upper?: number | null;
  unit?: string | null;
  enum_value?: string | null;
  condition_state?: ConditionState;
  priority?: "must" | "should" | "nice";
  notes?: string | null;
}

export interface FormulationComponentInput {
  component_role: string;
  material_name: string;
  amount_value: number;
  amount_unit?: string;
  grade_ref?: string | null;
  lot_no?: string | null;
  notes?: string | null;
}

export interface ProcessParamInput {
  stage: string;
  param_name_std: string;
  raw_value_str: string;
  param_name_raw?: string | null;
  si_value?: number | null;
  si_unit?: string | null;
  raw_json?: Record<string, unknown>;
}

export interface TestResultInput {
  property_name_std: string;
  raw_value_str: string;
  raw_unit?: string | null;
  property_name_raw?: string | null;
  value_role?: "typical" | "nominal" | "min" | "max";
  condition_state?: ConditionState;
  test_standard_raw?: string | null;
  specimen_code?: string | null;
  condition_temp_c?: number | null;
  condition_humidity_pct?: number | null;
  condition_load_mpa?: number | null;
  condition_thickness_mm?: number | null;
  condition_frequency_hz?: number | null;
}

export interface OutcomeNoteInput {
  outcome_type?: string;
  severity?: "info" | "warning" | "blocker";
  failure_category?: string | null;
  summary_text: string;
}

export interface RunPropertySummary {
  prop_id: string;
  property_name_std: string;
  raw_value_str: string | null;
  raw_unit: string | null;
  si_lower: number | null;
  si_upper: number | null;
  si_unit: string | null;
  enum_value_std: string | null;
  value_role?: string | null;
  condition_state: string;
  test_standard_raw: string | null;
  specimen_code?: string | null;
  condition_temp_c?: number | null;
  condition_humidity_pct?: number | null;
  condition_load_mpa?: number | null;
  condition_thickness_mm?: number | null;
  condition_frequency_hz?: number | null;
}

export interface RunSummary {
  run_id: string;
  run_code: string;
  parent_run_code: string | null;
  run_date: string | null;
  operator: string | null;
  hypothesis_text: string | null;
  overall_status: string;
  changed_variables: string[];
  formulation: FormulationComponentInput[];
  process_params: ProcessParamInput[];
  properties: RunPropertySummary[];
  outcomes: OutcomeNoteInput[];
}

export interface TargetGapItem {
  property_name_std: string;
  op: string;
  target_display: string;
  priority: string;
  best_run_code: string | null;
  best_value_display: string | null;
  met: boolean;
  condition_mismatch: boolean;
  gap_value: number | null;
  gap_unit: string | null;
  status_note: string;
}

export interface RunDelta {
  parent_run_code: string;
  child_run_code: string;
  formulation_changes: string[];
  process_changes: string[];
  property_changes: string[];
  child_status: string;
}

export interface RedlineItem {
  run_code: string;
  severity: string;
  failure_category: string | null;
  summary_text: string;
  formulation_hint: string;
  process_hint: string;
}

export interface ProjectAnalysisSnapshot {
  project_id: string;
  project_code: string;
  scope_tag: string;
  title: string;
  polymer_family: string;
  status: string;
  target_spec: TargetSpecItem[];
  constraints: Record<string, unknown>;
  run_count: number;
  runs: RunSummary[];
  target_gaps: TargetGapItem[];
  lineage_deltas: RunDelta[];
  redlines: RedlineItem[];
  joint_feasible: boolean;
  joint_best_run_code: string | null;
  joint_must_met_count: number;
  joint_must_total: number;
  joint_summary: string;
}

export interface DoeFactorSummary {
  factor_key: string;
  factor_kind: "formulation" | "process";
  label: string;
  unit: string;
  observed_min: number;
  observed_max: number;
  best_run_value: number | null;
  sensitivity_by_target: Record<string, number>;
  effect_direction: string;
}

export interface DoeCandidateRun {
  candidate_code: string;
  strategy: string;
  factor_settings: Record<string, number>;
  formulation_wt_pct: Record<string, number>;
  process_settings: Record<string, number>;
  desirability_score: number;
  rationale: string;
  avoids_blockers: boolean;
  wt_sum_ok: boolean;
}

export type DoeMethodName =
  | "orthogonal_l4"
  | "orthogonal_l8"
  | "orthogonal_l9"
  | "rsm_ccd"
  | "steepest_ascent"
  | "insufficient_data";

export interface DoeRecommendation {
  method: DoeMethodName;
  confidence: "low" | "medium" | "high";
  n_runs_used: number;
  active_factors: DoeFactorSummary[];
  candidates: DoeCandidateRun[];
  notes: string[];
  surrogate_model: string;
  loocv_r2: number | null;
  loocv_rmse: number | null;
  uncertainty_tier: "low" | "medium" | "high" | null;
  ul94_modeling: string | null;
}

export interface ProposalGuardrailWarning {
  code: string;
  severity: "warning" | "blocker";
  message: string;
}

export interface ExternalLiteratureRef {
  doc_id: string;
  block_id: string;
  page_no: number;
  file_name: string | null;
  excerpt: string;
}

export interface ExperimentAdviseRequest {
  query: string;
  caller_scope_filter?: string;
  include_literature?: boolean;
  top_k?: number;
}

export interface ExperimentAdviseResult {
  project_code: string;
  query: string;
  mode: "D";
  abstained: boolean;
  abstention_reason: string | null;
  proposal_text: string;
  snapshot: ProjectAnalysisSnapshot;
  literature_refs: ExternalLiteratureRef[];
  guardrail_warnings: ProposalGuardrailWarning[];
  doe_recommendation: DoeRecommendation | null;
  blocked_by_guardrail: boolean;
  self_repair_attempted: boolean;
  self_repair_succeeded: boolean;
}

export interface ProposalRevisedEvent {
  proposal_text: string;
  blocked_by_guardrail: boolean;
  self_repair_attempted: boolean;
  self_repair_succeeded: boolean;
  guardrail_warnings: ProposalGuardrailWarning[];
  elapsed_ms?: number;
}

export interface AdviseStageEvent {
  stage: string;
  label: string;
  elapsed_ms?: number;
}

export interface AdviseSnapshotEvent {
  snapshot: ProjectAnalysisSnapshot;
  doe_recommendation: DoeRecommendation;
  elapsed_ms?: number;
}

export interface AdviseLiteratureEvent {
  literature_refs: ExternalLiteratureRef[];
  elapsed_ms?: number;
}

export interface AdviseTokenEvent {
  delta: string;
  elapsed_ms?: number;
}

export type RunOverallStatus =
  | "passed"
  | "partial"
  | "failed"
  | "aborted"
  | "pending_test"
  | "completed";

export interface CloneRunRequest {
  parent_run_code: string;
  new_run_code: string;
  run_date?: string | null;
  operator?: string | null;
  hypothesis_text?: string | null;
  overall_status?: RunOverallStatus;
  formulation?: FormulationComponentInput[];
  process_params?: ProcessParamInput[];
  test_results?: TestResultInput[];
  outcomes?: OutcomeNoteInput[];
  dry_run?: boolean;
  enqueue_outbox?: boolean;
  sync?: boolean;
  allow_v1_write?: boolean;
  allow_overwrite?: boolean;
}

export interface ValidationIssue {
  severity: "error" | "warning";
  run_code?: string | null;
  field: string;
  message: string;
}

export interface CloneRunResponse {
  project_code: string;
  parent_run_code: string | null;
  new_run_code: string;
  scope_tag: string;
  dry_run: boolean;
  valid: boolean;
  wt_sum: number | null;
  changed_variables: string[];
  runs_imported: number;
  properties_imported: number;
  outcomes_imported: number;
  outbox_enqueued: number;
  issues: ValidationIssue[];
  warnings: string[];
  sync_summary: Record<string, unknown> | null;
}

export interface ExperimentRunInput {
  run_code: string;
  parent_run_code?: string | null;
  run_date?: string | null;
  operator?: string | null;
  hypothesis_text?: string | null;
  overall_status?: string;
  changed_variables?: string[];
  formulation?: FormulationComponentInput[];
  process_params?: ProcessParamInput[];
  test_results?: TestResultInput[];
  outcomes?: OutcomeNoteInput[];
}

export interface ReportDraftExtractResponse {
  review_id: number;
  doc_id: string;
  project_code: string;
  scope_tag: string;
  source_name: string;
  review_status: string;
  reason_code: string;
  extractor_mode: "llm" | "heuristic";
  draft: ExperimentRunInput;
  valid: boolean;
  issues: ValidationIssue[];
  warnings: string[];
  raw_excerpt: string;
}

export interface ConfirmDraftRequest {
  draft?: ExperimentRunInput | null;
  reviewer_note?: string;
  enqueue_outbox?: boolean;
  sync?: boolean;
  allow_v1_write?: boolean;
  allow_overwrite?: boolean;
}

export interface ImportIssuePayload {
  severity: string;
  sheet: string | null;
  run_code: string | null;
  field: string | null;
  message: string;
}

export interface ProjectImportResponse {
  project_code: string;
  project_id: string;
  scope_tag: string;
  dry_run: boolean;
  valid: boolean;
  runs_imported: number;
  properties_imported: number;
  outcomes_imported: number;
  outbox_enqueued: number;
  issues: ImportIssuePayload[];
  sync_summary: Record<string, unknown> | null;
  warnings: string[];
}

export interface ReviewQueueItemPayload {
  review_id: number;
  prop_id: string | null;
  block_id: string | null;
  doc_id: string;
  file_name: string | null;
  scope_tag: string;
  reason_code: string;
  blocked_high_risk_reason?: string | null;
  is_safe_deferral: boolean;
  status: string;
  reviewer_note: string | null;
  payload_json: unknown;
  created_at: string | null;
  resolved_at: string | null;
  grade_id: string | null;
  canonical_grade: string | null;
  property_name_std: string | null;
  review_status: string | null;
  trust_level: string | null;
  raw_value_str: string | null;
  raw_unit: string | null;
  value_role: string | null;
  condition_state: string | null;
  test_standard_raw?: string | null;
  test_standard_family?: string | null;
  condition_temp_c?: number | null;
  condition_thickness_mm?: number | null;
  condition_frequency_hz?: number | null;
  condition_load_mpa?: number | null;
  condition_load_kg?: number | null;
  condition_direction?: string | null;
  conflict_group_id: string | null;
  si_lower: number | null;
  si_upper: number | null;
}

export interface ReviewQueueResponse {
  scope_tag: string;
  status: string;
  total: number;
  limit: number;
  offset: number;
  items: ReviewQueueItemPayload[];
}

export interface ReviewDecisionRequest {
  action: "approve" | "edit_approve" | "reject" | "dismiss";
  caller_scope_filter?: string;
  raw_value_str?: string | null;
  raw_unit?: string | null;
  value_role?: "typical" | "nominal" | "min" | "max" | "unspecified" | null;
  condition_state?: ConditionState | null;
  test_standard_raw?: string | null;
  condition_temp_c?: number | null;
  condition_thickness_mm?: number | null;
  condition_frequency_hz?: number | null;
  condition_load_mpa?: number | null;
  condition_load_kg?: number | null;
  condition_direction?: "MD" | "TD" | "ISO" | "IN_PLANE" | "THROUGH_PLANE" | null;
  clear_fields?: string[];
  reviewer_note?: string;
  supersede_existing?: string[];
}

export interface ReviewDecisionResponse {
  review_id: number;
  action: string;
  prop_id: string | null;
  review_status: string;
  trust_level: string | null;
  conflict_group_id: string | null;
  outbox_seq_ids: number[];
  rechecked_singleton_ids: string[];
  restored_auto_approved_ids: string[];
  demoted_pending_ids: string[];
  secondary_conflict_groups: Array<Record<string, unknown>>;
}

export interface ReviewBatchItemFailure {
  review_id: number;
  code: string;
  detail: string;
}

export interface ReviewBatchDecideRequest {
  review_ids: number[];
  action: "approve" | "reject" | "dismiss";
  note?: string | null;
  reviewer_id?: string | null;
  allow_v1_write?: boolean;
  sync?: boolean;
}

export interface ReviewBatchDecideResponse {
  action: "approve" | "reject" | "dismiss";
  requested_count: number;
  succeeded_ids: number[];
  skipped_ids: number[];
  failed: ReviewBatchItemFailure[];
  synced_docs: number;
  warnings: string[];
}

/* --------------------------------------------------------------------------
 * Wave 12.2 Contracts: Online PDF Upload Jobs & Wet-Lab Run PATCH
 * -------------------------------------------------------------------------- */

export type DocumentUploadDocType = "TDS" | "PAPER" | "PATENT" | "PROJECT_REPORT";

export type DocumentUploadJobStatusValue =
  | "queued"
  | "parsing"
  | "ingesting"
  | "syncing"
  | "completed"
  | "failed";

export interface DocumentUploadJobStatus {
  job_id: string;
  status: DocumentUploadJobStatusValue;
  file_name: string;
  doc_type: DocumentUploadDocType | string;
  polymer_family: string;
  scope_tag: string;
  parser_backend: "mineru" | "pypdf_fallback" | null;
  doc_id: string | null;
  blocks_count: number;
  properties_count: number;
  outbox_enqueued: number;
  synced_chunks: number;
  warnings: string[];
  error: string | null;
  created_at: string;
  updated_at: string;
}

export interface DocumentUploadJobListResponse {
  scope_tag: string;
  jobs: DocumentUploadJobStatus[];
}

export interface PatchRunResultsRequest {
  overall_status?: RunOverallStatus | null;
  summary_notes?: string | null;
  test_results: TestResultInput[];
  replace_test_results?: boolean;
  outcomes: OutcomeNoteInput[];
  dry_run?: boolean;
  sync?: boolean;
  enqueue_outbox?: boolean;
  allow_v1_write?: boolean;
}

export interface PatchRunResultsResponse {
  valid: boolean;
  dry_run: boolean;
  project_code: string;
  run_code: string;
  scope_tag: string;
  overall_status: string | null;
  updated_properties: number;
  inserted_properties: number;
  inserted_outcomes: number;
  changed_fields: string[];
  outbox_enqueued: number;
  errors: string[];
  warnings: string[];
  sync_summary: Record<string, unknown> | null;
}
