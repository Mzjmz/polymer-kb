import { readFileSync } from "node:fs";
import { expect, test } from "@playwright/test";

// Minimal 1x1 PNG buffer for PDF page-image route interception
const TINY_PNG_BASE64 =
  "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==";
const TINY_PNG = Buffer.from(TINY_PNG_BASE64, "base64");

const READY_PAYLOAD = {
  status: "ready",
  postgres_ok: true,
  index_ok: true,
  retrieval_backend: "milvus",
  documents_ready: 108,
  active_blocks: 19500,
  searchable_properties: 410,
  outbox_pending: 0,
  detail: null,
};

const FAMILIES_34 = [
  "PA66", "PC", "EPOXY", "MULTI", "PA6", "PLA", "PEEK", "TPU", "PU", "PSU", "PBAT", "PET",
  "PE", "PP", "PI", "PDMS", "PVDF", "PPA", "PPS", "LCP", "PEI", "ABS", "POM", "PBT",
  "PA12", "PA11", "PA46", "PA612", "PA9T", "PA10T", "PES", "PPSU", "PMMA", "PTFE",
];

const VOCAB_33 = [
  { property_name_std: "density", category: "Physical", si_unit: "g/cm3", is_enum: false, enum_values: [] },
  { property_name_std: "water_absorption_24h", category: "Physical", si_unit: "%", is_enum: false, enum_values: [] },
  { property_name_std: "mold_shrinkage", category: "Processing", si_unit: "%", is_enum: false, enum_values: [] },
  { property_name_std: "melt_flow_rate", category: "Processing", si_unit: "g/10min", is_enum: false, enum_values: [] },
  { property_name_std: "tensile_strength", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
  { property_name_std: "tensile_modulus", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
  { property_name_std: "elongation_at_break", category: "Mechanical", si_unit: "%", is_enum: false, enum_values: [] },
  { property_name_std: "flexural_strength", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
  { property_name_std: "flexural_modulus", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
  { property_name_std: "flexural_strain", category: "Mechanical", si_unit: "%", is_enum: false, enum_values: [] },
  { property_name_std: "compressive_strength", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
  { property_name_std: "notched_impact_kj_m2", category: "Mechanical", si_unit: "kJ/m2", is_enum: false, enum_values: [] },
  { property_name_std: "notched_impact_j_m", category: "Mechanical", si_unit: "J/m", is_enum: false, enum_values: [] },
  { property_name_std: "hdt", category: "Thermal", si_unit: "degC", is_enum: false, enum_values: [] },
  { property_name_std: "vicat_softening_temp", category: "Thermal", si_unit: "degC", is_enum: false, enum_values: [] },
  { property_name_std: "glass_transition_temp", category: "Thermal", si_unit: "degC", is_enum: false, enum_values: [] },
  { property_name_std: "melting_temp", category: "Thermal", si_unit: "degC", is_enum: false, enum_values: [] },
  { property_name_std: "cte", category: "Thermal", si_unit: "ppm/K", is_enum: false, enum_values: [] },
  { property_name_std: "volume_resistivity", category: "Electrical", si_unit: "Ohm*cm", is_enum: false, enum_values: [] },
  { property_name_std: "dielectric_constant", category: "Electrical", si_unit: "dimensionless", is_enum: false, enum_values: [] },
  { property_name_std: "dissipation_factor", category: "Electrical", si_unit: "1", is_enum: false, enum_values: [] },
  { property_name_std: "comparative_tracking_index", category: "Electrical", si_unit: "V", is_enum: false, enum_values: [] },
  { property_name_std: "limiting_oxygen_index", category: "Flame", si_unit: "%", is_enum: false, enum_values: [] },
  { property_name_std: "glow_wire_ignition_temp", category: "Flame", si_unit: "degC", is_enum: false, enum_values: [] },
  { property_name_std: "glow_wire_flammability_index", category: "Flame", si_unit: "degC", is_enum: false, enum_values: [] },
  {
    property_name_std: "ul94_rating",
    category: "Flame",
    si_unit: "enum",
    is_enum: true,
    enum_values: ["V-0", "V-1", "V-2", "HB", "5VA", "5VB"],
  },
  { property_name_std: "unnotched_impact_kj_m2", category: "Mechanical", si_unit: "kJ/m2", is_enum: false, enum_values: [] },
  { property_name_std: "unnotched_impact_j_m", category: "Mechanical", si_unit: "J/m", is_enum: false, enum_values: [] },
  { property_name_std: "shore_hardness_d", category: "Mechanical", si_unit: "Shore D", is_enum: false, enum_values: [] },
  { property_name_std: "shore_hardness_a", category: "Mechanical", si_unit: "Shore A", is_enum: false, enum_values: [] },
  { property_name_std: "surface_resistivity", category: "Electrical", si_unit: "Ohm/sq", is_enum: false, enum_values: [] },
  { property_name_std: "dielectric_strength", category: "Electrical", si_unit: "kV/mm", is_enum: false, enum_values: [] },
  { property_name_std: "thermal_conductivity", category: "Thermal", si_unit: "W/(m*K)", is_enum: false, enum_values: [] },
];

const OVERVIEW_PAYLOAD = {
  scope_tag: "public",
  profile: "v3",
  db_name: "polymer_kb",
  collection_name: "polymer_knowledge_chunks",
  capabilities: {
    mcp_http_enabled: true,
    mcp_endpoint: "/mcp",
    openai_compat_enabled: false,
    auth_mode: "none",
  },
  counts: {
    documents_ready: 108,
    documents_total: 110,
    grades_total: 210,
    active_blocks: 19500,
    searchable_properties: 410,
    open_reviews: 2,
    outbox_pending: 0,
  },
  family_distribution: [
    { polymer_family: "PA66", document_count: 24, grade_count: 42, searchable_property_count: 112 },
    { polymer_family: "PEEK", document_count: 8, grade_count: 12, searchable_property_count: 48 },
    { polymer_family: "PPS", document_count: 5, grade_count: 7, searchable_property_count: 26 },
  ],
  doc_type_distribution: [
    { doc_type: "TDS", document_count: 8 },
    { doc_type: "PAPER", document_count: 100 },
  ],
  polymer_families: FAMILIES_34,
  property_vocabulary: VOCAB_33,
};

function makeFact(overrides: Record<string, unknown> = {}) {
  return {
    prop_id: "prop_e2e_1",
    doc_id: "doc_tds_pa66",
    doc_revision: "rev1",
    block_id: "blk_tds_1",
    grade_id: "g_70g33l",
    canonical_grade: "Zytel 70G33L",
    polymer_family: "PA66",
    manufacturer: "DuPont",
    property_category: "Mechanical",
    property_name_std: "tensile_strength",
    property_name_raw: "Tensile Strength",
    value_role: "typical",
    raw_value_str: "200",
    raw_unit: "MPa",
    value_relation: "exact",
    si_lower: 200,
    si_lower_inclusive: true,
    si_upper: 200,
    si_upper_inclusive: true,
    is_approximate: false,
    si_unit: "MPa",
    enum_value_std: null,
    trust_level: "expert_verified",
    review_status: "approved",
    scope_tag: "public",
    match_certainty: "strict_guaranteed",
    predicate_idx: 0,
    conditions: {
      test_standard_raw: "ISO 527-2",
      test_standard_family: "ISO 527",
      specimen_code: null,
      condition_state: "dry",
      condition_temp_c: 23,
      condition_humidity_pct: null,
      condition_load_mpa: null,
      condition_thickness_mm: null,
      condition_frequency_hz: null,
      condition_extra_json: {},
    },
    citation: {
      doc_id: "doc_tds_pa66",
      block_id: "blk_tds_1",
      evidence_quote: "200 MPa",
      evidence_page: 2,
      evidence_bbox: [{ page: 2, coords: [100, 200, 500, 350], page_size: [595, 842] }],
      source_row_idx: 1,
      source_col_idx: 1,
      bound_col_header: "Dry",
      bound_footnote_markers: [],
    },
    ...overrides,
  };
}

const PROJECT_LIST_PAYLOAD = {
  caller_scope_filter: "public",
  projects: [
    {
      project_id: "prj_001",
      project_code: "epoxy_fr",
      scope_tag: "project:epoxy_fr",
      title: "无卤阻燃环氧复材研发",
      polymer_family: "EPOXY",
      status: "active",
      run_count: 2,
    },
  ],
};

const SNAPSHOT_PAYLOAD = {
  project_id: "prj_001",
  project_code: "epoxy_fr",
  scope_tag: "project:epoxy_fr",
  title: "无卤阻燃环氧复材研发",
  polymer_family: "EPOXY",
  status: "active",
  target_spec: [],
  constraints: {},
  run_count: 2,
  runs: [
    {
      run_id: "run_01",
      run_code: "R01",
      parent_run_code: null,
      run_date: "2026-05-01",
      operator: "张工",
      hypothesis_text: "基线配方",
      overall_status: "partial",
      changed_variables: [],
      formulation: [
        { component_role: "matrix", material_name: "E-51 Epoxy", amount_value: 75, amount_unit: "wt%" },
        { component_role: "flame_retardant", material_name: "DOPO-HQ", amount_value: 15, amount_unit: "wt%" },
        { component_role: "curing_agent", material_name: "DDS", amount_value: 10, amount_unit: "wt%" },
      ],
      process_params: [
        { stage: "curing", param_name_std: "cure_temp_c", raw_value_str: "180", si_value: 180, si_unit: "degC" },
      ],
      properties: [],
      outcomes: [],
    },
    {
      run_id: "run_02",
      run_code: "R02",
      parent_run_code: "R01",
      run_date: "2026-05-10",
      operator: "李工",
      hypothesis_text: "待实测配方",
      overall_status: "pending_test",
      changed_variables: ["DOPO-HQ"],
      formulation: [
        { component_role: "matrix", material_name: "E-51 Epoxy", amount_value: 74, amount_unit: "wt%" },
        { component_role: "flame_retardant", material_name: "DOPO-HQ", amount_value: 16, amount_unit: "wt%" },
        { component_role: "curing_agent", material_name: "DDS", amount_value: 10, amount_unit: "wt%" },
      ],
      process_params: [
        { stage: "curing", param_name_std: "cure_temp_c", raw_value_str: "182", si_value: 182, si_unit: "degC" },
      ],
      properties: [],
      outcomes: [],
    },
  ],
  target_gaps: [],
  lineage_deltas: [],
  redlines: [],
  joint_feasible: false,
  joint_best_run_code: "R01",
  joint_must_met_count: 1,
  joint_must_total: 2,
  joint_summary: "1/2 must targets met",
};

const DOE_PAYLOAD = {
  method: "rsm_ccd",
  confidence: "medium",
  n_runs_used: 2,
  active_factors: [],
  candidates: [],
  notes: [],
  surrogate_model: "gp_matern52_scheffe",
  loocv_r2: 0.85,
  loocv_rmse: 1.9,
  uncertainty_tier: "medium",
  ul94_modeling: "ordinal_logistic",
};

async function installApiMocks(page: import("@playwright/test").Page) {
  let jobPollCount = 0;

  await page.route("**/readyz", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(READY_PAYLOAD) }),
  );

  await page.route("**/api/v1/catalog/overview**", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(OVERVIEW_PAYLOAD) }),
  );

  await page.route("**/api/v1/catalog/documents**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        scope_tag: "public",
        total: 1,
        limit: 20,
        offset: 0,
        items: [
          {
            doc_id: "doc_tds_pa66",
            file_name: "Zytel_70G33L_TDS.pdf",
            doc_type: "TDS",
            polymer_family: "PA66",
            manufacturer: "DuPont",
            doc_revision: "rev1",
            is_latest_revision: true,
            parse_status: "ready_for_index",
            scope_tag: "public",
            active_block_count: 42,
            searchable_property_count: 16,
            created_at: "2026-12-01T08:00:00Z",
          },
        ],
      }),
    }),
  );

  await page.route("**/api/v1/answer/stream", (route) => {
    const donePayload = {
      query: "Zytel 70G33L 阻燃机理",
      route: {
        mode: "C",
        triggered_mode_a: true,
        trigger_reasons: ["exact_grade_lookup", "mechanism_intent"],
        has_mechanism_intent: true,
        routing_enabled: true,
      },
      abstained: false,
      abstention_reason: null,
      answer_text: "修订后的最终回答：磷氮协效促进成炭 [doc_tds_pa66|blk_tds_1|p.2]。",
      structured_answer_text: "命中 Zytel 70G33L 干态拉伸强度 200 MPa。",
      mechanism_answer_text: "修订后的最终回答：磷氮协效促进成炭 [doc_tds_pa66|blk_tds_1|p.2]。",
      citations: [
        {
          doc_id: "doc_tds_pa66",
          block_id: "blk_tds_1",
          page_no: 2,
          evidence_role: "verified_property_card",
          verified: true,
          file_name: "Zytel_70G33L_TDS.pdf",
        },
      ],
      warnings: [],
      verification_status: "verified_patched",
      verification_patch_count: 1,
      query_response: {
        query: "Zytel 70G33L 阻燃机理",
        route: {
          mode: "C",
          triggered_mode_a: true,
          trigger_reasons: [],
          has_mechanism_intent: true,
          routing_enabled: true,
        },
        abstained: false,
        abstention_reason: null,
        experiment_id: "E4b",
        gated_structured_facts: {
          abstained: false,
          abstention_reason: null,
          allow_cross_doc_join: false,
          cross_document_synthesis_warning: false,
          multi_source_values: false,
          multi_condition_bucket_warning: false,
          allowed_block_ids: ["blk_tds_1"],
          buckets: [],
          rows: [makeFact()],
        },
        supplementary_context: [],
        mechanism_context: [],
      },
    };
    const sseBody = [
      `event: stage\ndata: ${JSON.stringify({ stage: "verifying", label: "二阶段核验中", elapsed_ms: 80 })}\n\n`,
      `event: token\ndata: ${JSON.stringify({ delta: "流式初稿文本", stage: "synthesizing", elapsed_ms: 100 })}\n\n`,
      `event: answer_revised\ndata: ${JSON.stringify({
        answer_text: donePayload.answer_text,
        mechanism_answer_text: donePayload.mechanism_answer_text,
        verification_status: "verified_patched",
        verification_patch_count: 1,
      })}\n\n`,
      `event: done\ndata: ${JSON.stringify(donePayload)}\n\n`,
    ].join("");
    return route.fulfill({
      status: 200,
      headers: { "Content-Type": "text/event-stream; charset=utf-8", "X-Request-ID": "req_e2e_qa" },
      body: sseBody,
    });
  });

  await page.route("**/api/v1/evidence/blk_tds_1**", (route) => {
    const url = route.request().url();
    if (url.includes("/page-image")) {
      return route.fulfill({
        status: 200,
        contentType: "image/png",
        headers: {
          "X-PDF-Page-No": "2",
          "X-PDF-Page-Count": "4",
          "X-PDF-Page-Width": "595",
          "X-PDF-Page-Height": "842",
          "X-PDF-BBox-Space": "normalized_1000",
        },
        body: TINY_PNG,
      });
    }
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        found: true,
        reason: null,
        block_id: "blk_tds_1",
        doc_id: "doc_tds_pa66",
        doc_revision: "rev1",
        is_latest_revision: true,
        doc_type: "TDS",
        polymer_family: "PA66",
        manufacturer: "DuPont",
        scope_tag: "public",
        file_name: "Zytel_70G33L_TDS.pdf",
        source_url: null,
        parser_fingerprint: "mineru_v4",
        parse_status: "ready_for_index",
        is_active_parse: true,
        page_no: 2,
        page_span: [2],
        block_type: "table",
        section_path: "Mechanical Properties",
        bbox: [{ page: 2, coords: [100, 200, 500, 350], page_size: [595, 842] }],
        content_text: "Tensile Strength Dry 200 MPa",
        content_html: null,
        content_latex: null,
        table_grid_json: null,
        linked_footnote_ids: [],
        linked_footnote_text: null,
        is_cross_page_merged: false,
        merge_audit_json: null,
        property_fact: null,
        property_audit: null,
      }),
    });
  });

  await page.route("**/api/v1/query/properties", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        abstained: false,
        abstention_reason: null,
        allow_cross_doc_join: false,
        cross_document_synthesis_warning: false,
        multi_source_values: false,
        multi_condition_bucket_warning: false,
        allowed_block_ids: ["blk_tds_1"],
        buckets: [],
        rows: [
          makeFact(),
          makeFact({
            prop_id: "prop_e2e_2",
            property_name_std: "melt_flow_rate",
            raw_value_str: "18",
            raw_unit: "g/10min",
            si_lower: 18,
            si_upper: 18,
            si_unit: "g/10min",
          }),
        ],
      }),
    }),
  );

  await page.route("**/api/v1/documents/jobs**", (route) => {
    const url = route.request().url();
    if (url.includes("job_e2e_1")) {
      jobPollCount += 1;
      const completed = jobPollCount >= 1;
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          job_id: "job_e2e_1",
          status: completed ? "completed" : "parsing",
          file_name: "peek_tds.pdf",
          doc_type: "TDS",
          polymer_family: "PEEK",
          scope_tag: "public",
          parser_backend: "pypdf_fallback",
          doc_id: completed ? "doc_peek_e2e" : null,
          blocks_count: completed ? 18 : 0,
          properties_count: completed ? 6 : 0,
          outbox_enqueued: completed ? 1 : 0,
          synced_chunks: completed ? 18 : 0,
          warnings: ["MinerU 服务未启动，已回退 pypdf_fallback"],
          error: null,
          created_at: "2026-12-25T01:00:00Z",
          updated_at: "2026-12-25T01:00:03Z",
        }),
      });
    }
    return route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ scope_tag: "public", jobs: [] }),
    });
  });

  await page.route("**/api/v1/documents/upload", (route) =>
    route.fulfill({
      status: 202,
      contentType: "application/json",
      body: JSON.stringify({
        job_id: "job_e2e_1",
        status: "queued",
        file_name: "peek_tds.pdf",
        doc_type: "TDS",
        polymer_family: "PEEK",
        scope_tag: "public",
        parser_backend: null,
        doc_id: null,
        blocks_count: 0,
        properties_count: 0,
        outbox_enqueued: 0,
        synced_chunks: 0,
        warnings: [],
        error: null,
        created_at: "2026-12-25T01:00:00Z",
        updated_at: "2026-12-25T01:00:00Z",
      }),
    }),
  );

  await page.route("**/api/v1/projects/epoxy_fr/snapshot**", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(SNAPSHOT_PAYLOAD) }),
  );

  await page.route("**/api/v1/projects/epoxy_fr/doe**", (route) =>
    route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(DOE_PAYLOAD) }),
  );

  await page.route("**/api/v1/projects/epoxy_fr/runs/R02", (route) => {
    if (route.request().method() === "PATCH") {
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          valid: true,
          dry_run: false,
          project_code: "epoxy_fr",
          run_code: "R02",
          scope_tag: "project:epoxy_fr",
          overall_status: "passed",
          updated_properties: 0,
          inserted_properties: 1,
          inserted_outcomes: 0,
          changed_fields: ["overall_status", "tensile_strength"],
          outbox_enqueued: 1,
          errors: [],
          warnings: [],
          sync_summary: null,
        }),
      });
    }
    return route.continue();
  });

  await page.route("**/api/v1/projects/epoxy_fr/report-drafts/extract", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        review_id: 501,
        doc_id: "doc_rpt_501",
        project_code: "epoxy_fr",
        scope_tag: "project:epoxy_fr",
        source_name: "week12.md",
        review_status: "open",
        reason_code: "report_draft_pending",
        extractor_mode: "llm",
        draft: {
          run_code: "R03",
          overall_status: "passed",
          formulation: [
            { component_role: "matrix", material_name: "E-51", amount_value: 80, amount_unit: "wt%" },
            { component_role: "flame_retardant", material_name: "DOPO", amount_value: 20, amount_unit: "wt%" },
          ],
          process_params: [],
          test_results: [],
          outcomes: [],
        },
        valid: true,
        issues: [],
        warnings: [],
        raw_excerpt: "本周完成 R03",
      }),
    }),
  );

  await page.route("**/api/v1/projects**", (route) => {
    const url = route.request().url();
    if (url.includes("/snapshot") || url.includes("/doe") || url.includes("/runs/R02") || url.includes("/report-drafts/extract")) {
      return route.fallback();
    }
    return route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(PROJECT_LIST_PAYLOAD) });
  });

  await page.route("**/api/v1/review/queue**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        scope_tag: "public",
        status: "open",
        total: 0,
        limit: 20,
        offset: 0,
        items: [],
      }),
    }),
  );

  await page.route("**/api/v1/feedback**", (route) =>
    route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({
        scope_tag: "public",
        total: 1,
        limit: 20,
        offset: 0,
        items: [
          {
            feedback_id: 90,
            created_at: "2026-12-25T02:00:00Z",
            scope_tag: "public",
            request_id: "req_fb_90",
            query: "PPS 耐热温度是多少？",
            route_mode: "A",
            rating: "down",
            category: "missing_condition",
            note: "建议补充 1.8 MPa 载荷条件",
            answer_excerpt: "PPS HDT...",
            citations: [],
          },
        ],
      }),
    }),
  );
}

