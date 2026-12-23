import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AppShell } from "../components/AppShell";
import { CatalogPage } from "../pages/CatalogPage";
import { ExplorerPage } from "../pages/ExplorerPage";
import { IntegrationsPage } from "../pages/IntegrationsPage";
import { QaStudioPage } from "../pages/QaStudioPage";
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
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer")) {
        return jsonRes(
          {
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
                rows: [
                  {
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
                  },
                ],
              },
              supplementary_context: [],
              mechanism_context: [],
            },
          },
          200,
          { "X-Request-ID": "req_qa_01" },
        );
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
          parse_status: "ready",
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
    expect(screen.getByText(/文献检索参考 · 段落数字未审核（Mode B）/)).toBeInTheDocument();
    expect(screen.getByText(/部分结果 · 需人工核对/)).toBeInTheDocument();
    expect(screen.getByText("Zytel 70G33L")).toBeInTheDocument();

    // Open EvidenceDrawer via table button
    fireEvent.click(screen.getByRole("button", { name: /溯源/ }));
    const dialog = await screen.findByRole("dialog");
    expect(dialog).toBeInTheDocument();
    expect((await within(dialog).findAllByText("Zytel_70G33L_TDS.pdf")).length).toBeGreaterThanOrEqual(1);
    const highlighted = within(dialog).getByText("200");
    expect(highlighted).toHaveClass("hl-cell");
    expect(highlighted.textContent).not.toContain("[object Object]");
    expect(within(dialog).getByText("1)")).toBeInTheDocument();
    expect(within(dialog).getByText(/未放行审核审计记录/)).toBeInTheDocument();
    expect(dialog.querySelector("script")).toBeNull();
    expect(within(dialog).getByText("ISO 527-2, 5 mm/min")).toBeInTheDocument();

    // Close via Esc
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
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

    expect(await screen.findByText(/是否已停止上游模型调用目前未知/)).toBeInTheDocument();
    expect(screen.getAllByText("已停止前端等待").length).toBeGreaterThanOrEqual(1);
    expect(textarea).toHaveValue("需要长耗时合成的问题");
  });

  it("renders honest abstention card with Catalog and Explorer links", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/answer")) {
        return jsonRes({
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
        });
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
    expect(screen.getByRole("link", { name: "切换至结构化筛选" })).toHaveAttribute("href", "/explorer");
  });

  it("handles Explorer exact resolution non-prefix empty state, range validation, and prefill", async () => {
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
      return jsonRes({}, 404);
    });

    renderPortal("/explorer?grade=Ultramid+A3EG6&family=PA66");
    expect(await screen.findByText(/已带入筛选条件：牌号 Ultramid A3EG6/)).toBeInTheDocument();

    // Non-prefix empty state
    fireEvent.click(screen.getByRole("button", { name: /试：70G33（非前缀）/ }));
    expect(await screen.findByText("当前条件下未找到匹配牌号")).toBeInTheDocument();
    expect(screen.getByText(/集合全等匹配，不做前缀模糊吞并/)).toBeInTheDocument();

    // Exact match and add to filter
    fireEvent.click(screen.getByRole("button", { name: "试：70G33L" }));
    expect(await screen.findByText("精确词元")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "加入下方筛选" }));
    expect(screen.getByLabelText("移除牌号 Zytel 70G33L")).toBeInTheDocument();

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

  it("renders Catalog metrics distinguishing zero-value, tabs, revision modal, and Explorer navigation", async () => {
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
              parse_status: "ready",
              scope_tag: "public",
              active_block_count: 42,
              searchable_property_count: 15,
              created_at: "2026-01-15T10:00:00Z",
            },
          ],
        });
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
              parse_status: "ready",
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

    renderPortal("/catalog");

    expect(await screen.findByText("零值 · 队列已同步")).toBeInTheDocument();
    expect(await screen.findByText("PA66_TDS_2025.pdf")).toBeInTheDocument();

    // Revision modal
    fireEvent.click(screen.getByRole("button", { name: "版次审计" }));
    expect(await screen.findByText("文档版次审计链")).toBeInTheDocument();
    expect(await screen.findByText(/grp_pa66/)).toBeInTheDocument();
    fireEvent.keyDown(window, { key: "Escape" });

    // Switch to Grades tab and jump to Explorer
    fireEvent.click(screen.getByRole("tab", { name: "牌号目录" }));
    expect(await screen.findByText("Zytel 70G33L")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /筛选此牌号/ }));
    expect(await screen.findByText(/已带入筛选条件：牌号 Zytel 70G33L/)).toBeInTheDocument();
  });

  it("renders Integrations with dynamic origin, 4 MCP atomic tools, no real secret echo, and palette persistence", async () => {
    setStoredApiKey("pkb_REAL_SECRET_DO_NOT_ECHO");
    const authOverview = {
      ...OVERVIEW_PAYLOAD,
      capabilities: {
        ...OVERVIEW_PAYLOAD.capabilities,
        auth_mode: "api_key",
      },
    };
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(authOverview);
      return jsonRes({}, 404);
    });

    const { container } = renderPortal("/integrations");

    expect(await screen.findByText("resolve_material_entity")).toBeInTheDocument();
    expect(screen.getByText("query_structured_properties")).toBeInTheDocument();
    expect(screen.getByText("search_literature_evidence")).toBeInTheDocument();
    expect(screen.getByText("get_evidence_source")).toBeInTheDocument();
    expect(screen.getByText(/未启用（按需开启）/)).toBeInTheDocument();

    // Never echo real API key in any snippet
    expect(container.textContent).toContain("<YOUR_API_KEY>");
    expect(container.textContent).not.toContain("pkb_REAL_SECRET_DO_NOT_ECHO");

    // Palette switcher writes ONLY palette to localStorage
    fireEvent.click(screen.getByRole("button", { name: "碳纤" }));
    expect(document.documentElement.dataset.palette).toBe("carbon-copper");
    expect(window.localStorage.getItem("polymer_kb_palette")).toBe("carbon-copper");
    expect(window.localStorage.getItem("polymer_kb_api_key")).toBeNull();
  });
});
