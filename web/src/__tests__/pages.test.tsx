import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AppShell } from "../components/AppShell";
import { CatalogPage } from "../pages/CatalogPage";
import { ExplorerPage } from "../pages/ExplorerPage";
import { IntegrationsPage } from "../pages/IntegrationsPage";
import { QaStudioPage } from "../pages/QaStudioPage";
import { WorkbenchPage } from "../pages/WorkbenchPage";
import { PortalProvider } from "../state/PortalContext";
import { setStoredApiKey } from "../api/client";

const OVERVIEW_PAYLOAD = {
  scope_tag: "public",
  profile: "stress100",
  db_name: "polymer_kb",
  collection_name: "polymer_knowledge_chunks",
  capabilities: {
    mcp_http_enabled: true,
    mcp_endpoint: "/mcp",
    openai_compat_enabled: false,
    auth_mode: "none",
  },
  counts: {
    documents_ready: 104,
    documents_total: 108,
    grades_total: 186,
    active_blocks: 19378,
    searchable_properties: 312,
    open_reviews: 14,
    outbox_pending: 0,
  },
  family_distribution: [
    { polymer_family: "PA66", document_count: 24, grade_count: 42, searchable_property_count: 112 },
    { polymer_family: "PC", document_count: 12, grade_count: 18, searchable_property_count: 48 },
  ],
  doc_type_distribution: [
    { doc_type: "TDS", document_count: 4 },
    { doc_type: "PAPER", document_count: 100 },
  ],
  polymer_families: [
    "PA66", "PC", "EPOXY", "MULTI", "PA6", "PLA", "PEEK", "TPU", "PU",
    "PSU", "PBAT", "PET", "PE", "PP", "PI", "PDMS", "PVDF",
  ],
  property_vocabulary: [
    { property_name_std: "tensile_strength", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
    { property_name_std: "tensile_modulus", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
    { property_name_std: "notched_impact_j_m", category: "Mechanical", si_unit: "J/m", is_enum: false, enum_values: [] },
    { property_name_std: "hdt", category: "Thermal", si_unit: "degC", is_enum: false, enum_values: [] },
    { property_name_std: "density", category: "Physical", si_unit: "g/cm3", is_enum: false, enum_values: [] },
    { property_name_std: "volume_resistivity", category: "Electrical", si_unit: "Ohm*cm", is_enum: false, enum_values: [] },
    { property_name_std: "dielectric_constant", category: "Electrical", si_unit: "dimensionless", is_enum: false, enum_values: [] },
    {
      property_name_std: "ul94_rating",
      category: "Flame",
      si_unit: "enum",
      is_enum: true,
      enum_values: ["V-0", "V-1", "V-2", "HB", "5VA", "5VB"],
    },
  ],
};

const READY_PAYLOAD = {
  status: "ready",
  postgres_ok: true,
  index_ok: true,
  retrieval_backend: "milvus",
  documents_ready: 104,
  active_blocks: 19378,
  searchable_properties: 312,
  outbox_pending: 0,
  detail: null,
};

function jsonRes(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

function sseRes(
  events: Array<{ event: string; data: unknown }>,
  headers: Record<string, string> = {},
) {
  const body = events
    .map((evt) => `event: ${evt.event}\ndata: ${JSON.stringify(evt.data)}\n\n`)
    .join("");
  return new Response(body, {
    status: 200,
    headers: { "Content-Type": "text/event-stream", ...headers },
  });
}

function makeFact(overrides: Record<string, unknown> = {}) {
  return {
    prop_id: "prop_1",
    doc_id: "doc_tds_1",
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
      doc_id: "doc_tds_1",
      block_id: "blk_tds_1",
      evidence_quote: "200 MPa",
      evidence_page: 2,
      evidence_bbox: null,
      source_row_idx: 1,
      source_col_idx: 1,
      bound_col_header: "Dry",
      bound_footnote_markers: [],
    },
    ...overrides,
  };
}

function renderPortal(initialEntry = "/") {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <PortalProvider>
        <AppShell>
          <Routes>
            <Route path="/" element={<QaStudioPage />} />
            <Route path="/explorer" element={<ExplorerPage />} />
            <Route path="/catalog" element={<CatalogPage />} />
            <Route path="/integrations" element={<IntegrationsPage />} />
            <Route path="/workbench" element={<WorkbenchPage />} />
          </Routes>
        </AppShell>
      </PortalProvider>
    </MemoryRouter>,
  );
}

describe("Polymer-KB Portal pages & shared shell", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.restoreAllMocks();
  });

  it("handles Q&A empty submit, Mode C rendering, EvidenceDrawer table highlight & XSS safety, and Esc close", async () => {
    const modeCPayload = {
      query: "PA66 拉伸与机理",
      route: {
        mode: "C",
        triggered_mode_a: true,
        trigger_reasons: ["property_threshold", "mechanism_intent"],
        has_mechanism_intent: true,
        routing_enabled: true,
      },
      abstained: false,
      abstention_reason: null,
      answer_text: "",
      structured_answer_text: "命中 1 个 PA66 牌号。",
      mechanism_answer_text: "玻纤承担载荷 [doc_p1|blk_mech_1|p.4]",
      citations: [
        {
          doc_id: "doc_p1",
          block_id: "blk_mech_1",
          page_no: 4,
          evidence_role: "mechanism_evidence",
          verified: false,
          file_name: "PA66_GF_Paper.pdf",
        },
      ],
      warnings: ["部分引用未通过核验"],
      query_response: {
        query: "PA66 拉伸与机理",
        route: {
          mode: "C",
          triggered_mode_a: true,
          trigger_reasons: ["property_threshold"],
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

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        return sseRes(
          [
            {
              event: "stage",
              data: { stage: "routing", label: "正在分析问题并路由模式...", detail: {}, elapsed_ms: 1.2 },
            },
            {
              event: "done",
              data: modeCPayload,
            },
          ],
          { "X-Request-ID": "req_qa_01" },
        );
      }
      if (url.includes("/api/v1/answer")) {
        return jsonRes(modeCPayload, 200, { "X-Request-ID": "req_qa_01" });
      }
      if (url.includes("/api/v1/evidence/blk_tds_1")) {
        return jsonRes({
          found: true,
          reason: null,
          block_id: "blk_tds_1",
          doc_id: "doc_tds_1",
          doc_revision: "rev1",
          is_latest_revision: true,
          doc_type: "TDS",
          polymer_family: "PA66",
          manufacturer: "DuPont",
          scope_tag: "public",
          file_name: "Zytel_70G33L_TDS.pdf",
          source_url: null,
          parser_fingerprint: "mineru_v1",
          parse_status: "ready_for_index",
          is_active_parse: true,
          page_no: 2,
          page_span: [2],
          block_type: "table",
          section_path: "Mechanical Properties",
          bbox: null,
          content_text: "Fallback table text",
          content_html: "<script>alert('xss')</script><table><tr><td>RAW</td></tr></table>",
          content_latex: null,
          table_grid_json: {
            has_valid_header: true,
            header_row_count: 1,
            cells: [
              [
                { text: "物性", row_headers: [], col_headers: [], footnote_markers: [] },
                { text: "干态", row_headers: [], col_headers: [], footnote_markers: [] },
                { text: "调湿态", row_headers: [], col_headers: [], footnote_markers: [] },
              ],
              [
                { text: "拉伸强度 (MPa)", row_headers: ["拉伸强度 (MPa)"], col_headers: [], footnote_markers: [] },
                { text: "200", row_headers: ["拉伸强度 (MPa)"], col_headers: ["干态"], footnote_markers: ["1)"] },
                { text: "135", row_headers: ["拉伸强度 (MPa)"], col_headers: ["调湿态"], footnote_markers: [] },
              ],
              [
                { text: "Dry, 23 °C 1)", row_headers: [], col_headers: [], footnote_markers: ["1"] },
                { text: "190", row_headers: [], col_headers: ["干态"], footnote_markers: ["1"] },
                { text: "$g/cm^{3}$", row_headers: [], col_headers: ["调湿态"], footnote_markers: [] },
              ],
            ],
          },
          linked_footnote_ids: ["fn1"],
          linked_footnote_text: "ISO 527-2, 5 mm/min",
          is_cross_page_merged: false,
          merge_audit_json: null,
          property_fact: null,
          property_audit: { review_status: "pending_review", note: "测试示例审计态" },
        });
      }
      return jsonRes({}, 404);
    });

    renderPortal("/");

    // Empty submit validation
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    expect(await screen.findByText("问题内容不能为空")).toBeInTheDocument();
    expect(screen.getAllByText("提问未发起").length).toBeGreaterThanOrEqual(1);

    // Turn off verify toggle -> shows 快速模式 badge
    fireEvent.click(screen.getByLabelText("二阶段事实核验"));
    expect(screen.getByText("快速模式")).toBeInTheDocument();

    // Enter query and submit via Ctrl+Enter
    const textarea = screen.getByLabelText("输入材料问题");
    fireEvent.change(textarea, { target: { value: "PA66 拉伸与机理" } });
    fireEvent.keyDown(textarea, { key: "Enter", ctrlKey: true });

    expect(await screen.findByText(/Mode C · 混合双轨/)).toBeInTheDocument();
    expect(screen.getByText(/硬门控已放行数值（Mode A）/)).toBeInTheDocument();
    expect(screen.getByText(/文献检索参考 · 段落数字未放行（Mode B）/)).toBeInTheDocument();
    expect(screen.getByText(/部分结果 · 需人工核对/)).toBeInTheDocument();
    expect(screen.getByText("Zytel 70G33L")).toBeInTheDocument();

    // Open EvidenceDrawer via table button
    const factTable = screen.getByRole("table");
    fireEvent.click(within(factTable).getByRole("button", { name: /溯源/ }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toBeInTheDocument();
    expect((await within(dialog).findAllByText("Zytel_70G33L_TDS.pdf")).length).toBeGreaterThanOrEqual(1);
    const highlighted = within(dialog).getByText("200");
    expect(highlighted).toHaveClass("hl-cell");
    expect(highlighted.textContent).not.toContain("[object Object]");
    expect(within(dialog).getByText("1)")).toBeInTheDocument();
    // Footnote deduplication: "Dry, 23 °C 1)" does NOT become "1)1", while numeric "190" keeps footnote "1"
    const dryCell = within(dialog).getByText("Dry, 23 °C 1)");
    expect(dryCell.textContent).toBe("Dry, 23 °C 1)");
    const num190Cell = within(dialog).getByText("190");
    expect(num190Cell.querySelector("sup")?.textContent).toBe("1");
    // MinerU LaTeX unit cleaned to clean superscript
    expect(within(dialog).getByText("g/cm³")).toBeInTheDocument();
    expect(within(dialog).getByText("未放行审核记录")).toBeInTheDocument();
    expect(within(dialog).getByText("待复核")).toBeInTheDocument();
    const auditDetails = dialog.querySelector("details.raw-echo-details") as HTMLDetailsElement | null;
    expect(auditDetails).not.toBeNull();
    expect(auditDetails?.open).toBe(false);
    expect(dialog.querySelector("script")).toBeNull();
    expect(within(dialog).getByText("ISO 527-2, 5 mm/min")).toBeInTheDocument();
    expect(document.body.style.overflow).toBe("hidden");

    // Close via Esc
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(document.body.style.overflow).toBe("");
  });

  it("renders Mode A table before collapsed raw echo details, dedupes citations, and labels Mode B citation honestly", async () => {
    const modeAPayload = {
      query: "Zytel 70G33L 拉伸强度",
      route: {
        mode: "A",
        triggered_mode_a: true,
        trigger_reasons: ["exact_grade_lookup"],
        has_mechanism_intent: false,
        routing_enabled: true,
      },
      abstained: false,
      abstention_reason: null,
      answer_text: "",
      structured_answer_text: "原始结构化回显文本：Zytel 70G33L = 200 MPa",
      mechanism_answer_text: null,
      citations: [
        {
          doc_id: "doc_tds_1",
          block_id: "blk_tds_1",
          page_no: 2,
          evidence_role: "gated_structured_fact",
          verified: true,
          file_name: "Zytel_70G33L_TDS.pdf",
        },
        {
          doc_id: "doc_tds_1",
          block_id: "blk_tds_1",
          page_no: 2,
          evidence_role: "gated_structured_fact",
          verified: true,
          file_name: "Zytel_70G33L_TDS.pdf",
        },
      ],
      warnings: [],
      query_response: {
        query: "Zytel 70G33L 拉伸强度",
        route: {
          mode: "A",
          triggered_mode_a: true,
          trigger_reasons: ["exact_grade_lookup"],
          has_mechanism_intent: false,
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

    const modeBPayload = {
      query: "无卤阻燃 PC 机理",
      route: {
        mode: "B",
        triggered_mode_a: false,
        trigger_reasons: ["mechanism_intent"],
        has_mechanism_intent: true,
        routing_enabled: true,
      },
      abstained: false,
      abstention_reason: null,
      answer_text: "",
      structured_answer_text: null,
      mechanism_answer_text: "通过气相阻燃与凝聚相成炭协同作用。",
      citations: [
        {
          doc_id: "doc_p2",
          block_id: "blk_mech_2",
          page_no: 7,
          evidence_role: "literature_text",
          verified: true,
          file_name: "FR_PC_Review.pdf",
        },
      ],
      warnings: [],
      query_response: {
        query: "无卤阻燃 PC 机理",
        route: {
          mode: "B",
          triggered_mode_a: false,
          trigger_reasons: ["mechanism_intent"],
          has_mechanism_intent: true,
          routing_enabled: true,
        },
        abstained: false,
        abstention_reason: null,
        experiment_id: "E4b",
        gated_structured_facts: null,
        supplementary_context: [],
        mechanism_context: [],
      },
    };

    let callCount = 0;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        callCount += 1;
        return sseRes([{ event: "done", data: callCount === 1 ? modeAPayload : modeBPayload }]);
      }
      if (url.includes("/api/v1/answer")) {
        callCount += 1;
        return jsonRes(callCount === 1 ? modeAPayload : modeBPayload);
      }
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/");

    // Mode A check
    fireEvent.change(screen.getByLabelText("输入材料问题"), { target: { value: "Zytel 70G33L 拉伸强度" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    expect(await screen.findByText(/Mode A · 硬门控已放行数值/)).toBeInTheDocument();

    const table = container.querySelector("table");
    const rawDetails = container.querySelector("details");
    expect(table).not.toBeNull();
    expect(rawDetails).not.toBeNull();
    expect(rawDetails?.open).toBe(false);
    // Table MUST appear before collapsed raw echo details
    expect(
      Boolean(table && rawDetails && table.compareDocumentPosition(rawDetails) & Node.DOCUMENT_POSITION_FOLLOWING),
    ).toBe(true);

    // Deduped citations tray: 2 identical citations collapsed to 1 ordered reference item
    const citeButtons = container.querySelectorAll("ol.ref-list .ref-item-btn");
    expect(citeButtons.length).toBe(1);

    // Mode B check: citation labeled "原文出处已核对" (NOT "已核验")
    fireEvent.change(screen.getByLabelText("输入材料问题"), { target: { value: "无卤阻燃 PC 机理" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    expect(await screen.findByText("原文出处已核对")).toBeInTheDocument();
    expect(screen.queryByText("已核验")).not.toBeInTheDocument();
  });

  it("supports cancelling an in-flight Q&A request while keeping input and honest 3-state copy", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return Promise.resolve(jsonRes(READY_PAYLOAD));
      if (url.includes("/api/v1/catalog/overview")) return Promise.resolve(jsonRes(OVERVIEW_PAYLOAD));
      if (url.includes("/api/v1/answer")) {
        return new Promise((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => {
            reject(new DOMException("Aborted", "AbortError"));
          });
        });
      }
      return Promise.resolve(jsonRes({}, 404));
    });

    renderPortal("/");
    const textarea = screen.getByLabelText("输入材料问题");
    fireEvent.change(textarea, { target: { value: "需要长耗时合成的问题" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));

    const stopBtn = await screen.findByRole("button", { name: /停止等待/ });
    fireEvent.click(stopBtn);

    expect(await screen.findByText(/已向服务端发送中断信号并释放并发槽位/)).toBeInTheDocument();
    expect(screen.getAllByText("已停止前端等待").length).toBeGreaterThanOrEqual(1);
    expect(textarea).toHaveValue("需要长耗时合成的问题");
  });

  it("drives SSE stage rail label live from streaming stage events", async () => {
    let finishStream: (() => void) | undefined;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        const encoder = new TextEncoder();
        const stream = new ReadableStream({
          start(controller) {
            controller.enqueue(
              encoder.encode(
                `event: stage\ndata: ${JSON.stringify({
                  stage: "retrieving",
                  label: "正在检索门控物性与文献证据...",
                  detail: {},
                  elapsed_ms: 120,
                })}\n\n`,
              ),
            );
            finishStream = () => {
              controller.enqueue(
                encoder.encode(
                  `event: done\ndata: ${JSON.stringify({
                    query: "SSE 阶段进度测试",
                    route: {
                      mode: "B",
                      triggered_mode_a: false,
                      trigger_reasons: ["mechanism_intent"],
                      has_mechanism_intent: true,
                      routing_enabled: true,
                    },
                    abstained: false,
                    abstention_reason: null,
                    answer_text: "无卤阻燃机理测试回答 [doc_pc|blk_pc|p.3]。",
                    structured_answer_text: null,
                    mechanism_answer_text: "无卤阻燃机理测试回答 [doc_pc|blk_pc|p.3]。",
                    citations: [
                      {
                        doc_id: "doc_pc",
                        block_id: "blk_pc",
                        page_no: 3,
                        evidence_role: "literature_text",
                        verified: true,
                        file_name: "pc_fr.pdf",
                      },
                    ],
                    warnings: [],
                    query_response: {
                      query: "SSE 阶段进度测试",
                      route: {
                        mode: "B",
                        triggered_mode_a: false,
                        trigger_reasons: ["mechanism_intent"],
                        has_mechanism_intent: true,
                        routing_enabled: true,
                      },
                      abstained: false,
                      abstention_reason: null,
                      experiment_id: "E4b",
                      gated_structured_facts: null,
                      supplementary_context: [],
                      mechanism_context: [],
                    },
                  })}\n\n`,
                ),
              );
              controller.close();
            };
          },
        });
        return new Response(stream, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      return jsonRes({}, 404);
    });

    renderPortal("/");
    fireEvent.change(screen.getByLabelText("输入材料问题"), { target: { value: "SSE 阶段进度测试" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));

    expect(await screen.findByText(/正在检索门控物性与文献证据/)).toBeInTheDocument();
    finishStream?.();
    expect(await screen.findByText(/无卤阻燃机理测试回答/)).toBeInTheDocument();
  });

  it("renders honest abstention card with Catalog and Explorer links", async () => {
    const abstainPayload = {
      query: "PVC tensile strength >= 50 MPa",
      route: {
        mode: "A",
        triggered_mode_a: true,
        trigger_reasons: ["unsupported_polymer_family"],
        has_mechanism_intent: false,
        routing_enabled: true,
      },
      abstained: true,
      abstention_reason: "unsupported_polymer_family",
      answer_text: "当前知识库未覆盖 PVC 树脂族。",
      structured_answer_text: null,
      mechanism_answer_text: null,
      citations: [],
      warnings: [],
      query_response: {
        query: "PVC tensile strength >= 50 MPa",
        route: {
          mode: "A",
          triggered_mode_a: true,
          trigger_reasons: ["unsupported_polymer_family"],
          has_mechanism_intent: false,
          routing_enabled: true,
        },
        abstained: true,
        abstention_reason: "unsupported_polymer_family",
        experiment_id: "E4b",
        gated_structured_facts: null,
        supplementary_context: [],
        mechanism_context: [],
      },
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        return sseRes([{ event: "done", data: abstainPayload }]);
      }
      if (url.includes("/api/v1/answer")) {
        return jsonRes(abstainPayload);
      }
      return jsonRes({}, 404);
    });

    renderPortal("/");
    fireEvent.change(screen.getByLabelText("输入材料问题"), {
      target: { value: "PVC tensile strength >= 50 MPa" },
    });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));

    expect(await screen.findByText(/已完成 · 诚实拒答/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "查看已覆盖材料目录" })).toHaveAttribute("href", "/catalog");
    expect(screen.getByRole("link", { name: "前往牌号与物性筛选" })).toHaveAttribute("href", "/explorer");
  });

  it("handles Explorer unified sortable table, grouped 17-property dropdown, no silent family lock, and range validation", async () => {
    const multiBucketQueryResult = {
      abstained: false,
      abstention_reason: null,
      allow_cross_doc_join: false,
      cross_document_synthesis_warning: false,
      multi_source_values: false,
      multi_condition_bucket_warning: true,
      allowed_block_ids: ["b1", "b2", "b3"],
      buckets: [
        {
          grade_id: "g1",
          canonical_grade: "PA66-A",
          property_name_std: "tensile_strength",
          value_role_bucket: "typical",
          conditions: makeFact().conditions,
          facts: [],
          multi_source_values: false,
        },
        {
          grade_id: "g2",
          canonical_grade: "PA66-B",
          property_name_std: "tensile_strength",
          value_role_bucket: "typical",
          conditions: { ...makeFact().conditions, condition_state: "conditioned" },
          facts: [],
          multi_source_values: false,
        },
      ],
      rows: [
        makeFact({
          prop_id: "p_low",
          grade_id: "g_c",
          canonical_grade: "PA66-Low",
          raw_value_str: "140",
          si_lower: 140,
          si_upper: 140,
          conditions: { ...makeFact().conditions, condition_state: "conditioned" },
        }),
        makeFact({
          prop_id: "p_high",
          grade_id: "g_a",
          canonical_grade: "PA66-High",
          raw_value_str: "220",
          si_lower: 220,
          si_upper: 220,
          conditions: { ...makeFact().conditions, condition_state: "dry" },
        }),
        makeFact({
          prop_id: "p_mid",
          grade_id: "g_b",
          canonical_grade: "PA66-Mid",
          raw_value_str: "180",
          si_lower: 180,
          si_upper: 180,
          conditions: { ...makeFact().conditions, condition_state: "dry" },
        }),
      ],
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/entities/resolve")) {
        if (url.includes("70G33L")) {
          return jsonRes({
            query: "70G33L",
            polymer_family: null,
            manufacturer: null,
            matches: [
              {
                grade_id: "g_70g33l",
                canonical_grade: "Zytel 70G33L",
                polymer_family: "PA66",
                manufacturer: "DuPont",
                base_grade_code: "70G33L",
                color_variant_code: null,
                match_kind: "exact_token",
                matched_text: "70G33L",
                relations: [],
              },
            ],
          });
        }
        return jsonRes({ query: "70G33", polymer_family: null, manufacturer: null, matches: [] });
      }
      if (url.includes("/api/v1/query/properties")) {
        return jsonRes(multiBucketQueryResult);
      }
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/explorer?grade=Ultramid+A3EG6&family=PA66");
    expect(await screen.findByText(/已带入筛选条件：牌号 Ultramid A3EG6/)).toBeInTheDocument();
    expect(screen.getByText(/当前按牌号查看全部已收录物性/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "立即查询该牌号" })).toBeInTheDocument();

    // Family dropdowns unified to "全部家族" and NOT silently locked when grade is prefilled
    const resolveFamilySel = screen.getByLabelText("材料家族（可选）") as HTMLSelectElement;
    const expFamilySel = screen.getByLabelText("材料家族") as HTMLSelectElement;
    expect(resolveFamilySel.options[0]?.textContent).toBe("全部家族");
    expect(expFamilySel.options[0]?.textContent).toBe("全部家族");
    expect(expFamilySel.value).toBe("");

    // Quick-run query renders ONE single unified table sorted desc by value
    fireEvent.click(screen.getByRole("button", { name: "立即查询该牌号" }));
    expect(await screen.findByText("共 3 条放行记录")).toBeInTheDocument();

    // Add a predicate to inspect grouped property dropdown with clean units (zero duplicate units or raw degC)
    fireEvent.click(screen.getByRole("button", { name: "+ 添加条件" }));
    const propSelect = screen.getByLabelText("第 1 条标准物性");
    expect(propSelect.querySelectorAll("optgroup").length).toBeGreaterThanOrEqual(4);
    expect(propSelect.textContent).not.toContain("(J/m) (J/m)");
    expect(propSelect.textContent).not.toContain("degC");
    expect(propSelect.textContent).toContain("°C");
    expect(propSelect.textContent).toContain("g/cm³");
    expect(propSelect.textContent).toContain("Ω·cm");

    const unifiedTables = container.querySelectorAll("table");
    expect(unifiedTables.length).toBe(1);
    const bodyRows = unifiedTables[0].querySelectorAll("tbody tr");
    expect(bodyRows.length).toBe(3);
    expect(bodyRows[0].textContent).toContain("PA66-High");
    expect(bodyRows[1].textContent).toContain("PA66-Mid");
    expect(bodyRows[2].textContent).toContain("PA66-Low");

    // State filter pill filters client-side
    fireEvent.click(screen.getByRole("button", { name: "干态" }));
    expect(screen.getByText("共 2 / 3 条放行记录")).toBeInTheDocument();
    expect(container.querySelectorAll("table tbody tr").length).toBe(2);

    // Reset state pill back to 全部 and switch to bucketed mode (2 condition buckets, not 3 single-row tables)
    fireEvent.click(screen.getByRole("button", { name: "全部" }));
    fireEvent.click(screen.getByRole("button", { name: "按条件桶分组" }));
    expect(container.querySelectorAll("table").length).toBe(2);

    // Non-prefix empty state
    fireEvent.click(screen.getByRole("button", { name: /试：70G33（非前缀）/ }));
    expect(await screen.findByText("当前条件下未找到匹配牌号")).toBeInTheDocument();
    expect(screen.getByText(/集合全等匹配，不做前缀模糊吞并/)).toBeInTheDocument();

    // Exact match and add to filter — MUST NOT lock filterFamily!
    fireEvent.click(screen.getByRole("button", { name: "试：70G33L" }));
    expect(await screen.findByText("精确词元")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "加入下方筛选" }));
    expect(screen.getByLabelText("移除牌号 Zytel 70G33L")).toBeInTheDocument();
    expect(expFamilySel.value).toBe("");

    // Range validation (between min > max)
    fireEvent.change(screen.getByLabelText("第 1 条比较符"), { target: { value: "between" } });
    fireEvent.change(screen.getByLabelText("第 1 条区间下限"), { target: { value: "250" } });
    fireEvent.change(screen.getByLabelText("第 1 条区间上限"), { target: { value: "100" } });
    fireEvent.click(screen.getByRole("button", { name: "执行筛选" }));

    expect(await screen.findByText(/第 1 条物性条件的区间下限大于上限/)).toBeInTheDocument();
    expect(screen.getByLabelText("第 1 条区间下限")).toHaveValue(250);
    expect(screen.getByLabelText("第 1 条区间上限")).toHaveValue(100);

    // Switch to UL94 enum
    fireEvent.change(screen.getByLabelText("第 1 条标准物性"), { target: { value: "ul94_rating" } });
    expect(screen.getByLabelText("第 1 条 UL94 等级")).toBeInTheDocument();
  });

  it("renders Catalog active families split, humanized parse status, grade source filter, revision modal, and Explorer jump", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/catalog/documents")) {
        return jsonRes({
          scope_tag: "public",
          total: 1,
          limit: 20,
          offset: 0,
          items: [
            {
              doc_id: "doc_1",
              file_name: "PA66_TDS_2025.pdf",
              doc_type: "TDS",
              polymer_family: "PA66",
              manufacturer: "DuPont",
              doc_revision: "v2",
              is_latest_revision: true,
              parse_status: "ready_for_index",
              scope_tag: "public",
              active_block_count: 42,
              searchable_property_count: 15,
              created_at: "2026-01-15T10:00:00Z",
            },
          ],
        });
      }
      if (url.includes("/api/v1/catalog/grades")) {
        const allGrades = [
          {
            grade_id: "g_1",
            canonical_grade: "Zytel 70G33L",
            polymer_family: "PA66",
            manufacturer: "DuPont",
            base_grade_code: "70G33L",
            color_variant_code: null,
            document_count: 1,
            searchable_property_count: 15,
          },
          {
            grade_id: "g_lab",
            canonical_grade: "EP/10TEOPP",
            polymer_family: "EPOXY",
            manufacturer: null,
            base_grade_code: null,
            color_variant_code: null,
            document_count: 1,
            searchable_property_count: 2,
          },
        ];
        const filtered = url.includes("has_manufacturer=true")
          ? allGrades.filter((g) => Boolean(g.manufacturer))
          : url.includes("has_manufacturer=false")
            ? allGrades.filter((g) => !g.manufacturer)
            : allGrades;
        return jsonRes({
          scope_tag: "public",
          total: filtered.length,
          limit: 20,
          offset: 0,
          items: filtered,
        });
      }
      if (url.includes("/api/v1/documents/doc_1/revisions")) {
        return jsonRes({
          requested_doc_id: "doc_1",
          revision_group_key: "grp_pa66",
          latest_doc_id: "doc_1",
          total_revisions: 1,
          revisions: [
            {
              doc_id: "doc_1",
              doc_revision: "v2",
              is_latest_revision: true,
              revision_group_key: "grp_pa66",
              sha256: "abc",
              doc_type: "TDS",
              polymer_family: "PA66",
              manufacturer: "DuPont",
              scope_tag: "public",
              file_name: "PA66_TDS_2025.pdf",
              source_url: null,
              parser_fingerprint: "mineru",
              parse_status: "ready_for_index",
              created_at: "2026-01-15T10:00:00Z",
              active_block_count: 42,
              total_block_count: 45,
              property_status_counts: { approved: 15 },
            },
          ],
        });
      }
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/catalog");

    expect(await screen.findByText("队列已全部同步")).toBeInTheDocument();
    expect(await screen.findByText("PA66_TDS_2025.pdf")).toBeInTheDocument();

    // Active families in .fam-active-grid; zero-doc families in .fam-empty-strip
    const activeGrid = container.querySelector(".fam-active-grid");
    const emptyStrip = container.querySelector(".fam-empty-strip");
    expect(activeGrid).not.toBeNull();
    expect(emptyStrip).not.toBeNull();
    expect(activeGrid?.querySelectorAll(".fam-btn").length).toBe(2);
    expect(emptyStrip?.textContent).toContain("暂未入库家族（15 族 · 0 篇）");
    expect(emptyStrip?.textContent).toContain("PA6 · 0");

    // Humanized parse status ("已就绪" instead of raw "ready_for_index")
    const statusCell = container.querySelector('td[title="ready_for_index"]');
    expect(statusCell).not.toBeNull();
    expect(statusCell?.textContent).toBe("已就绪");

    // Revision modal
    fireEvent.click(screen.getByRole("button", { name: "版次审计" }));
    expect(await screen.findByText("文档版次审计链")).toBeInTheDocument();
    expect(await screen.findByText(/grp_pa66/)).toBeInTheDocument();
    fireEvent.keyDown(window, { key: "Escape" });

    // Switch to Grades tab and test commercial vs lab sample source filter
    fireEvent.click(screen.getByRole("tab", { name: "牌号目录" }));
    expect(await screen.findByText("Zytel 70G33L")).toBeInTheDocument();
    expect(screen.getByText("EP/10TEOPP")).toBeInTheDocument();

    const sourceSelect = screen.getByLabelText("按牌号来源筛选");
    fireEvent.change(sourceSelect, { target: { value: "commercial" } });
    expect(await screen.findByText(/全库按来源筛选：共匹配 1 条（仅商业 TDS 牌号）/)).toBeInTheDocument();
    expect(screen.getByText("Zytel 70G33L")).toBeInTheDocument();
    expect(screen.queryByText("EP/10TEOPP")).not.toBeInTheDocument();

    fireEvent.change(sourceSelect, { target: { value: "lab" } });
    expect(await screen.findByText(/全库按来源筛选：共匹配 1 条（仅论文试样）/)).toBeInTheDocument();
    expect(screen.getByText("EP/10TEOPP")).toBeInTheDocument();
    expect(screen.queryByText("Zytel 70G33L")).not.toBeInTheDocument();

    // Jump to Explorer from commercial grade
    fireEvent.change(sourceSelect, { target: { value: "all" } });
    expect(await screen.findByText("Zytel 70G33L")).toBeInTheDocument();
    fireEvent.click(screen.getAllByRole("button", { name: /筛选此牌号/ })[0]);
    expect(await screen.findByText(/已带入筛选条件：牌号 Zytel 70G33L/)).toBeInTheDocument();
  });

  it("renders Integrations tabbed snippets, expandable 4 MCP tool schemas, outbox hint, no secret echo, and palette persistence", async () => {
    setStoredApiKey("pkb_REAL_SECRET_DO_NOT_ECHO");
    const authOverview = {
      ...OVERVIEW_PAYLOAD,
      capabilities: {
        ...OVERVIEW_PAYLOAD.capabilities,
        auth_mode: "api_key",
      },
    };
    const pendingReady = {
      ...READY_PAYLOAD,
      outbox_pending: 3,
    };
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(pendingReady);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(authOverview);
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/integrations");

    expect(await screen.findByText("resolve_material_entity")).toBeInTheDocument();
    expect(screen.getByText("query_structured_properties")).toBeInTheDocument();
    expect(screen.getByText("search_literature_evidence")).toBeInTheDocument();
    expect(screen.getByText("get_evidence_source")).toBeInTheDocument();
    expect(screen.getByText(/未启用（按需开启）/)).toBeInTheDocument();

    // Outbox pending consistency with topbar
    const pendingBadges = await screen.findAllByText("就绪 · 待同步 3");
    expect(pendingBadges.length).toBe(2);

    // Tabbed snippets switch cleanly between curl and PowerShell
    expect(container.textContent).toContain("curl -sS -X POST");
    fireEvent.click(screen.getByRole("tab", { name: "PowerShell" }));
    expect(container.textContent).toContain("Invoke-RestMethod -Method Post");
    expect(container.textContent).not.toContain("curl -sS -X POST");

    // 4 MCP atomic tool schemas expand cleanly with parameter JSON
    const toolDetails = container.querySelectorAll("details.tool-schema-details");
    expect(toolDetails.length).toBe(4);
    fireEvent.click(toolDetails[0].querySelector("summary")!);
    expect(toolDetails[0].textContent).toContain("返回说明：");
    expect(toolDetails[0].textContent).toContain("70G33L");
    expect(toolDetails[0].textContent).toContain("Header: X-API-Key: <YOUR_API_KEY>");

    // Never echo real API key in any snippet
    expect(container.textContent).toContain("<YOUR_API_KEY>");
    expect(container.textContent).not.toContain("pkb_REAL_SECRET_DO_NOT_ECHO");

    // Palette switcher writes ONLY palette to localStorage
    fireEvent.click(screen.getByRole("button", { name: "碳纤" }));
    expect(document.documentElement.dataset.palette).toBe("carbon-copper");
    expect(window.localStorage.getItem("polymer_kb_palette")).toBe("carbon-copper");
    expect(window.localStorage.getItem("polymer_kb_api_key")).toBeNull();
  });

  it("renders progressive structured table, verbatim highlights, live tokens, and verification badges across SSE lifecycle", async () => {
    let ctrl: ReadableStreamDefaultController<Uint8Array> | undefined;
    const encoder = new TextEncoder();
    const emit = (event: string, data: unknown) => {
      ctrl?.enqueue(encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`));
    };

    const donePayload = {
      query: "PA66 增强机理与拉伸强度",
      route: {
        mode: "C",
        triggered_mode_a: true,
        trigger_reasons: ["property_threshold", "mechanism_intent"],
        has_mechanism_intent: true,
        routing_enabled: true,
      },
      abstained: false,
      abstention_reason: null,
      answer_text: "",
      structured_answer_text: "命中 1 条 PA66 记录。",
      mechanism_answer_text: "短玻纤通过界面剪切传递载荷 [doc_p1|blk_ev_1|p.5]。",
      citations: [
        {
          doc_id: "doc_tds_1",
          block_id: "blk_tds_1",
          page_no: 2,
          evidence_role: "gated_structured_fact",
          verified: true,
          file_name: "Zytel_70G33L_TDS.pdf",
        },
        {
          doc_id: "doc_p1",
          block_id: "blk_ev_1",
          page_no: 5,
          evidence_role: "literature_text",
          verified: true,
          file_name: "PA66_GF_Mechanism.pdf",
        },
      ],
      warnings: [],
      verification_status: "verified_patched",
      verification_patch_count: 2,
      query_response: {
        query: "PA66 增强机理与拉伸强度",
        route: {
          mode: "C",
          triggered_mode_a: true,
          trigger_reasons: ["property_threshold", "mechanism_intent"],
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

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/evidence/blk_ev_1")) {
        return jsonRes({
          found: true,
          reason: null,
          block_id: "blk_ev_1",
          doc_id: "doc_p1",
          doc_revision: "rev1",
          is_latest_revision: true,
          doc_type: "PAPER",
          polymer_family: "PA66",
          manufacturer: null,
          scope_tag: "public",
          file_name: "PA66_GF_Mechanism.pdf",
          source_url: null,
          parser_fingerprint: "mineru_v1",
          parse_status: "ready_for_index",
          is_active_parse: true,
          page_no: 5,
          page_span: [5],
          block_type: "text",
          section_path: "Discussion",
          bbox: null,
          content_text: "Short glass fibers transfer stress across the PA66 matrix interface.",
          content_html: null,
          content_latex: null,
          table_grid_json: null,
          linked_footnote_ids: [],
          linked_footnote_text: null,
          is_cross_page_merged: false,
          merge_audit_json: null,
          property_fact: null,
          property_audit: null,
        });
      }
      if (url.includes("/api/v1/answer/stream")) {
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            ctrl = controller;
          },
        });
        return new Response(stream, {
          status: 200,
          headers: { "Content-Type": "text/event-stream", "X-Request-ID": "req_stream_7e3" },
        });
      }
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/");
    fireEvent.change(screen.getByLabelText("输入材料问题"), {
      target: { value: "PA66 增强机理与拉伸强度" },
    });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));

    // 1. Sub-100ms structured table arrives BEFORE done
    emit("stage", {
      stage: "retrieving",
      label: "正在检索门控物性与文献证据...",
      detail: {},
      elapsed_ms: 8.4,
    });
    emit("structured", {
      route: donePayload.route,
      gated_structured_facts: donePayload.query_response.gated_structured_facts,
      structured_answer_text: donePayload.structured_answer_text,
      citations: [donePayload.citations[0]],
      warnings: [],
      elapsed_ms: 19.2,
    });

    expect(await screen.findByText(/已先出/)).toBeInTheDocument();
    expect(screen.getByText("19 ms")).toBeInTheDocument();
    expect(screen.getByText("Zytel 70G33L")).toBeInTheDocument();
    expect(container.querySelector("table")).not.toBeNull();

    // 2. Verbatim evidence highlights arrive (zero-LLM strip), including one with empty file_name: ""
    emit("evidence", {
      highlights: [
        {
          doc_id: "doc_p1",
          block_id: "blk_ev_1",
          page_no: 5,
          file_name: "PA66_GF_Mechanism.pdf",
          evidence_role: "literature_text",
          excerpt: "Short glass fibers transfer stress across the PA66 matrix interface.",
        },
        {
          doc_id: "doc_empty_name",
          block_id: "blk_ev_empty",
          page_no: 2,
          file_name: "",
          evidence_role: "literature_text",
          excerpt: "Fallback doc id highlight excerpt.",
        },
      ],
      elapsed_ms: 140.5,
    });
    const hlSummary = await screen.findByText(/原文直摘速览（零改写对照 · 2 条）/);
    expect(hlSummary).toBeInTheDocument();
    fireEvent.click(hlSummary);
    expect(
      screen.getByText("Short glass fibers transfer stress across the PA66 matrix interface."),
    ).toBeInTheDocument();
    expect(screen.getByText("doc_empty_name")).toBeInTheDocument();

    // 3. Stage 1 token deltas stream live with amber pending-verification badge,
    //    file_name hint from evidence (still unverified!), and safe escaping
    emit("stage", {
      stage: "synthesizing",
      label: "正在基于已验证证据生成回答...",
      detail: {},
      elapsed_ms: 210,
    });
    emit("token", { delta: "短玻纤通过界面", stage: "synthesizing", elapsed_ms: 240 });
    emit("token", {
      delta: "剪切传递载荷 [doc_p1|blk_ev_1|p.5]。<script>alert(1)</script>",
      stage: "synthesizing",
      elapsed_ms: 280,
    });

    expect(await screen.findByText("机理草稿生成中 · 待二阶段事实核验")).toBeInTheDocument();
    expect(screen.getByText(/短玻纤通过界面剪切传递载荷/)).toBeInTheDocument();
    const liveCiteBtn = container.querySelector(".stream-prose-wrap button.cite-ref-badge");
    expect(liveCiteBtn).not.toBeNull();
    expect(liveCiteBtn?.getAttribute("title")).toContain("PA66_GF_Mechanism.pdf");
    expect(liveCiteBtn).toHaveClass("is-unverified");
    expect(container.querySelector("script")).toBeNull();

    // 4. Transition to verifying stage updates amber badge
    emit("stage", {
      stage: "verifying",
      label: "正在执行二阶段逐句事实核验...",
      detail: {},
      elapsed_ms: 420,
    });
    expect(await screen.findByText("正在执行二阶段逐句事实核验…")).toBeInTheDocument();

    // 5. Done switches to final verification badge & preserves verbatim highlights strip
    emit("done", donePayload);
    ctrl?.close();

    expect(await screen.findByText("已完成二阶段核验 · 已自动纠偏 2 处")).toBeInTheDocument();
    expect(screen.getByText(/原文直摘速览（零改写对照 · 2 条）/)).toBeInTheDocument();
    expect(screen.queryByText("机理草稿生成中 · 待二阶段事实核验")).not.toBeInTheDocument();

    // Clicking verbatim highlight opens EvidenceDrawer
    fireEvent.click(screen.getByText(/原文直摘速览（零改写对照 · 2 条）/));
    fireEvent.click(
      screen.getByText("Short glass fibers transfer stress across the PA66 matrix interface."),
    );
    const dialog = await screen.findByRole("dialog");
    expect((await within(dialog).findAllByText("PA66_GF_Mechanism.pdf")).length).toBeGreaterThanOrEqual(1);
  });

  it("displays verified_pass, verified_patched (0 count without fabricating 1), fallback, and fast-mode verification status badges accurately", async () => {
    let callIdx = 0;
    const makeModeB = (status: string, extra: Record<string, unknown> = {}) => ({
      query: `测试 ${status}`,
      route: {
        mode: "B",
        triggered_mode_a: false,
        trigger_reasons: ["mechanism_intent"],
        has_mechanism_intent: true,
        routing_enabled: true,
      },
      abstained: false,
      abstention_reason: null,
      answer_text: "",
      structured_answer_text: null,
      mechanism_answer_text: `核验状态测试文本：${status}`,
      citations: [],
      warnings: [],
      verification_status: status,
      ...extra,
      query_response: {
        query: `测试 ${status}`,
        route: {
          mode: "B",
          triggered_mode_a: false,
          trigger_reasons: ["mechanism_intent"],
          has_mechanism_intent: true,
          routing_enabled: true,
        },
        abstained: false,
        abstention_reason: null,
        experiment_id: "E4b",
        gated_structured_facts: null,
        supplementary_context: [],
        mechanism_context: [],
      },
    });

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        callIdx += 1;
        const payload =
          callIdx === 1
            ? makeModeB("verified_pass")
            : callIdx === 2
              ? makeModeB("verified_patched", { verification_patch_count: 0 })
              : callIdx === 3
                ? makeModeB("fallback")
                : makeModeB("skipped");
        return sseRes([{ event: "done", data: payload }]);
      }
      return jsonRes({}, 404);
    });

    renderPortal("/");
    const input = screen.getByLabelText("输入材料问题");

    fireEvent.change(input, { target: { value: "pass test" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    expect(await screen.findByText("已通过二阶段事实核验")).toBeInTheDocument();

    fireEvent.change(input, { target: { value: "patched zero test" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    expect(await screen.findByText("已完成二阶段核验 · 已自动纠偏")).toBeInTheDocument();
    expect(screen.queryByText(/已自动纠偏 1 处/)).not.toBeInTheDocument();
    expect(screen.queryByText(/已自动纠偏 0 处/)).not.toBeInTheDocument();

    fireEvent.change(input, { target: { value: "fallback test" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    expect(await screen.findByText("二阶段核验回退 · 请核对原文引用")).toBeInTheDocument();

    fireEvent.change(input, { target: { value: "skipped test" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    expect(await screen.findByText("快速模式 · 未执行二阶段核验")).toBeInTheDocument();
  });

  it("guards missing elapsed_ms against NaN and preserves completed highlights when a follow-up query is cancelled", async () => {
    let callIdx = 0;
    let cancelStreamCtrl: ReadableStreamDefaultController<Uint8Array> | undefined;
    const encoder = new TextEncoder();

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        callIdx += 1;
        if (callIdx === 1) {
          return sseRes([
            {
              event: "evidence",
              data: {
                highlights: [
                  {
                    doc_id: "doc_keep",
                    block_id: "blk_keep",
                    page_no: 3,
                    file_name: "keep_highlights.pdf",
                    evidence_role: "literature_text",
                    excerpt: "Preserved excerpt after follow-up cancel.",
                  },
                ],
                elapsed_ms: 40,
              },
            },
            {
              event: "done",
              data: {
                query: "first query",
                route: {
                  mode: "B",
                  triggered_mode_a: false,
                  trigger_reasons: ["mechanism_intent"],
                  has_mechanism_intent: true,
                  routing_enabled: true,
                },
                abstained: false,
                abstention_reason: null,
                answer_text: "",
                structured_answer_text: null,
                mechanism_answer_text: "第一轮回答文本。",
                citations: [],
                warnings: [],
                verification_status: "verified_pass",
                query_response: {
                  query: "first query",
                  route: {
                    mode: "B",
                    triggered_mode_a: false,
                    trigger_reasons: ["mechanism_intent"],
                    has_mechanism_intent: true,
                    routing_enabled: true,
                  },
                  abstained: false,
                  abstention_reason: null,
                  experiment_id: "E4b",
                  gated_structured_facts: null,
                  supplementary_context: [],
                  mechanism_context: [],
                },
              },
            },
          ]);
        }
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            cancelStreamCtrl = controller;
            controller.enqueue(
              encoder.encode(
                `event: structured\ndata: ${JSON.stringify({
                  route: {
                    mode: "A",
                    triggered_mode_a: true,
                    trigger_reasons: ["property_threshold"],
                    has_mechanism_intent: false,
                    routing_enabled: true,
                  },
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
                  structured_answer_text: "no elapsed",
                  citations: [],
                  warnings: [],
                })}\n\n`,
              ),
            );
            init?.signal?.addEventListener("abort", () => {
              try {
                controller.close();
              } catch {
                // ignore
              }
            });
          },
        });
        return new Response(stream, {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        });
      }
      return jsonRes({}, 404);
    });

    renderPortal("/");
    const input = screen.getByLabelText("输入材料问题");

    // Complete first query with highlights
    fireEvent.change(input, { target: { value: "first query" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    expect(await screen.findByText(/原文直摘速览（零改写对照 · 1 条）/)).toBeInTheDocument();

    // Start second query with omitted elapsed_ms, verify no NaN ms, then cancel
    fireEvent.change(input, { target: { value: "second query" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    expect(await screen.findByText("Zytel 70G33L")).toBeInTheDocument();
    expect(screen.queryByText(/NaN/)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /停止等待/ }));
    expect(await screen.findByText(/已停止前端等待/)).toBeInTheDocument();
    // Previous completed query's highlights MUST remain intact!
    expect(screen.getByText(/原文直摘速览（零改写对照 · 1 条）/)).toBeInTheDocument();
    void cancelStreamCtrl;
  });

  it("deduplicates duplicate prop_id rows conservatively, displays dynamic thickness warning, and highlights differing tags", async () => {
    const m2805_16_strict = makeFact({
      prop_id: "prop_2805_16",
      predicate_idx: 0,
      grade_id: "g_2805",
      canonical_grade: "Makrolon 2805",
      polymer_family: "PC",
      property_category: "Flame",
      property_name_std: "ul94_rating",
      raw_value_str: "V-0",
      enum_value_std: "V-0",
      si_unit: "enum",
      si_lower: null,
      si_upper: null,
      match_certainty: "strict_guaranteed",
      conditions: {
        test_standard_raw: "UL 94",
        test_standard_family: "UL 94",
        specimen_code: null,
        condition_state: "unspecified",
        condition_temp_c: null,
        condition_humidity_pct: null,
        condition_load_mpa: null,
        condition_thickness_mm: 1.6,
        condition_frequency_hz: null,
        condition_extra_json: {
          stat_mean_si: 1.0,
          aging_condition: "1000h @ 85°C",
        },
      },
    });
    const m2805_16_overlap_dup = makeFact({
      ...m2805_16_strict,
      predicate_idx: 1,
      match_certainty: "possible_overlap",
    });
    const m2805_30 = makeFact({
      prop_id: "prop_2805_30",
      predicate_idx: 0,
      grade_id: "g_2805",
      canonical_grade: "Makrolon 2805",
      polymer_family: "PC",
      property_category: "Flame",
      property_name_std: "ul94_rating",
      raw_value_str: "V-0",
      enum_value_std: "V-0",
      si_unit: "enum",
      si_lower: null,
      si_upper: null,
      match_certainty: "strict_guaranteed",
      conditions: {
        test_standard_raw: "UL 94",
        test_standard_family: "UL 94",
        specimen_code: null,
        condition_state: "unspecified",
        condition_temp_c: null,
        condition_humidity_pct: null,
        condition_load_mpa: null,
        condition_thickness_mm: 3.0,
        condition_frequency_hz: null,
        condition_extra_json: {},
      },
    });
    const m2405_16 = makeFact({
      prop_id: "prop_2405_16",
      predicate_idx: 0,
      grade_id: "g_2405",
      canonical_grade: "Makrolon 2405",
      polymer_family: "PC",
      property_category: "Flame",
      property_name_std: "ul94_rating",
      raw_value_str: "V-0",
      enum_value_std: "V-0",
      si_unit: "enum",
      si_lower: null,
      si_upper: null,
      match_certainty: "strict_guaranteed",
      conditions: {
        test_standard_raw: "UL 94",
        test_standard_family: "UL 94",
        specimen_code: null,
        condition_state: "unspecified",
        condition_temp_c: null,
        condition_humidity_pct: null,
        condition_load_mpa: null,
        condition_thickness_mm: 1.6,
        condition_frequency_hz: null,
        condition_extra_json: {},
      },
    });

    const payload = {
      query: "PC UL94 V-0",
      route: {
        mode: "A",
        triggered_mode_a: true,
        trigger_reasons: ["enum_constraint"],
        has_mechanism_intent: false,
        routing_enabled: true,
      },
      abstained: false,
      abstention_reason: null,
      answer_text: "",
      structured_answer_text: "命中 3 条 UL94 事实",
      mechanism_answer_text: null,
      citations: [],
      warnings: [],
      query_response: {
        query: "PC UL94 V-0",
        route: {
          mode: "A",
          triggered_mode_a: true,
          trigger_reasons: ["enum_constraint"],
          has_mechanism_intent: false,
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
          multi_condition_bucket_warning: true,
          allowed_block_ids: ["blk_tds_1"],
          buckets: [
            {
              grade_id: "g_2805",
              canonical_grade: "Makrolon 2805",
              property_name_std: "ul94_rating",
              value_role_bucket: "typical_or_nominal",
              conditions: m2805_16_strict.conditions,
              facts: [m2805_16_strict],
              multi_source_values: false,
            },
            {
              grade_id: "g_2805",
              canonical_grade: "Makrolon 2805",
              property_name_std: "ul94_rating",
              value_role_bucket: "typical_or_nominal",
              conditions: m2805_30.conditions,
              facts: [m2805_30],
              multi_source_values: false,
            },
            {
              grade_id: "g_2405",
              canonical_grade: "Makrolon 2405",
              property_name_std: "ul94_rating",
              value_role_bucket: "typical_or_nominal",
              conditions: m2405_16.conditions,
              facts: [m2405_16],
              multi_source_values: false,
            },
          ],
          rows: [m2805_16_strict, m2805_16_overlap_dup, m2805_30, m2405_16],
        },
        supplementary_context: [],
        mechanism_context: [],
      },
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        return sseRes([{ event: "done", data: payload }]);
      }
      if (url.includes("/api/v1/answer")) {
        return jsonRes(payload);
      }
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/");
    fireEvent.change(screen.getByLabelText("输入材料问题"), { target: { value: "PC UL94 V-0" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));

    // Dynamic thickness warning replaces old hardcoded string
    expect(
      await screen.findByText(
        "多条件桶提示：Makrolon 2805 的 UL94 阻燃等级命中不同试样厚度（1.6 mm、3 mm），请勿直接混比。",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/干湿态\/温度\/标准桶/)).not.toBeInTheDocument();

    // 4 input rows deduplicated to 3 unique prop_id rows
    const rows = container.querySelectorAll("tbody tr");
    expect(rows.length).toBe(3);

    // Conservative certainty merge: prop_2805_16 keeps "区间重叠"
    expect(within(rows[0] as HTMLElement).getByText("区间重叠")).toBeInTheDocument();

    // Diff highlighting applies ONLY to Makrolon 2805 thickness pills (NOT Makrolon 2405)
    expect(within(rows[0] as HTMLElement).getByText("1.6 mm")).toHaveClass("cond-tag-diff");
    expect(within(rows[1] as HTMLElement).getByText("3 mm")).toHaveClass("cond-tag-diff");
    expect(within(rows[2] as HTMLElement).getByText("1.6 mm")).not.toHaveClass("cond-tag-diff");

    // Safe extra JSON shown while stat_* hidden
    expect(within(rows[0] as HTMLElement).getByText("老化: 1000h @ 85°C")).toBeInTheDocument();
    expect(container.textContent).not.toContain("stat_mean_si");
  });

  it("renders dynamic multi-condition warning inside live structured streaming preview before done", async () => {
    const encoder = new TextEncoder();
    let ctrl: ReadableStreamDefaultController<Uint8Array> | undefined;
    const emit = (event: string, data: unknown) => {
      ctrl?.enqueue(encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`));
    };

    const row16 = makeFact({
      prop_id: "live_2805_16",
      grade_id: "g_2805",
      canonical_grade: "Makrolon 2805",
      polymer_family: "PC",
      property_category: "Flame",
      property_name_std: "ul94_rating",
      raw_value_str: "V-0",
      enum_value_std: "V-0",
      si_unit: "enum",
      si_lower: null,
      si_upper: null,
      conditions: {
        test_standard_raw: "UL 94",
        test_standard_family: "UL 94",
        specimen_code: null,
        condition_state: "unspecified",
        condition_temp_c: null,
        condition_humidity_pct: null,
        condition_load_mpa: null,
        condition_thickness_mm: 1.6,
        condition_frequency_hz: null,
        condition_extra_json: {},
      },
    });
    const row30 = makeFact({
      ...row16,
      prop_id: "live_2805_30",
      conditions: { ...row16.conditions, condition_thickness_mm: 3.0 },
    });

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            ctrl = controller;
          },
        });
        return new Response(stream, {
          status: 200,
          headers: { "Content-Type": "text/event-stream", "X-Request-ID": "req_live_mc_7f" },
        });
      }
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/");
    fireEvent.change(screen.getByLabelText("输入材料问题"), {
      target: { value: "列出阻燃等级为 UL94 V-0 的 PC 牌号并解释阻燃机理" },
    });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));

    emit("structured", {
      route: {
        mode: "C",
        triggered_mode_a: true,
        trigger_reasons: ["enum_constraint"],
        has_mechanism_intent: true,
        routing_enabled: true,
      },
      gated_structured_facts: {
        abstained: false,
        abstention_reason: null,
        allow_cross_doc_join: false,
        cross_document_synthesis_warning: false,
        multi_source_values: false,
        multi_condition_bucket_warning: true,
        allowed_block_ids: ["blk_tds_1"],
        buckets: [
          {
            grade_id: "g_2805",
            canonical_grade: "Makrolon 2805",
            property_name_std: "ul94_rating",
            value_role_bucket: "typical_or_nominal",
            conditions: row16.conditions,
            facts: [row16],
            multi_source_values: false,
          },
          {
            grade_id: "g_2805",
            canonical_grade: "Makrolon 2805",
            property_name_std: "ul94_rating",
            value_role_bucket: "typical_or_nominal",
            conditions: row30.conditions,
            facts: [row30],
            multi_source_values: false,
          },
        ],
        rows: [row16, row30],
      },
      structured_answer_text: "命中 2 条 UL94 事实",
      citations: [],
      warnings: ["multi_condition_bucket_warning"],
      elapsed_ms: 15.2,
    });

    const preview = await screen.findByLabelText("硬门控先出结果");
    expect(
      within(preview).getByText(
        "多条件桶提示：Makrolon 2805 的 UL94 阻燃等级命中不同试样厚度（1.6 mm、3 mm），请勿直接混比。",
      ),
    ).toBeInTheDocument();
    expect(within(preview).getByText("1.6 mm")).toHaveClass("cond-tag-diff");
    expect(within(preview).getByText("3 mm")).toHaveClass("cond-tag-diff");
    expect(container.querySelector(".stream-preview-shell .warnings-strip")).not.toBeNull();
    ctrl?.close();
  });

  it("renders Chinese abstention_reason and resets hidden condition fields when switching Explorer property", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/query/properties")) {
        return jsonRes({
          abstained: true,
          abstention_reason: "empty_intersection",
          allow_cross_doc_join: false,
          cross_document_synthesis_warning: false,
          multi_source_values: false,
          multi_condition_bucket_warning: false,
          allowed_block_ids: [],
          buckets: [],
          rows: [],
        });
      }
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/explorer");
    await screen.findByText("牌号精确消歧与硬门控筛选");

    // Enter value and trigger empty_intersection abstention
    fireEvent.change(screen.getByLabelText("第 1 条目标数值"), { target: { value: "999" } });
    fireEvent.click(screen.getByRole("button", { name: "执行筛选" }));
    expect(await screen.findByText(/条件交集为空/)).toBeInTheDocument();
    expect(screen.queryByText(/empty_intersection/)).not.toBeInTheDocument();

    // Open condition panel, fill condition_state & condition_temp_c
    const toggleBtn = screen.getByRole("button", { name: /测试条件/ });
    fireEvent.click(toggleBtn);
    const condSelects = container.querySelectorAll(".predicate-cond-grid select");
    const condInputs = container.querySelectorAll(".predicate-cond-grid input[type='number']");
    const stateSelect = condSelects[0] as HTMLSelectElement;
    const tempInput = condInputs[0] as HTMLInputElement;

    fireEvent.change(stateSelect, { target: { value: "dry" } });
    fireEvent.change(tempInput, { target: { value: "23" } });
    expect(screen.getByRole("button", { name: /测试条件 \(2\)/ })).toBeInTheDocument();

    // Switch property -> hidden condition fields auto-reset
    fireEvent.change(screen.getByLabelText("第 1 条标准物性"), {
      target: { value: "tensile_modulus" },
    });
    expect(stateSelect.value).toBe("");
    expect(tempInput.value).toBe("");
    expect(screen.queryByRole("button", { name: /测试条件 \(/ })).not.toBeInTheDocument();
  });

  it("does not include hardcoded BASF-Bench manufacturer suggestions in CatalogPage", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/catalog/documents")) {
        return jsonRes({ scope_tag: "public", total: 0, limit: 20, offset: 0, items: [] });
      }
      if (url.includes("/api/v1/catalog/grades")) {
        return jsonRes({
          scope_tag: "public",
          total: 1,
          limit: 20,
          offset: 0,
          items: [
            {
              grade_id: "g_1",
              canonical_grade: "Zytel 70G33L",
              polymer_family: "PA66",
              manufacturer: "DuPont",
              base_grade_code: "70G33L",
              color_variant_code: null,
              document_count: 1,
              searchable_property_count: 15,
            },
          ],
        });
      }
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/catalog");
    fireEvent.click(screen.getByRole("tab", { name: "牌号目录" }));
    expect(await screen.findByText("Zytel 70G33L")).toBeInTheDocument();

    const datalist = container.querySelector("#catalog-manufacturer-suggestions");
    expect(datalist).not.toBeNull();
    const optionValues = Array.from(datalist!.querySelectorAll("option")).map((o) => o.value);
    expect(optionValues).not.toContain("BASF-Bench");
    expect(optionValues).toContain("DuPont");
  });

  it("renders AppShell topbar readiness popover in natural Chinese and keeps mono only on scope value", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      return jsonRes({}, 404);
    });

    renderPortal("/");
    const readyBtn = await screen.findByRole("button", { name: "服务就绪" });
    const credBtn = screen.getByRole("button", { name: /凭证与作用域/ });
    expect(credBtn).not.toHaveClass("mono");
    expect(credBtn.querySelector(".top-pill-scope-val")).toHaveClass("mono");

    fireEvent.click(readyBtn);
    const pop = await screen.findByRole("dialog", { name: "系统就绪详情" });
    expect(within(pop).getByText("服务就绪")).toBeInTheDocument();
    expect(within(pop).getByText("待同步队列")).toBeInTheDocument();
    expect(within(pop).getByText("0（已同步）")).toBeInTheDocument();
    expect(within(pop).getByText("就绪探针 · /readyz")).toBeInTheDocument();
    expect(pop.textContent).not.toContain("Ready");
    expect(pop.textContent).not.toContain("零值");
  });

  it("renders IntegrationsPage 4 protocol cards directly inside .proto-grid in natural DOM order", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/integrations");
    expect(await screen.findByText("REST OpenAPI")).toBeInTheDocument();
    expect(container.querySelector(".proto-col")).toBeNull();

    const cards = Array.from(container.querySelectorAll(".proto-grid > .proto-card"));
    expect(cards.length).toBe(4);
    const titles = cards.map((card) => card.querySelector(".proto-title")?.textContent?.trim());
    expect(titles).toEqual([
      "REST OpenAPI",
      "Streamable HTTP MCP",
      "本地 stdio MCP",
      "OpenAI 兼容入口 (/v1/*)",
    ]);
    expect(cards[0]).toHaveClass("proto-card-wide");
    expect(cards[1]).toHaveClass("proto-card-wide");
  });

  it("renders neutral card mapping metadata without warning and shows conflict_group_id for unapproved audits", async () => {
    const modeAPayload = {
      query: "卡片溯源测试",
      route: {
        mode: "A",
        triggered_mode_a: true,
        trigger_reasons: ["exact_grade_lookup"],
        has_mechanism_intent: false,
        routing_enabled: true,
      },
      abstained: false,
      abstention_reason: null,
      answer_text: "",
      structured_answer_text: "命中 2 条事实",
      mechanism_answer_text: null,
      citations: [],
      warnings: [],
      query_response: {
        query: "卡片溯源测试",
        route: {
          mode: "A",
          triggered_mode_a: true,
          trigger_reasons: ["exact_grade_lookup"],
          has_mechanism_intent: false,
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
          allowed_block_ids: ["card_blk_1", "audit_blk_2"],
          buckets: [],
          rows: [
            makeFact({
              prop_id: "prop_card_1",
              block_id: "card_blk_1",
              citation: { ...makeFact().citation, block_id: "card_blk_1" },
            }),
            makeFact({
              prop_id: "prop_audit_2",
              block_id: "audit_blk_2",
              canonical_grade: "Zytel 70G33L Audit",
              citation: { ...makeFact().citation, block_id: "audit_blk_2" },
            }),
          ],
        },
        supplementary_context: [],
        mechanism_context: [],
      },
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        return sseRes([{ event: "done", data: modeAPayload }]);
      }
      if (url.includes("/api/v1/evidence/card_blk_1")) {
        return jsonRes({
          found: true,
          reason: null,
          block_id: "card_blk_1",
          doc_id: "doc_tds_1",
          doc_revision: "rev1",
          is_latest_revision: true,
          doc_type: "TDS",
          polymer_family: "PA66",
          manufacturer: "DuPont",
          scope_tag: "public",
          file_name: "Zytel_70G33L_TDS.pdf",
          source_url: null,
          parser_fingerprint: "mineru_v1",
          parse_status: "ready_for_index",
          is_active_parse: true,
          page_no: 2,
          page_span: [2],
          block_type: "property_card",
          section_path: "Mechanical",
          bbox: null,
          content_text: "Card summary",
          content_html: null,
          content_latex: null,
          table_grid_json: null,
          linked_footnote_ids: [],
          linked_footnote_text: null,
          is_cross_page_merged: false,
          merge_audit_json: null,
          property_fact: makeFact({ prop_id: "prop_card_1", block_id: "card_blk_1" }),
          property_audit: {
            card_chunk_id: "chunk_card_001",
            backing_block_id: "blk_table_origin_9",
          },
        });
      }
      if (url.includes("/api/v1/evidence/audit_blk_2")) {
        return jsonRes({
          found: true,
          reason: null,
          block_id: "audit_blk_2",
          doc_id: "doc_tds_1",
          doc_revision: "rev1",
          is_latest_revision: false,
          doc_type: "TDS",
          polymer_family: "PA66",
          manufacturer: "DuPont",
          scope_tag: "public",
          file_name: "Zytel_70G33L_TDS.pdf",
          source_url: null,
          parser_fingerprint: "mineru_v1",
          parse_status: "ready_for_index",
          is_active_parse: true,
          page_no: 3,
          page_span: [3],
          block_type: "table",
          section_path: "Mechanical",
          bbox: null,
          content_text: "Audit block",
          content_html: null,
          content_latex: null,
          table_grid_json: null,
          linked_footnote_ids: [],
          linked_footnote_text: null,
          is_cross_page_merged: false,
          merge_audit_json: null,
          property_fact: null,
          property_audit: {
            prop_id: "prop_audit_2",
            review_status: "pending_review",
            trust_level: "model_extracted",
            conflict_group_id: "cfg_99",
            is_latest_revision: false,
            doc_revision: "rev0",
            value_role: "typical",
          },
        });
      }
      return jsonRes({}, 404);
    });

    renderPortal("/");
    fireEvent.change(screen.getByLabelText("输入材料问题"), { target: { value: "卡片溯源测试" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    const table = await screen.findByRole("table");
    const traceBtns = within(table).getAllByRole("button", { name: /溯源/ });

    // Card mapping audit -> neutral section, NO yellow warning
    fireEvent.click(traceBtns[0]);
    let dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("卡片溯源映射")).toBeInTheDocument();
    expect(within(dialog).getByText("chunk_card_001")).toBeInTheDocument();
    expect(within(dialog).getByText("blk_table_origin_9")).toBeInTheDocument();
    expect(within(dialog).queryByText(/口径未确认/)).not.toBeInTheDocument();
    expect(within(dialog).queryByText("未放行审核记录")).not.toBeInTheDocument();
    fireEvent.keyDown(window, { key: "Escape" });

    // Hidden unapproved audit -> yellow warning + backend fields
    fireEvent.click(traceBtns[1]);
    dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("未放行审核记录")).toBeInTheDocument();
    expect(within(dialog).getByText(/口径未确认/)).toBeInTheDocument();
    expect(within(dialog).getByText("cfg_99")).toBeInTheDocument();
    expect(within(dialog).getByText("待复核")).toBeInTheDocument();
    expect(within(dialog).getByText("模型抽取")).toBeInTheDocument();
    expect(within(dialog).getByText("历史版次")).toBeInTheDocument();
    expect(within(dialog).getByText("典型值")).toBeInTheDocument();
  });

  it("clears qaHistory when API key changes or is cleared even if scope stays public", async () => {
    setStoredApiKey("pkb_initial_key");
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        return sseRes([
          {
            event: "done",
            data: {
              query: "需随凭证清理的历史提问",
              route: {
                mode: "B",
                triggered_mode_a: false,
                trigger_reasons: ["mechanism_intent"],
                has_mechanism_intent: true,
                routing_enabled: true,
              },
              abstained: false,
              abstention_reason: null,
              answer_text: "",
              structured_answer_text: null,
              mechanism_answer_text: "历史回答内容。",
              citations: [],
              warnings: [],
              query_response: {
                query: "需随凭证清理的历史提问",
                route: {
                  mode: "B",
                  triggered_mode_a: false,
                  trigger_reasons: ["mechanism_intent"],
                  has_mechanism_intent: true,
                  routing_enabled: true,
                },
                abstained: false,
                abstention_reason: null,
                experiment_id: "E4b",
                gated_structured_facts: null,
                supplementary_context: [],
                mechanism_context: [],
              },
            },
          },
        ]);
      }
      return jsonRes({}, 404);
    });

    renderPortal("/");
    fireEvent.change(screen.getByLabelText("输入材料问题"), {
      target: { value: "需随凭证清理的历史提问" },
    });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    expect(await screen.findByText("本页历史 (1)")).toBeInTheDocument();

    // Open credential modal and clear API key while keeping scope === "public"
    fireEvent.click(screen.getByRole("button", { name: /凭证与作用域/ }));
    await screen.findByRole("dialog", { name: "访问凭证与作用域" });
    fireEvent.click(screen.getByRole("button", { name: "清除凭证并重置为 public" }));

    expect(await screen.findByText("本页历史 (0)")).toBeInTheDocument();
  });

  it("W8-06: EvidenceDrawer attaches trailing formula blocks inside 原文内容 and collapses remaining adjacent_blocks", async () => {
    const eq2 =
      "$$\nm _ {\\mathrm{MC1}} = \\frac {9 (W _ {2} - W _ {1})}{W _ {\\text {总}}} \\times 100 \\%\\tag{2}\n$$";
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        return sseRes([
          {
            event: "done",
            data: {
              query: "微胶囊实际浓度公式",
              route: {
                mode: "B",
                triggered_mode_a: false,
                trigger_reasons: ["mechanism_intent"],
                has_mechanism_intent: true,
                routing_enabled: true,
              },
              abstained: false,
              abstention_reason: null,
              answer_text: "",
              structured_answer_text: null,
              mechanism_answer_text: "请参见公式 (2) [doc_mc|blk_mc_46|p.5]。",
              citations: [
                {
                  doc_id: "doc_mc",
                  block_id: "blk_mc_46",
                  page_no: 5,
                  evidence_role: "literature_text",
                  verified: true,
                  file_name: "Microcapsule_Epoxy.pdf",
                },
              ],
              warnings: [],
              query_response: {
                query: "微胶囊实际浓度公式",
                route: {
                  mode: "B",
                  triggered_mode_a: false,
                  trigger_reasons: ["mechanism_intent"],
                  has_mechanism_intent: true,
                  routing_enabled: true,
                },
                abstained: false,
                abstention_reason: null,
                experiment_id: "E4b",
                gated_structured_facts: null,
                supplementary_context: [],
                mechanism_context: [],
              },
            },
          },
        ]);
      }
      if (url.includes("/api/v1/evidence/blk_mc_46")) {
        return jsonRes({
          found: true,
          reason: null,
          block_id: "blk_mc_46",
          doc_id: "doc_mc",
          doc_revision: "rev1",
          is_latest_revision: true,
          doc_type: "PAPER",
          polymer_family: "EPOXY",
          manufacturer: null,
          scope_tag: "public",
          file_name: "Microcapsule_Epoxy.pdf",
          source_url: null,
          parser_fingerprint: "mineru_v1",
          parse_status: "ready_for_index",
          is_active_parse: true,
          page_no: 5,
          page_span: [5],
          block_type: "text",
          section_path: "2.3 表征",
          bbox: null,
          content_text:
            "近似计算复合材料中微胶囊的实际浓度 ($m_{\\mathrm{MC1}}$)<sup>1-2</sup>:",
          content_html: null,
          content_latex: null,
          table_grid_json: null,
          linked_footnote_ids: [],
          linked_footnote_text: null,
          is_cross_page_merged: false,
          merge_audit_json: null,
          property_fact: null,
          property_audit: null,
          adjacent_blocks: [
            {
              relation: "prev",
              block_id: "blk_mc_45",
              block_type: "text",
              page_no: 5,
              reading_order_idx: 45,
              content_text: "称量不含微胶囊的预浸料质量为 $W_1$。",
              content_latex: null,
            },
            {
              relation: "next",
              block_id: "blk_mc_47",
              block_type: "formula",
              page_no: 5,
              reading_order_idx: 47,
              content_text: eq2,
              content_latex: eq2,
            },
            {
              relation: "next",
              block_id: "blk_mc_48",
              block_type: "text",
              page_no: 5,
              reading_order_idx: 48,
              content_text: "其中，$W_{\\text{总}}$ 为复合材料总质量。",
              content_latex: null,
            },
          ],
        });
      }
      return jsonRes({}, 404);
    });

    renderPortal("/");
    fireEvent.change(screen.getByLabelText("输入材料问题"), {
      target: { value: "微胶囊实际浓度公式" },
    });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));

    const refBtn = await screen.findByRole("button", { name: /引用 \[1\]：Microcapsule_Epoxy\.pdf/ });
    fireEvent.click(refBtn);

    const dialog = await screen.findByRole("dialog");
    // Wait for drawer content to load
    await within(dialog).findByText("原文内容");

    // Trailing formula block idx 47 is attached inside 原文内容's .drawer-text-box
    const attached = dialog.querySelector(".drawer-text-box .drawer-attached-formula");
    expect(attached).not.toBeNull();
    expect(attached?.querySelector(".math-display.has-tag")).not.toBeNull();
    expect(attached?.querySelector(".math-tag")?.textContent).toBe("(2)");
    expect(attached?.querySelector(".math-frac-den")?.textContent).toBe("W总");
    expect(attached?.textContent).not.toContain("\\tag");

    // Inline <sup>1-2</sup> rendered inside main content
    expect(dialog.querySelector(".drawer-text-box sup.text-sup")?.textContent).toBe("1-2");

    // Remaining adjacent_blocks (idx 45 prev + idx 48 next) rendered in collapsed details
    const adjSummary = within(dialog).getByText("查看相邻上下文段落（2 条）");
    const adjDetails = adjSummary.closest("details") as HTMLDetailsElement | null;
    expect(adjDetails).not.toBeNull();
    expect(adjDetails?.open).toBe(false);
    expect(within(adjDetails!).getByText("前文")).toBeInTheDocument();
    expect(within(adjDetails!).getByText("后文")).toBeInTheDocument();
    expect(adjDetails?.textContent).toContain("称量不含微胶囊的预浸料质量为 W1。");
    expect(adjDetails?.textContent).toContain("其中，W总 为复合材料总质量。");
  });

  it("P1-4 / P2-1 / P2-5: rejects non-contiguous formula blocks, falls back past empty content_text, and wraps embedded $$ safely", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        return sseRes([
          {
            event: "done",
            data: {
              query: "非连续公式与空文本回退测试",
              route: {
                mode: "B",
                triggered_mode_a: false,
                trigger_reasons: ["mechanism_intent"],
                has_mechanism_intent: true,
                routing_enabled: true,
              },
              abstained: false,
              abstention_reason: null,
              answer_text: "",
              structured_answer_text: null,
              mechanism_answer_text: "参考 [doc_gap|blk_gap_46|p.5]。",
              citations: [
                {
                  doc_id: "doc_gap",
                  block_id: "blk_gap_46",
                  page_no: 5,
                  evidence_role: "literature_text",
                  verified: true,
                  file_name: "Gap_Test.pdf",
                },
              ],
              warnings: [],
              query_response: {
                query: "非连续公式与空文本回退测试",
                route: {
                  mode: "B",
                  triggered_mode_a: false,
                  trigger_reasons: ["mechanism_intent"],
                  has_mechanism_intent: true,
                  routing_enabled: true,
                },
                abstained: false,
                abstention_reason: null,
                experiment_id: "E4b",
                gated_structured_facts: null,
                supplementary_context: [],
                mechanism_context: [],
              },
            },
          },
        ]);
      }
      if (url.includes("/api/v1/evidence/blk_gap_46")) {
        return jsonRes({
          found: true,
          reason: null,
          block_id: "blk_gap_46",
          doc_id: "doc_gap",
          doc_revision: "rev1",
          is_latest_revision: true,
          doc_type: "PAPER",
          polymer_family: "EPOXY",
          manufacturer: null,
          scope_tag: "public",
          file_name: "Gap_Test.pdf",
          source_url: null,
          parser_fingerprint: "mineru_v1",
          parse_status: "ready_for_index",
          is_active_parse: true,
          page_no: 5,
          page_span: [5],
          reading_order_idx: 46,
          block_type: "text",
          section_path: "2.4 测试",
          bbox: null,
          content_text: "",
          content_html: null,
          content_latex: "$T_{\\mathrm{g}} = 180\\ ^\\circ\\mathrm{C}$",
          table_grid_json: null,
          linked_footnote_ids: [],
          linked_footnote_text: null,
          is_cross_page_merged: false,
          merge_audit_json: null,
          property_fact: null,
          property_audit: null,
          adjacent_blocks: [
            {
              relation: "next",
              block_id: "blk_gap_48",
              block_type: "formula",
              page_no: 5,
              reading_order_idx: 48,
              content_text: "ignored-text",
              content_latex: "",
            },
          ],
        });
      }
      return jsonRes({}, 404);
    });

    renderPortal("/");
    fireEvent.change(screen.getByLabelText("输入材料问题"), {
      target: { value: "非连续公式与空文本回退测试" },
    });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));

    const refBtn = await screen.findByRole("button", { name: /引用 \[1\]：Gap_Test\.pdf/ });
    fireEvent.click(refBtn);

    const dialog = await screen.findByRole("dialog");
    await within(dialog).findByText("原文内容");

    // P2-1: empty content_text "" falls back to content_latex
    const mainBox = dialog.querySelector(".drawer-text-box");
    expect(mainBox?.textContent).toContain("Tg = 180 °C");

    // P1-4: reading_order_idx 48 is NOT contiguous with anchor 46 -> NOT attached
    expect(dialog.querySelector(".drawer-attached-formula")).toBeNull();

    // Formula stays in collapsed adjacent_blocks, and empty content_latex "" falls back to content_text
    const adjSummary = within(dialog).getByText("查看相邻上下文段落（1 条）");
    const adjDetails = adjSummary.closest("details") as HTMLDetailsElement | null;
    expect(adjDetails).not.toBeNull();
    expect(adjDetails?.open).toBe(false);
    expect(adjDetails?.textContent).toContain("ignored-text");
  });

  it("W8-09: Scheme A keeps 4 primary nav links untouched, manages history/new-search reset & focus, clear button, cross-route navigation, and EvidenceDrawer id chip + copy", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        return sseRes(
          [
            {
              event: "done",
              data: {
                query: "PA66 结晶度机理",
                route: {
                  mode: "B",
                  triggered_mode_a: false,
                  trigger_reasons: ["mechanism_intent"],
                  has_mechanism_intent: true,
                  routing_enabled: true,
                },
                abstained: false,
                abstention_reason: null,
                answer_text: "",
                structured_answer_text: null,
                mechanism_answer_text: "结晶度与冷却速率相关 [doc_c|blk_copy_42|p.3]。",
                citations: [
                  {
                    doc_id: "doc_c",
                    block_id: "blk_copy_42",
                    page_no: 3,
                    evidence_role: "literature_text",
                    verified: true,
                    file_name: "PA66_Cryst.pdf",
                  },
                ],
                warnings: [],
                query_response: {
                  query: "PA66 结晶度机理",
                  route: {
                    mode: "B",
                    triggered_mode_a: false,
                    trigger_reasons: ["mechanism_intent"],
                    has_mechanism_intent: true,
                    routing_enabled: true,
                  },
                  abstained: false,
                  abstention_reason: null,
                  experiment_id: "E4b",
                  gated_structured_facts: null,
                  supplementary_context: [],
                  mechanism_context: [],
                },
              },
            },
          ],
          { "X-Request-ID": "req_w809" },
        );
      }
      if (url.includes("/api/v1/evidence/blk_copy_42")) {
        return jsonRes({
          found: true,
          reason: null,
          block_id: "blk_copy_42",
          doc_id: "doc_c",
          doc_revision: "rev1",
          is_latest_revision: true,
          doc_type: "PAPER",
          polymer_family: "PA66",
          manufacturer: null,
          scope_tag: "public",
          file_name: "PA66_Cryst.pdf",
          source_url: null,
          parser_fingerprint: "mineru_v1",
          parse_status: "ready_for_index",
          is_active_parse: true,
          page_no: 3,
          page_span: [3],
          block_type: "text",
          section_path: "3.1",
          bbox: null,
          content_text: "冷却速率降低时，球晶尺寸增大。",
          content_html: null,
          content_latex: null,
          table_grid_json: null,
          linked_footnote_ids: [],
          linked_footnote_text: null,
          is_cross_page_merged: false,
          merge_audit_json: null,
          property_fact: null,
          property_audit: null,
        });
      }
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/");

    // 1. Primary workspace nav has strictly 5 links (including 实验与审核) and NO "新建" button;
    //    sidebar command strip sits outside nav.nav-group and before .history-header;
    //    .history-header contains ONLY title + collapse toggle.
    const nav = container.querySelector("nav.nav-group");
    expect(nav).not.toBeNull();
    const navLinks = nav!.querySelectorAll("a.nav-link");
    expect(navLinks).toHaveLength(5);
    expect(nav!.textContent).not.toContain("新建");

    const sidebar = container.querySelector("aside.sidebar");
    const sidebarNewBtn = sidebar?.querySelector("button.sidebar-new-btn") as HTMLButtonElement | null;
    const historyHeader = sidebar?.querySelector(".history-header") as HTMLElement | null;
    expect(sidebarNewBtn).not.toBeNull();
    expect(historyHeader).not.toBeNull();
    expect(nav!.contains(sidebarNewBtn)).toBe(false);
    expect(historyHeader!.contains(sidebarNewBtn)).toBe(false);
    expect(
      Boolean(
        sidebarNewBtn &&
          historyHeader &&
          sidebarNewBtn.compareDocumentPosition(historyHeader) & Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
    expect(historyHeader!.querySelectorAll("button")).toHaveLength(1);
    expect(historyHeader!.textContent).toContain("本页历史 (0)");
    expect(historyHeader!.textContent).toContain("收起");
    expect(historyHeader!.textContent).not.toContain("新建");

    // Collapsing history hides .history-list while .sidebar-new-btn remains visible and enabled
    fireEvent.click(within(historyHeader!).getByRole("button", { name: "收起" }));
    expect(sidebar?.querySelector(".history-list")).toBeNull();
    expect(sidebarNewBtn).toBeVisible();
    expect(sidebarNewBtn).not.toBeDisabled();
    fireEvent.click(within(historyHeader!).getByRole("button", { name: "展开" }));
    expect(sidebar?.querySelector(".history-list")).not.toBeNull();

    // 2. Initially no page-lead "新建检索" button and no "清空" button
    expect(screen.queryByRole("button", { name: "新建检索窗口" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "清空" })).not.toBeInTheDocument();

    // 3. Typing shows "清空", clicking "清空" clears only textarea
    const textarea = screen.getByLabelText("输入材料问题") as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "临时草稿内容" } });
    fireEvent.click(screen.getByRole("button", { name: "清空" }));
    expect(textarea).toHaveValue("");
    expect(screen.queryByRole("button", { name: "清空" })).not.toBeInTheDocument();

    // 4. Submit Q&A -> live answer does NOT show "历史记录" badge, shows page-lead "新建检索"
    fireEvent.change(textarea, { target: { value: "PA66 结晶度机理" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    expect(await screen.findByText(/结晶度与冷却速率相关/)).toBeInTheDocument();
    expect(screen.queryByText("历史记录")).not.toBeInTheDocument();
    expect(screen.getByText("本页历史 (1)")).toBeInTheDocument();

    // Main canvas .qa-new-btn sits inside .page-lead-split > .page-lead-actions alongside .page-lead-copy
    const leadSplit = container.querySelector(".page-lead.page-lead-split");
    const leadCopy = leadSplit?.querySelector(".page-lead-copy");
    const leadActions = leadSplit?.querySelector(".page-lead-actions");
    const qaNewBtn = leadActions?.querySelector("button.qa-new-btn");
    expect(leadSplit).not.toBeNull();
    expect(leadCopy?.querySelector(".lead-kicker")).not.toBeNull();
    expect(leadCopy?.querySelector("h2.page-h1")).not.toBeNull();
    expect(leadCopy?.querySelector("p.page-desc")).not.toBeNull();
    expect(qaNewBtn).not.toBeNull();
    expect(qaNewBtn).toHaveAttribute("aria-label", "新建检索窗口");

    // 5. EvidenceDrawer displays kicker label, id chip, and working copy button
    fireEvent.click(screen.getByRole("button", { name: /引用 \[1\]：PA66_Cryst\.pdf/ }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog.querySelector(".drawer-kicker-label")?.textContent).toBe("原文证据溯源");
    expect(dialog.querySelector(".drawer-id-chip")?.textContent).toBe("blk_copy_42");
    fireEvent.click(within(dialog).getByRole("button", { name: "复制证据块编号" }));
    await waitFor(() => {
      expect(writeText).toHaveBeenCalledWith("blk_copy_42");
      expect(within(dialog).getByText("已复制")).toBeInTheDocument();
    });
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    // 6. Click page-lead "新建检索" -> clears result & input, preserves history, focuses textarea
    fireEvent.click(screen.getByRole("button", { name: "新建检索窗口" }));
    expect(screen.queryByText(/结晶度与冷却速率相关/)).not.toBeInTheDocument();
    expect(textarea).toHaveValue("");
    expect(document.activeElement).toBe(textarea);
    expect(screen.getByText("本页历史 (1)")).toBeInTheDocument();

    // 7. Click saved history item -> shows saved answer + "历史记录" badge + page-lead "新建检索"
    fireEvent.click(screen.getByRole("button", { name: "PA66 结晶度机理" }));
    expect(await screen.findByText(/结晶度与冷却速率相关/)).toBeInTheDocument();
    expect(screen.getByText("历史记录")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "新建检索窗口" })).toBeInTheDocument();

    // 8. Navigate to /explorer then click sidebar command strip "新建检索" -> navigates to / with clean state & focus
    fireEvent.click(within(nav as HTMLElement).getByRole("link", { name: "牌号与物性筛选" }));
    expect(await screen.findByRole("heading", { name: "牌号与物性筛选" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "新建检索" }));
    const freshTextarea = (await screen.findByLabelText("输入材料问题")) as HTMLTextAreaElement;
    expect(freshTextarea).toHaveValue("");
    expect(document.activeElement).toBe(freshTextarea);
    expect(screen.queryByText(/结晶度与冷却速率相关/)).not.toBeInTheDocument();
    expect(screen.getByText("本页历史 (1)")).toBeInTheDocument();

    // 9. P1-1 regression: qaFocusNonce is consumed so normal nav back to / does NOT steal focus
    fireEvent.click(within(nav as HTMLElement).getByRole("link", { name: "牌号与物性筛选" }));
    expect(await screen.findByRole("heading", { name: "牌号与物性筛选" })).toBeInTheDocument();
    fireEvent.click(within(nav as HTMLElement).getByRole("link", { name: "智能问答" }));
    const returnedTextarea = (await screen.findByLabelText("输入材料问题")) as HTMLTextAreaElement;
    expect(document.activeElement).not.toBe(returnedTextarea);

    // 10. P1-1 regression: clicking a history item from /explorer navigates to / WITHOUT stealing focus
    fireEvent.click(within(nav as HTMLElement).getByRole("link", { name: "牌号与物性筛选" }));
    expect(await screen.findByRole("heading", { name: "牌号与物性筛选" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "PA66 结晶度机理" }));
    expect(await screen.findByText(/结晶度与冷却速率相关/)).toBeInTheDocument();
    expect(screen.getByText("历史记录")).toBeInTheDocument();
    expect(document.activeElement).not.toBe(document.getElementById("qa-query-input"));
  });

  it("W8-10: disables sidebar command strip while qaRunning and shows qa-new-btn to reset qaError state", async () => {
    let rejectRequest: ((reason?: unknown) => void) | undefined;
    vi.spyOn(globalThis, "fetch").mockImplementation((input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return Promise.resolve(jsonRes(READY_PAYLOAD));
      if (url.includes("/api/v1/catalog/overview")) return Promise.resolve(jsonRes(OVERVIEW_PAYLOAD));
      if (url.includes("/api/v1/answer")) {
        return new Promise((_resolve, reject) => {
          rejectRequest = reject;
          init?.signal?.addEventListener("abort", () => {
            reject(new DOMException("Aborted", "AbortError"));
          });
        });
      }
      return Promise.resolve(jsonRes({}, 404));
    });

    renderPortal("/");
    const sidebarNewBtn = screen.getByRole("button", { name: "新建检索" });
    expect(sidebarNewBtn).not.toBeDisabled();

    // Start in-flight Q&A -> sidebar command strip is disabled while running
    const textarea = screen.getByLabelText("输入材料问题") as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "触发失败的查询" } });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));
    expect(await screen.findByRole("button", { name: /停止等待/ })).toBeInTheDocument();
    expect(sidebarNewBtn).toBeDisabled();

    // Fail the request -> qaError renders and .qa-new-btn appears to reset error state
    rejectRequest?.(new TypeError("Failed to fetch"));
    expect(await screen.findByRole("button", { name: "新建检索窗口" })).toBeInTheDocument();
    expect(sidebarNewBtn).not.toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: "新建检索窗口" }));
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "新建检索窗口" })).not.toBeInTheDocument();
    });
    expect(textarea).toHaveValue("");
    expect(document.activeElement).toBe(textarea);
  });

  it("Wave 11.2: supports 5th nav link to /workbench and Catalog review CTA to /workbench?tab=review", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/catalog/documents")) {
        return jsonRes({ scope_tag: "public", total: 0, limit: 20, offset: 0, items: [] });
      }
      if (url.includes("/api/v1/projects")) {
        return jsonRes({ caller_scope_filter: "public", projects: [] });
      }
      if (url.includes("/api/v1/review/queue")) {
        return jsonRes({ scope_tag: "public", status: "open", total: 0, limit: 20, offset: 0, items: [] });
      }
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/catalog");
    const nav = container.querySelector("nav.nav-group")!;
    const wbLink = within(nav as HTMLElement).getByRole("link", { name: "实验与审核" });
    expect(wbLink).toHaveAttribute("href", "/workbench");

    // Click Catalog "待人工复核" metric cell -> navigates to /workbench?tab=review
    const reviewCta = await screen.findByRole("button", { name: /待人工复核/ });
    fireEvent.click(reviewCta);

    expect(await screen.findByRole("heading", { name: "实验与审核工作台" })).toBeInTheDocument();
    const reviewTab = screen.getByRole("tab", { name: /人工审核工作台/ });
    expect(reviewTab).toHaveAttribute("aria-selected", "true");
    expect(within(reviewTab).getByText("14")).toBeInTheDocument();
  });

  it("Wave 11.2: Q&A renders resolved_query banner, Near-Miss table, Pareto badge, feedback bar, and PDF red-box SVG highlight", async () => {
    const origCreateUrl = URL.createObjectURL;
    const origRevokeUrl = URL.revokeObjectURL;
    const createObjectUrlSpy = vi.fn(() => "blob:mock-pdf-page");
    const revokeObjectUrlSpy = vi.fn();
    URL.createObjectURL = createObjectUrlSpy;
    URL.revokeObjectURL = revokeObjectUrlSpy;
    try {

    let feedbackBody: Record<string, unknown> | null = null;

    const qaPayload = {
      query: "它们的拉伸强度和缺口冲击",
      resolved_query: "PA66 牌号的干态拉伸强度与缺口冲击强度",
      route: {
        mode: "A",
        triggered_mode_a: true,
        trigger_reasons: ["multi_property_filter"],
        has_mechanism_intent: false,
        routing_enabled: true,
      },
      abstained: false,
      abstention_reason: null,
      answer_text: "",
      structured_answer_text: "命中 1 个 Pareto 最优牌号。",
      mechanism_answer_text: null,
      citations: [
        {
          doc_id: "doc_tds_1",
          block_id: "blk_tds_1",
          page_no: 2,
          evidence_role: "gated_structured_fact",
          verified: true,
          file_name: "Zytel_70G33L_TDS.pdf",
        },
      ],
      warnings: [],
      query_response: {
        query: "它们的拉伸强度和缺口冲击",
        route: {
          mode: "A",
          triggered_mode_a: true,
          trigger_reasons: ["multi_property_filter"],
          has_mechanism_intent: false,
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
          pareto_grade_ids: ["g_70g33l"],
          near_miss_candidates: [
            {
              grade_id: "g_near_1",
              canonical_grade: "Ultramid A3EG5",
              polymer_family: "PA66",
              manufacturer: "BASF",
              satisfied_count: 1,
              total_predicates: 2,
              gaps: [
                {
                  property_name_std: "tensile_strength",
                  actual_display: "185 MPa",
                  target_display: ">= 195 MPa",
                  met: false,
                  delta_pct: -5.1,
                },
              ],
            },
          ],
          rows: [makeFact()],
        },
        supplementary_context: [],
        mechanism_context: [],
      },
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer/stream")) {
        return sseRes([{ event: "done", data: qaPayload }], { "X-Request-ID": "req_w112_qa" });
      }
      if (url.includes("/api/v1/feedback") && init?.method === "POST") {
        feedbackBody = JSON.parse(String(init.body));
        return jsonRes({
          feedback_id: 77,
          created_at: "2026-06-01T10:00:00Z",
          scope_tag: "public",
          rating: feedbackBody?.rating ?? "up",
          request_id: "req_w112_qa",
        });
      }
      if (url.includes("/api/v1/evidence/blk_tds_1/page-image")) {
        return new Response(new Blob(["png-bytes"], { type: "image/png" }), {
          status: 200,
          headers: {
            "Content-Type": "image/png",
            "X-PDF-Page-No": "2",
            "X-PDF-Page-Count": "5",
            "X-PDF-Page-Width": "1000",
            "X-PDF-Page-Height": "1000",
            "X-PDF-BBox-Space": "normalized_1000",
          },
        });
      }
      if (url.includes("/api/v1/evidence/blk_tds_1")) {
        return jsonRes({
          found: true,
          reason: null,
          block_id: "blk_tds_1",
          doc_id: "doc_tds_1",
          doc_revision: "rev1",
          is_latest_revision: true,
          doc_type: "TDS",
          polymer_family: "PA66",
          manufacturer: "DuPont",
          scope_tag: "public",
          file_name: "Zytel_70G33L_TDS.pdf",
          source_url: null,
          parser_fingerprint: "mineru_v1",
          parse_status: "ready_for_index",
          is_active_parse: true,
          page_no: 2,
          page_span: [2],
          block_type: "table",
          section_path: "Mechanical Properties",
          bbox: [{ page: 2, coords: [100, 200, 820, 460] }],
          content_text: "Tensile strength 200 MPa",
          content_html: null,
          content_latex: null,
          table_grid_json: null,
          linked_footnote_ids: [],
          linked_footnote_text: null,
          is_cross_page_merged: false,
          merge_audit_json: null,
          property_fact: null,
          property_audit: null,
        });
      }
      return jsonRes({}, 404);
    });

    renderPortal("/");
    fireEvent.change(screen.getByLabelText("输入材料问题"), {
      target: { value: "它们的拉伸强度和缺口冲击" },
    });
    fireEvent.click(screen.getByRole("button", { name: /发送检索/ }));

    expect(
      await screen.findByText(/系统已结合上文补全为：PA66 牌号的干态拉伸强度与缺口冲击强度/),
    ).toBeInTheDocument();
    expect(screen.getByText("Pareto 最优")).toBeInTheDocument();
    expect(screen.getByText(/相近候选诊断（Near-Miss/)).toBeInTheDocument();
    expect(screen.getByText("Ultramid A3EG5")).toBeInTheDocument();

    // Feedback widget submission
    fireEvent.click(screen.getByRole("button", { name: /有帮助/ }));
    expect(await screen.findByText(/感谢反馈，已记录至当前作用域反馈日志/)).toBeInTheDocument();
    expect(feedbackBody).toMatchObject({ rating: "up", request_id: "req_w112_qa" });

    // Open EvidenceDrawer -> switch to PDF red-box tab -> verify SVG rect highlight
    const tables = screen.getAllByRole("table");
    fireEvent.click(within(tables[0]).getByRole("button", { name: /溯源/ }));
    const dialog = await screen.findByRole("dialog");
    const pdfTab = await within(dialog).findByRole("tab", { name: "原 PDF 页红框定位" });
    fireEvent.click(pdfTab);

    await waitFor(() => {
      const svg = dialog.querySelector("svg.pdf-bbox-svg");
      expect(svg).not.toBeNull();
      const rects = svg!.querySelectorAll("rect");
      expect(rects).toHaveLength(1);
      expect(rects[0].getAttribute("x")).toBe("100");
      expect(rects[0].getAttribute("y")).toBe("200");
      expect(rects[0].getAttribute("width")).toBe("720");
      expect(rects[0].getAttribute("height")).toBe("260");
    });
    expect(createObjectUrlSpy).toHaveBeenCalled();
    } finally {
      URL.createObjectURL = origCreateUrl;
      URL.revokeObjectURL = origRevokeUrl;
    }
  });
});