test("full V3 portal E2E: QA stream & PDF bbox, Explorer .xlsx, Catalog PDF upload, Workbench 5 tabs & 3 themes", async ({
  page,
}) => {
  const consoleErrors: string[] = [];
  const pageErrors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text());
  });
  page.on("pageerror", (err) => {
    pageErrors.push(err.message);
  });

  await installApiMocks(page);

  // 1. Home Q&A streaming + answer_revised badge + EvidenceDrawer PDF bbox not double-scaled
  await page.goto("/");
  await page.getByLabel("输入材料问题").fill("Zytel 70G33L 阻燃机理");
  await page.getByRole("button", { name: /发送检索/ }).click();

  await expect(page.getByText(/二阶段核验已自动纠偏 1 处表述/)).toBeVisible();
  await expect(page.getByText(/修订后的最终回答/)).toBeVisible();

  // Open EvidenceDrawer and switch to original PDF page tab
  await page.getByRole("table").getByRole("button", { name: /溯源/ }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  await dialog.getByRole("tab", { name: /原 PDF 页/ }).click();

  const bboxRect = dialog.locator("svg.pdf-bbox-svg rect").first();
  await expect(bboxRect).toBeVisible();
  const xAttr = Number(await bboxRect.getAttribute("x"));
  const widthAttr = Number(await bboxRect.getAttribute("width"));
  // MinerU 0..1000 bbox must NOT be double-scaled by page_size [595, 842]
  expect(xAttr).toBeCloseTo(100, 1);
  expect(widthAttr).toBeCloseTo(400, 1);

  await page.keyboard.press("Escape");
  await expect(dialog).toBeHidden();

  // 2. /explorer 33 properties dropdown + real .xlsx download (PK magic bytes)
  await page.getByRole("link", { name: "牌号与物性筛选" }).click();
  const propSelect = page.getByLabel("第 1 条标准物性");
  await expect(propSelect.locator("option")).toHaveCount(33);
  await expect(propSelect.locator("optgroup[label='加工性能']")).toHaveCount(1);

  await page.getByLabel("第 1 条目标数值").fill("100");
  await page.getByRole("button", { name: "执行筛选" }).click();
  await expect(page.getByRole("button", { name: "导出 Excel (.xlsx)" })).toBeVisible();

  const downloadPromise = page.waitForEvent("download");
  await page.getByRole("button", { name: "导出 Excel (.xlsx)" }).click();
  const download = await downloadPromise;
  expect(download.suggestedFilename()).toMatch(/\.xlsx$/);
  const downloadPath = await download.path();
  expect(downloadPath).toBeTruthy();
  const fileBuf = readFileSync(downloadPath!);
  expect(fileBuf[0]).toBe(0x50); // 'P'
  expect(fileBuf[1]).toBe(0x4b); // 'K'
  expect(fileBuf[2]).toBe(0x03);
  expect(fileBuf[3]).toBe(0x04);

  // 3. /catalog 34 families + PDF upload polling to completed with pypdf_fallback warning
  await page.getByRole("link", { name: "资产目录" }).click();
  await expect(page.getByText("34 材料家族覆盖分布")).toBeVisible();
  await expect(page.getByText("CORPUS TELEMETRY // 34 POLYMER FAMILIES")).toBeVisible();

  await page.getByLabel("选择 PDF 文档").setInputFiles({
    name: "peek_tds.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from("%PDF-1.4\n%%EOF"),
  });
  await page.getByRole("button", { name: "上传并解析入库" }).click();
  await expect(page.getByText("pypdf_fallback 降级解析")).toBeVisible();
  await expect(page.getByText(/MinerU 服务未启动/)).toBeVisible();

  // 4. /workbench all 5 sub-tabs
  await page.getByRole("link", { name: "实验与审核" }).click();
  await expect(page.getByRole("tab", { name: /实验方案助手/ })).toBeVisible();

  // Tab 2: PATCH mode
  await page.getByRole("tab", { name: /批次克隆微调/ }).click();
  await page.getByRole("tab", { name: "实测结果回填 (PATCH)" }).click();
  await page.getByRole("button", { name: "添加实测物性" }).click();
  await page.getByLabel("回填第 1 行实测值").fill("90");
  await page.getByRole("button", { name: "提交回填 (PATCH)" }).click();
  await expect(page.getByText(/实测结果已原位回填/)).toBeVisible();

  // Tab 3: Weekly report structured form view default
  await page.getByRole("tab", { name: "周报与表格导入" }).click();
  await page.getByLabel(/非标周报文档/).setInputFiles({
    name: "week12.md",
    mimeType: "text/markdown",
    buffer: Buffer.from("# R03\n"),
  });
  await page.getByRole("button", { name: "上传抽取草案" }).click();
  await expect(page.getByLabel("批次编号 (run_code)")).toHaveValue("R03");
  await expect(page.getByText(/质量分数守恒：100\.00 wt% ✓/)).toBeVisible();

  // Tab 4: Review Queue
  await page.getByRole("tab", { name: /人工审核工作台/ }).click();
  await expect(page.getByText(/当前状态下暂无待审核记录/)).toBeVisible();

  // Tab 5: Feedback Audit
  await page.getByRole("tab", { name: "问答反馈审计" }).click();
  await expect(page.getByText("PPS 耐热温度是多少？")).toBeVisible();
  await expect(page.getByText("建议补充 1.8 MPa 载荷条件")).toBeVisible();

  // 5. Switch across all 3 palettes
  await page.getByRole("button", { name: "碳纤" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-palette", "carbon-copper");
  await page.getByRole("button", { name: "偏光" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-palette", "dichroic-quartz");
  await page.getByRole("button", { name: "钛白" }).click();
  await expect(page.locator("html")).toHaveAttribute("data-palette", "titanium-kapton");

  // Strictly zero console or page errors
  expect(consoleErrors).toEqual([]);
  expect(pageErrors).toEqual([]);
});
