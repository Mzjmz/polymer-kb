import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { AppShell } from "../components/AppShell";
import { WorkbenchPage } from "../pages/WorkbenchPage";
import { PortalProvider } from "../state/PortalContext";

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
    open_reviews: 3,
    outbox_pending: 0,
  },
  family_distribution: [],
  doc_type_distribution: [],
  polymer_families: ["PA66", "PC", "EPOXY"],
  property_vocabulary: [],
};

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
      hypothesis_text: "基础阻燃体系",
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
      properties: [
        {
          prop_id: "prop_r01_1",
          property_name_std: "tensile_strength",
          raw_value_str: "78",
          raw_unit: "MPa",
          si_lower: 78,
          si_upper: 78,
          si_unit: "MPa",
          enum_value_std: null,
          condition_state: "dry",
          test_standard_raw: "ISO 527",
        },
      ],
      outcomes: [],
    },
    {
      run_id: "run_02",
      run_code: "R02",
      parent_run_code: "R01",
      run_date: "2026-05-08",
      operator: "张工",
      hypothesis_text: "提高 DOPO-HQ 比例达到 V-0",
      overall_status: "partial",
      changed_variables: ["DOPO-HQ"],
      formulation: [
        { component_role: "matrix", material_name: "E-51 Epoxy", amount_value: 72, amount_unit: "wt%" },
        { component_role: "flame_retardant", material_name: "DOPO-HQ", amount_value: 18, amount_unit: "wt%" },
        { component_role: "curing_agent", material_name: "DDS", amount_value: 10, amount_unit: "wt%" },
      ],
      process_params: [
        { stage: "curing", param_name_std: "cure_temp_c", raw_value_str: "185", si_value: 185, si_unit: "degC" },
      ],
      properties: [],
      outcomes: [
        { outcome_type: "failure", severity: "blocker", failure_category: "viscosity", summary_text: "190 °C 以上凝胶过快产生气泡" },
      ],
    },
  ],
  target_gaps: [
    {
      property_name_std: "tensile_strength",
      op: ">=",
      target_display: ">= 85 MPa",
      priority: "must",
      best_run_code: "R01",
      best_value_display: "78 MPa",
      met: false,
      condition_mismatch: false,
      gap_value: -7,
      gap_unit: "MPa",
      status_note: "尚差 7 MPa",
    },
    {
      property_name_std: "ul94_rating",
      op: "==",
      target_display: "V-0",
      priority: "must",
      best_run_code: "R02",
      best_value_display: "V-0",
      met: true,
      condition_mismatch: false,
      gap_value: null,
      gap_unit: null,
      status_note: "已达标",
    },
  ],
  lineage_deltas: [],
  redlines: [
    {
      run_code: "R02",
      severity: "blocker",
      failure_category: "viscosity",
      summary_text: "190 °C 以上凝胶过快产生气泡",
      formulation_hint: "DOPO-HQ >= 18 wt%",
      process_hint: "cure_temp_c >= 190 °C",
    },
  ],
  joint_feasible: false,
  joint_best_run_code: "R02",
  joint_must_met_count: 1,
  joint_must_total: 2,
  joint_summary: "1/2 must targets met",
};

const DOE_PAYLOAD = {
  method: "rsm_ccd",
  confidence: "medium",
  n_runs_used: 2,
  active_factors: [
    {
      factor_key: "formulation:DOPO-HQ",
      factor_kind: "formulation",
      label: "DOPO-HQ",
      unit: "wt%",
      observed_min: 15,
      observed_max: 18,
      best_run_value: 18,
      sensitivity_by_target: { tensile_strength: -0.62 },
      effect_direction: "increase_ul94_decrease_strength",
    },
  ],
  candidates: [
    {
      candidate_code: "DoE-01",
      strategy: "pareto_exploit",
      factor_settings: { "DOPO-HQ": 16.5, cure_temp_c: 182 },
      formulation_wt_pct: { "E-51 Epoxy": 73.5, "DOPO-HQ": 16.5, DDS: 10 },
      process_settings: { cure_temp_c: 182 },
      desirability_score: 0.874,
      rationale: "在满足 V-0 前提下回调 DOPO-HQ 提升拉伸强度并远离 190 °C 凝胶红线",
      avoids_blockers: true,
      wt_sum_ok: true,
    },
  ],
  notes: [],
  surrogate_model: "gp_matern52_scheffe",
  loocv_r2: 0.882,
  loocv_rmse: 2.15,
  uncertainty_tier: "medium",
  ul94_modeling: "ordinal_logistic",
};

function jsonRes(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

function sseRes(events: Array<{ event: string; data: unknown }>) {
  const body = events
    .map((evt) => `event: ${evt.event}\ndata: ${JSON.stringify(evt.data)}\n\n`)
    .join("");
  return new Response(body, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

function renderWorkbench(initialEntry = "/workbench") {
  return render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <PortalProvider>
        <AppShell>
          <Routes>
            <Route path="/workbench" element={<WorkbenchPage />} />
          </Routes>
        </AppShell>
      </PortalProvider>
    </MemoryRouter>,
  );
}

describe("WorkbenchPage (/workbench) all 4 sub-tabs", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.restoreAllMocks();
  });

  it("Tab 1 (ModeDTab): uses discover=true on public scope, avoids duplicate DoE fetch, streams Mode D, and prefills CloneRunTab without redundant listProjects", async () => {
    const projectListUrls: string[] = [];
    let doeFetchCount = 0;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/projects/epoxy_fr/snapshot")) return jsonRes(SNAPSHOT_PAYLOAD);
      if (url.includes("/api/v1/projects/epoxy_fr/doe")) {
        doeFetchCount += 1;
        return jsonRes(DOE_PAYLOAD);
      }
      if (url.includes("/api/v1/projects/epoxy_fr/advise/stream")) {
        return sseRes([
          { event: "stage", data: { stage: "synthesizing", label: "正在生成 Mode D 实验建议…" } },
          {
            event: "literature",
            data: {
              literature_refs: [
                {
                  doc_id: "doc_lit_ep",
                  block_id: "blk_lit_ep_1",
                  page_no: 5,
                  file_name: "DOPO_Epoxy_FR.pdf",
                  excerpt: "磷氮协效在 16 wt% 即可实现 UL94 V-0。",
                },
              ],
            },
          },
          { event: "token", data: { delta: "初始草稿建议将温度升至 200 °C" } },
          {
            event: "proposal_revised",
            data: {
              proposal_text: "护栏修正后方案：维持固化温度 182 °C，DOPO-HQ 设为 16.5 wt%。",
              blocked_by_guardrail: true,
              self_repair_attempted: true,
              self_repair_succeeded: true,
              guardrail_warnings: [
                { code: "REDLINE_TEMP", severity: "blocker", message: "200 °C 触发凝胶气泡红线" },
              ],
            },
          },
          {
            event: "done",
            data: {
              project_code: "epoxy_fr",
              query: "推荐下一轮配方",
              mode: "D",
              abstained: false,
              abstention_reason: null,
              proposal_text: "护栏修正后方案：维持固化温度 182 °C，DOPO-HQ 设为 16.5 wt%。",
              snapshot: SNAPSHOT_PAYLOAD,
              literature_refs: [
                {
                  doc_id: "doc_lit_ep",
                  block_id: "blk_lit_ep_1",
                  page_no: 5,
                  file_name: "DOPO_Epoxy_FR.pdf",
                  excerpt: "磷氮协效在 16 wt% 即可实现 UL94 V-0。",
                },
              ],
              guardrail_warnings: [
                { code: "REDLINE_TEMP", severity: "blocker", message: "200 °C 触发凝胶气泡红线" },
              ],
              doe_recommendation: DOE_PAYLOAD,
              blocked_by_guardrail: true,
              self_repair_attempted: true,
              self_repair_succeeded: true,
            },
          },
        ]);
      }
      if (url.includes("/api/v1/projects")) {
        projectListUrls.push(url);
        return jsonRes(PROJECT_LIST_PAYLOAD);
      }
      return jsonRes({}, 404);
    });

    renderWorkbench("/workbench?tab=advise");

    // Snapshot overview KPIs & redlines
    expect(await screen.findByText("1/2")).toBeInTheDocument();
    expect(screen.getByText("190 °C 以上凝胶过快产生气泡")).toBeInTheDocument();
    // DoE panel telemetry & candidate
    expect(await screen.findByText(/gp_matern52_scheffe/)).toBeInTheDocument();
    expect(screen.getByText("DoE-01")).toBeInTheDocument();
    expect(screen.getByText(/LOOCV R²: 0.882/)).toBeInTheDocument();

    // P0-1: public scope fetches /api/v1/projects?discover=true with NO caller_scope_filter
    expect(projectListUrls).toEqual(["/api/v1/projects?discover=true"]);
    expect(doeFetchCount).toBe(1);

    // Stream Mode D advise
    fireEvent.change(screen.getByLabelText("输入实验方案推理问题"), {
      target: { value: "推荐下一轮配方" },
    });
    fireEvent.click(screen.getByRole("button", { name: /发起实验方案推理/ }));

    expect(await screen.findByText(/护栏修正后方案：维持固化温度 182 °C/)).toBeInTheDocument();
    expect(screen.getByText("[护栏阻断]")).toBeInTheDocument();
    expect(screen.getByText("护栏自修复成功")).toBeInTheDocument();
    expect(screen.getByText(/200 °C 触发凝胶气泡红线/)).toBeInTheDocument();
    expect(screen.getByText(/DOPO_Epoxy_FR\.pdf/)).toBeInTheDocument();

    // Click "一键预填至克隆表单" -> switches to Clone tab WITHOUT wiping projects/snapshot or refetching listProjects
    const listCallsBeforeSwitch = projectListUrls.length;
    fireEvent.click(screen.getByRole("button", { name: "一键预填至克隆表单" }));
    expect(await screen.findByText(/已载入 DoE 候选方案/)).toBeInTheDocument();
    expect(screen.getByText(/配方质量分数守恒：100\.00 wt% ✓/)).toBeInTheDocument();
    expect(screen.getByLabelText("第 2 行用量数值")).toHaveValue(16.5);
    expect(projectListUrls.length).toBe(listCallsBeforeSwitch);
  });

  it("P0-1: passes caller_scope_filter=project%3Apa66_fr when scope starts with project:", async () => {
    window.sessionStorage.setItem("polymer_kb_scope", "project:pa66_fr");
    const projectListUrls: string[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/projects/pa66_fr/snapshot")) {
        return jsonRes({
          ...SNAPSHOT_PAYLOAD,
          project_code: "pa66_fr",
          scope_tag: "project:pa66_fr",
        });
      }
      if (url.includes("/api/v1/projects/pa66_fr/doe")) return jsonRes(DOE_PAYLOAD);
      if (url.includes("/api/v1/projects")) {
        projectListUrls.push(url);
        return jsonRes({
          caller_scope_filter: "project:pa66_fr",
          projects: [
            {
              project_id: "prj_pa66",
              project_code: "pa66_fr",
              scope_tag: "project:pa66_fr",
              title: "阻燃 PA66 课题",
              polymer_family: "PA66",
              status: "active",
              run_count: 2,
            },
          ],
        });
      }
      return jsonRes({}, 404);
    });

    renderWorkbench("/workbench?tab=advise");

    await waitFor(() => {
      expect(projectListUrls).toContain("/api/v1/projects?caller_scope_filter=project%3Apa66_fr");
    });
    expect(projectListUrls.every((u) => !u.includes("discover=true"))).toBe(true);
  });

  it("P1-2 & P2-7: ModeDTab shows un-audited streaming banner, clears partial streamText on abort/error, and renders abstention banner", async () => {
    const encoder = new TextEncoder();
    let streamMode: "abort" | "error" | "abstain" = "abort";

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/projects/epoxy_fr/snapshot")) return jsonRes(SNAPSHOT_PAYLOAD);
      if (url.includes("/api/v1/projects/epoxy_fr/doe")) return jsonRes(DOE_PAYLOAD);
      if (url.includes("/api/v1/projects/epoxy_fr/advise/stream")) {
        if (streamMode === "abort") {
          const stream = new ReadableStream<Uint8Array>({
            start(controller) {
              controller.enqueue(
                encoder.encode(
                  `event: token\ndata: ${JSON.stringify({ delta: "未护栏校验的危险半截建议 260°C" })}\n\n`,
                ),
              );
              init?.signal?.addEventListener("abort", () => {
                try {
                  controller.error(new DOMException("Aborted", "AbortError"));
                } catch {
                  // Ignore if already closed
                }
              });
            },
          });
          return new Response(stream, {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          });
        }
        if (streamMode === "error") {
          return sseRes([
            { event: "token", data: { delta: "出错前的未校验草稿片段" } },
            { event: "error", data: { code: "UPSTREAM_ERROR", message: "合成服务中断" } },
          ]);
        }
        return sseRes([
          {
            event: "done",
            data: {
              project_code: "epoxy_fr",
              query: "未知体系问题",
              mode: "D",
              abstained: true,
              abstention_reason: "历史样本过少且缺乏可靠边界数据",
              proposal_text: "当前证据不足，无法安全给出配方调整值。",
              snapshot: SNAPSHOT_PAYLOAD,
              literature_refs: [],
              guardrail_warnings: [],
              doe_recommendation: null,
              blocked_by_guardrail: false,
              self_repair_attempted: false,
              self_repair_succeeded: false,
            },
          },
        ]);
      }
      if (url.includes("/api/v1/projects")) return jsonRes(PROJECT_LIST_PAYLOAD);
      return jsonRes({}, 404);
    });

    renderWorkbench("/workbench?tab=advise");
    expect(await screen.findByText("1/2")).toBeInTheDocument();

    // 1. Live streaming displays banner, then abort clears un-audited partial streamText
    fireEvent.change(screen.getByLabelText("输入实验方案推理问题"), {
      target: { value: "给一个高温固化方案" },
    });
    fireEvent.click(screen.getByRole("button", { name: /发起实验方案推理/ }));

    expect(await screen.findByText("方案生成中 · 待确定性护栏校验")).toBeInTheDocument();
    expect(screen.getByText(/未护栏校验的危险半截建议/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /取消请求/ }));
    await waitFor(() => {
      expect(screen.queryByText(/未护栏校验的危险半截建议/)).not.toBeInTheDocument();
    });
    expect(screen.queryByText("方案生成中 · 待确定性护栏校验")).not.toBeInTheDocument();

    // 2. Stream error clears un-audited partial streamText
    streamMode = "error";
    fireEvent.click(screen.getByRole("button", { name: /发起实验方案推理/ }));
    expect(await screen.findByText(/合成服务中断/)).toBeInTheDocument();
    expect(screen.queryByText(/出错前的未校验草稿片段/)).not.toBeInTheDocument();

    // 3. Abstention response renders clear abstention badge & reason banner
    streamMode = "abstain";
    fireEvent.click(screen.getByRole("button", { name: /发起实验方案推理/ }));
    expect(await screen.findByText("[已拒答]")).toBeInTheDocument();
    expect(screen.getByText(/历史样本过少且缺乏可靠边界数据/)).toBeInTheDocument();
  });

  it("Tab 2 (CloneRunTab): tracks real-time wt% conservation and runs dry-run & commit", async () => {
    const clonePayloads: Array<Record<string, unknown>> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/projects/epoxy_fr/snapshot")) return jsonRes(SNAPSHOT_PAYLOAD);
      if (url.includes("/api/v1/projects/epoxy_fr/runs/clone") && init?.method === "POST") {
        const body = JSON.parse(String(init.body));
        clonePayloads.push(body);
        return jsonRes({
          project_code: "epoxy_fr",
          parent_run_code: body.parent_run_code,
          new_run_code: body.new_run_code,
          scope_tag: "project:epoxy_fr",
          dry_run: Boolean(body.dry_run),
          valid: true,
          wt_sum: 100,
          changed_variables: ["E-51 Epoxy", "DOPO-HQ"],
          runs_imported: body.dry_run ? 0 : 1,
          properties_imported: 0,
          outcomes_imported: 0,
          outbox_enqueued: body.dry_run ? 0 : 1,
          issues: [],
          warnings: [],
          sync_summary: null,
        });
      }
      if (url.includes("/api/v1/projects")) return jsonRes(PROJECT_LIST_PAYLOAD);
      return jsonRes({}, 404);
    });

    renderWorkbench("/workbench?tab=clone");

    // Starts conserved at 100.00 wt% from R02
    expect(await screen.findByText(/配方质量分数守恒：100\.00 wt% ✓/)).toBeInTheDocument();

    // P1-3: component_role and stage use <select> with valid backend enums (no base_resin/additive/processing)
    const roleSelect1 = screen.getByLabelText("第 1 行组分角色") as HTMLSelectElement;
    expect(roleSelect1.tagName).toBe("SELECT");
    expect(roleSelect1.value).toBe("matrix");
    const roleValues = Array.from(roleSelect1.options).map((o) => o.value);
    expect(roleValues).toContain("matrix");
    expect(roleValues).toContain("other");
    expect(roleValues).not.toContain("base_resin");
    expect(roleValues).not.toContain("additive");

    const stageSelect1 = screen.getByLabelText("第 1 行工序阶段") as HTMLSelectElement;
    expect(stageSelect1.tagName).toBe("SELECT");
    const stageValues = Array.from(stageSelect1.options).map((o) => o.value);
    expect(stageValues).toContain("compounding");
    expect(stageValues).toContain("other");
    expect(stageValues).not.toContain("processing");

    // Newly added rows default to valid backend enums ("other" and "compounding")
    fireEvent.click(screen.getByRole("button", { name: "添加组分" }));
    const addedRoleSelect = screen.getByLabelText("第 4 行组分角色") as HTMLSelectElement;
    expect(addedRoleSelect.value).toBe("other");
    fireEvent.click(screen.getByRole("button", { name: "删除第 4 行配方组分" }));

    fireEvent.click(screen.getByRole("button", { name: "添加工艺参数" }));
    const addedStageSelect = screen.getByLabelText("第 2 行工序阶段") as HTMLSelectElement;
    expect(addedStageSelect.value).toBe("compounding");
    fireEvent.click(screen.getByRole("button", { name: "删除第 2 行工艺参数" }));

    // Change first row from 72 -> 80 => sum 108% triggers out-of-range warning
    const row1Amt = screen.getByLabelText("第 1 行用量数值");
    fireEvent.change(row1Amt, { target: { value: "80" } });
    expect(screen.getByText(/当前 wt% 总和：108\.00%（偏离 100% ± 0\.5%）/)).toBeInTheDocument();

    // Restore conservation: 74 + 16 + 10 = 100%
    fireEvent.change(row1Amt, { target: { value: "74" } });
    fireEvent.change(screen.getByLabelText("第 2 行用量数值"), { target: { value: "16" } });
    expect(screen.getByText(/配方质量分数守恒：100\.00 wt% ✓/)).toBeInTheDocument();

    // Run Dry-Run
    fireEvent.click(screen.getByRole("button", { name: "预检 Diff (Dry-Run)" }));
    expect(await screen.findByText(/预检 Diff 完成 \(Dry-Run\)/)).toBeInTheDocument();
    expect(clonePayloads[0]?.dry_run).toBe(true);

    // Run Commit
    fireEvent.click(screen.getByRole("button", { name: "确认提交写入" }));
    expect(await screen.findByText(/新批次已写入知识库/)).toBeInTheDocument();
    expect(clonePayloads[1]?.dry_run).toBe(false);
  });

  it("Tab 3 (ImportDraftTab): downloads Excel template, imports .xlsx, and extracts/edits/confirms report draft", async () => {
    const origCreateUrl = URL.createObjectURL;
    const origRevokeUrl = URL.revokeObjectURL;
    const createUrlSpy = vi.fn(() => "blob:tpl-xlsx");
    const revokeUrlSpy = vi.fn();
    URL.createObjectURL = createUrlSpy;
    URL.revokeObjectURL = revokeUrlSpy;
    try {

    let confirmedBody: Record<string, unknown> | null = null;

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/projects/template.xlsx")) {
        return new Response(new Blob(["xlsx-mock"], { type: "application/octet-stream" }), {
          status: 200,
        });
      }
      if (url.includes("/api/v1/projects/import") && init?.method === "POST") {
        return jsonRes({
          project_code: "epoxy_fr",
          project_id: "prj_001",
          scope_tag: "project:epoxy_fr",
          dry_run: true,
          valid: true,
          runs_imported: 2,
          properties_imported: 6,
          outcomes_imported: 1,
          outbox_enqueued: 0,
          issues: [],
          sync_summary: null,
          warnings: [],
        });
      }
      if (url.includes("/report-drafts/extract") && init?.method === "POST") {
        return jsonRes({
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
            parent_run_code: "R02",
            overall_status: "passed",
            formulation: [
              { component_role: "matrix", material_name: "E-51 Epoxy", amount_value: 74, amount_unit: "wt%" },
              { component_role: "flame_retardant", material_name: "DOPO-HQ", amount_value: 16, amount_unit: "wt%" },
              { component_role: "curing_agent", material_name: "DDS", amount_value: 10, amount_unit: "wt%" },
            ],
          },
          valid: true,
          issues: [],
          warnings: [],
          raw_excerpt: "本周完成 R03 实验，拉伸强度提升至 88 MPa。",
        });
      }
      if (url.includes("/report-drafts/501/confirm") && init?.method === "POST") {
        confirmedBody = JSON.parse(String(init.body));
        return jsonRes({
          project_code: "epoxy_fr",
          parent_run_code: "R02",
          new_run_code: "R03",
          scope_tag: "project:epoxy_fr",
          dry_run: false,
          valid: true,
          wt_sum: 100,
          changed_variables: ["DOPO-HQ"],
          runs_imported: 1,
          properties_imported: 2,
          outcomes_imported: 0,
          outbox_enqueued: 1,
          issues: [],
          warnings: [],
          sync_summary: null,
        });
      }
      if (url.includes("/api/v1/projects/epoxy_fr/snapshot")) return jsonRes(SNAPSHOT_PAYLOAD);
      if (url.includes("/api/v1/projects")) return jsonRes(PROJECT_LIST_PAYLOAD);
      return jsonRes({}, 404);
    });

    renderWorkbench("/workbench?tab=import");

    // P1-4: phantom project_code/run_code inputs and redundant dry_run default checkbox are removed
    expect(screen.queryByLabelText("覆盖课题编号（可选）")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("指定批次号（可选）")).not.toBeInTheDocument();
    expect(screen.queryByText(/默认预检模式/)).not.toBeInTheDocument();

    // 1. Download template
    fireEvent.click(screen.getByRole("button", { name: /下载 7-Sheet Excel 模板/ }));
    expect(await screen.findByText(/已触发 7-Sheet Excel 模板下载/)).toBeInTheDocument();
    expect(createUrlSpy).toHaveBeenCalled();

    // 2. Upload .xlsx and preflight
    const xlsxFile = new File(["mock-xlsx"], "epoxy_runs.xlsx", {
      type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    });
    fireEvent.change(screen.getByLabelText("选择 Excel 或 JSON 实验文件"), {
      target: { files: [xlsxFile] },
    });
    fireEvent.click(screen.getByRole("button", { name: "预检导入" }));
    expect(await screen.findByText(/结构化导入预检完成/)).toBeInTheDocument();

    // 3. Extract report draft -> defaults to structured form view -> bidirectional sync with JSON view -> confirm
    const mdFile = new File(["# R03\n拉伸 88 MPa"], "week12.md", { type: "text/markdown" });
    fireEvent.change(screen.getByLabelText(/非标周报文档/), {
      target: { files: [mdFile] },
    });
    fireEvent.click(screen.getByRole("button", { name: "上传抽取草案" }));

    expect(await screen.findByText("review_id #501")).toBeInTheDocument();
    expect(screen.getByText("JSON 格式有效 ✓")).toBeInTheDocument();
    // Structured form view is default
    const runCodeInput = screen.getByLabelText("批次编号 (run_code)") as HTMLInputElement;
    expect(runCodeInput.value).toBe("R03");
    expect(screen.getByText(/质量分数守恒：100\.00 wt% ✓/)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText("实验假设 / 摘要备注 (hypothesis_text)"), {
      target: { value: "本周拉伸提升至 88 MPa" },
    });

    // Switch to advanced JSON view -> reflects hypothesis_text with zero phantom summary_notes
    fireEvent.click(screen.getByRole("tab", { name: "高级 JSON 视图" }));
    const jsonEditor = (await screen.findByLabelText("草案 JSON 编辑区")) as HTMLTextAreaElement;
    expect(jsonEditor.value).toContain("本周拉伸提升至 88 MPa");
    expect(jsonEditor.value).not.toContain("summary_notes");

    // Edit hypothesis_text in JSON -> switch back to form -> immediately synced (M4 regression)
    fireEvent.change(jsonEditor, {
      target: {
        value: JSON.stringify(
          { run_code: "R03", overall_status: "passed", hypothesis_text: "JSON 回填假设说明" },
          null,
          2,
        ),
      },
    });
    fireEvent.click(screen.getByRole("tab", { name: "结构化表单" }));
    expect(
      (screen.getByLabelText("实验假设 / 摘要备注 (hypothesis_text)") as HTMLInputElement).value,
    ).toBe("JSON 回填假设说明");

    // Switch back to JSON view to verify broken JSON disables confirm & valid confirm omits summary_notes
    fireEvent.click(screen.getByRole("tab", { name: "高级 JSON 视图" }));
    const jsonEditor2 = (await screen.findByLabelText("草案 JSON 编辑区")) as HTMLTextAreaElement;

    // Break JSON -> confirm disabled
    fireEvent.change(jsonEditor2, { target: { value: "{invalid json" } });
    expect(screen.getByText(/JSON 语法错误/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "人工确认并写入 L5" })).toBeDisabled();

    // Valid edited JSON -> confirm succeeds
    fireEvent.change(jsonEditor2, {
      target: { value: JSON.stringify({ run_code: "R03", overall_status: "passed", hypothesis_text: "最终确认说明" }, null, 2) },
    });
    fireEvent.change(screen.getByLabelText("审核确认备注"), {
      target: { value: "实验室台账已核对" },
    });
    fireEvent.click(screen.getByRole("button", { name: "人工确认并写入 L5" }));

    expect(await screen.findByText(/草案已确认并写入课题 epoxy_fr/)).toBeInTheDocument();
    expect(confirmedBody).toMatchObject({
      reviewer_note: "实验室台账已核对",
      draft: { run_code: "R03", overall_status: "passed", hypothesis_text: "最终确认说明" },
    });
    expect((confirmedBody as unknown as { draft?: Record<string, unknown> })?.draft).not.toHaveProperty("summary_notes");
    } finally {
      URL.createObjectURL = origCreateUrl;
      URL.revokeObjectURL = origRevokeUrl;
    }
  });

  it("Tab 4 (ReviewQueueTab): lists open items, sends status=dismissed (never all), defaults null prop_id to dismiss, opens EvidenceDrawer, submits decision", async () => {
    let resolved = false;
    let overviewCalls = 0;
    const queueUrls: string[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) {
        overviewCalls += 1;
        return jsonRes({
          ...OVERVIEW_PAYLOAD,
          counts: {
            ...OVERVIEW_PAYLOAD.counts,
            open_reviews: resolved ? 2 : 3,
          },
        });
      }
      if (url.includes("/api/v1/projects")) return jsonRes(PROJECT_LIST_PAYLOAD);
      if (url.includes("/api/v1/projects/epoxy_fr/snapshot")) return jsonRes(SNAPSHOT_PAYLOAD);
      if (url.includes("/api/v1/review/queue")) {
        queueUrls.push(url);
        if (url.includes("status=dismissed")) {
          return jsonRes({
            scope_tag: "public",
            status: "dismissed",
            total: 0,
            limit: 20,
            offset: 0,
            items: [],
          });
        }
        return jsonRes({
          scope_tag: "public",
          status: "open",
          total: resolved ? 0 : 2,
          limit: 20,
          offset: 0,
          items: resolved
            ? []
            : [
                {
                  review_id: 901,
                  prop_id: "prop_rev_901",
                  block_id: "blk_rev_901",
                  doc_id: "doc_tds_901",
                  file_name: "PA66_Review_TDS.pdf",
                  scope_tag: "public",
                  reason_code: "unit_ambiguous",
                  is_safe_deferral: true,
                  status: "open",
                  reviewer_note: null,
                  payload_json: {},
                  created_at: "2026-06-01T08:00:00Z",
                  resolved_at: null,
                  grade_id: "g_pa66",
                  canonical_grade: "Zytel 70G33L",
                  property_name_std: "tensile_strength",
                  review_status: "pending_review",
                  trust_level: "model_extracted",
                  raw_value_str: "205",
                  raw_unit: "MPa",
                  value_role: "typical",
                  condition_state: "dry",
                  conflict_group_id: null,
                  si_lower: 205,
                  si_upper: 205,
                },
                {
                  review_id: 902,
                  prop_id: null,
                  block_id: null,
                  doc_id: "doc_draft_902",
                  file_name: "weekly_draft.md",
                  scope_tag: "public",
                  reason_code: "report_draft_pending",
                  is_safe_deferral: false,
                  status: "open",
                  reviewer_note: null,
                  payload_json: {},
                  created_at: "2026-06-02T08:00:00Z",
                  resolved_at: null,
                  grade_id: null,
                  canonical_grade: null,
                  property_name_std: null,
                  review_status: null,
                  trust_level: null,
                  raw_value_str: null,
                  raw_unit: null,
                  value_role: null,
                  condition_state: null,
                  conflict_group_id: null,
                  si_lower: null,
                  si_upper: null,
                },
              ],
        });
      }
      if (url.includes("/api/v1/review/901/decision") && init?.method === "POST") {
        resolved = true;
        return jsonRes({
          review_id: 901,
          action: "approve",
          prop_id: "prop_rev_901",
          review_status: "approved",
          trust_level: "expert_verified",
          conflict_group_id: null,
          outbox_seq_ids: [88],
          rechecked_singleton_ids: [],
          restored_auto_approved_ids: [],
          demoted_pending_ids: [],
          secondary_conflict_groups: [],
        });
      }
      if (url.includes("/api/v1/evidence/blk_rev_901")) {
        return jsonRes({
          found: true,
          reason: null,
          block_id: "blk_rev_901",
          doc_id: "doc_tds_901",
          doc_revision: "rev1",
          is_latest_revision: true,
          doc_type: "TDS",
          polymer_family: "PA66",
          manufacturer: "DuPont",
          scope_tag: "public",
          file_name: "PA66_Review_TDS.pdf",
          source_url: null,
          parser_fingerprint: "mineru_v1",
          parse_status: "ready_for_index",
          is_active_parse: true,
          page_no: 1,
          page_span: [1],
          block_type: "text",
          section_path: "Mechanical",
          bbox: null,
          content_text: "Tensile strength dry 205 MPa",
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

    renderWorkbench("/workbench?tab=review");

    expect(await screen.findByText("#901")).toBeInTheDocument();
    expect(screen.getByText("#902")).toBeInTheDocument();
    expect(screen.getByText("Zytel 70G33L")).toBeInTheDocument();
    expect(screen.getByText("安全暂缓 (safe_deferral)")).toBeInTheDocument();

    // P2-7: prop_id === null defaults decision action to "dismiss" (while linked prop_id defaults to "approve")
    const card901 = screen.getByRole("article", { name: "审核条目 #901" });
    const card902 = screen.getByRole("article", { name: "审核条目 #902" });
    expect((within(card901).getByLabelText("裁决动作") as HTMLSelectElement).value).toBe("approve");
    expect((within(card902).getByLabelText("裁决动作") as HTMLSelectElement).value).toBe("dismiss");

    // Open EvidenceDrawer from review item
    fireEvent.click(screen.getByRole("button", { name: /溯源原文 blk_rev_901/ }));
    const dialog = await screen.findByRole("dialog");
    expect(await within(dialog).findByText("Tensile strength dry 205 MPa")).toBeInTheDocument();
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    // Submit approve decision on #901 -> displays outcome, reloads queue, refreshes catalogOverview
    const initialOverviewCalls = overviewCalls;
    fireEvent.click(within(card901).getByRole("button", { name: "提交审核裁决" }));

    expect(await screen.findByText(/审核单/)).toBeInTheDocument();
    expect(await screen.findByText(/当前状态下暂无待审核记录/)).toBeInTheDocument();
    await waitFor(() => {
      expect(overviewCalls).toBeGreaterThan(initialOverviewCalls);
    });

    // P0-2: 3rd filter pill is "已忽略 (dismissed)" and sends status=dismissed (never status=all)
    expect(screen.queryByRole("button", { name: /all/i })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "已忽略 (dismissed)" }));
    await waitFor(() => {
      expect(queueUrls.some((u) => u.includes("status=dismissed"))).toBe(true);
    });
    expect(queueUrls.every((u) => !u.includes("status=all"))).toBe(true);
  });

  it("Tab 2 (CloneRunTab PATCH mode) & Tab 5 (FeedbackAuditTab) work end-to-end", async () => {
    let patchMethodSeen = "";
    let patchBodySeen: Record<string, unknown> | null = null;
    const feedbackUrls: string[] = [];

    const pendingSnapshot = {
      ...SNAPSHOT_PAYLOAD,
      runs: [
        ...SNAPSHOT_PAYLOAD.runs,
        {
          run_id: "run_03",
          run_code: "R03",
          parent_run_code: "R02",
          run_date: "2026-05-15",
          operator: "李工",
          hypothesis_text: "待实测配方",
          overall_status: "pending_test",
          changed_variables: ["DOPO-HQ"],
          formulation: [],
          process_params: [],
          properties: [],
          outcomes: [],
        },
      ],
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/projects/epoxy_fr/snapshot")) return jsonRes(pendingSnapshot);
      if (url.includes("/api/v1/projects/epoxy_fr/runs/R03") && init?.method === "PATCH") {
        patchMethodSeen = init.method;
        patchBodySeen = JSON.parse(String(init.body));
        return jsonRes({
          valid: true,
          dry_run: Boolean(patchBodySeen?.dry_run),
          project_code: "epoxy_fr",
          run_code: "R03",
          scope_tag: "project:epoxy_fr",
          overall_status: "passed",
          updated_properties: 0,
          inserted_properties: 1,
          inserted_outcomes: 1,
          changed_fields: ["overall_status", "tensile_strength"],
          outbox_enqueued: 1,
          errors: [],
          warnings: [],
          sync_summary: null,
        });
      }
      if (url.includes("/api/v1/projects")) return jsonRes(PROJECT_LIST_PAYLOAD);
      if (url.includes("/api/v1/feedback")) {
        feedbackUrls.push(url);
        return jsonRes({
          scope_tag: "public",
          total: 1,
          limit: 20,
          offset: 0,
          items: [
            {
              feedback_id: 77,
              created_at: "2026-12-24T10:00:00Z",
              scope_tag: "public",
              request_id: "req_fb_77",
              query: "PA66 熔体流动速率是多少？",
              resolved_query: "PA66 MFR g/10min",
              route_mode: "A",
              rating: "flag",
              category: "unit_issue",
              note: "请核对 275°C / 5kg 负荷",
              answer_excerpt: "PA66 典型 MFR...",
              citations: [
                {
                  doc_id: "doc_tds_pa66",
                  block_id: "blk_mfr_1",
                  page_no: 2,
                  file_name: "PA66_TDS.pdf",
                },
              ],
            },
          ],
        });
      }
      return jsonRes({}, 404);
    });

    renderWorkbench("/workbench?tab=clone");
    // Switch to PATCH mode
    fireEvent.click(await screen.findByRole("tab", { name: "实测结果回填 (PATCH)" }));
    const runSelect = (await screen.findByLabelText(/目标实验批次/)) as HTMLSelectElement;
    // pending_test run R03 is prioritized first!
    expect(runSelect.value).toBe("R03");

    fireEvent.click(screen.getByRole("button", { name: "添加实测物性" }));
    fireEvent.change(screen.getByLabelText("回填第 1 行实测值"), { target: { value: "91.2" } });
    fireEvent.click(screen.getByRole("button", { name: "添加现象备注" }));
    fireEvent.change(screen.getByLabelText("回填第 1 行现象描述"), {
      target: { value: "断口平整无气泡" },
    });
    fireEvent.click(screen.getByRole("button", { name: "提交回填 (PATCH)" }));

    expect(await screen.findByText(/实测结果已原位回填/)).toBeInTheDocument();
    expect(patchMethodSeen).toBe("PATCH");
    expect(patchBodySeen).toMatchObject({
      overall_status: "passed",
      test_results: [{ property_name_std: "tensile_strength", raw_value_str: "91.2" }],
      outcomes: [{ summary_text: "断口平整无气泡" }],
    });

    // Switch to Tab 5: Feedback Audit
    fireEvent.click(screen.getByRole("tab", { name: "问答反馈审计" }));
    expect(await screen.findByText("PA66 熔体流动速率是多少？")).toBeInTheDocument();
    expect(screen.getByText("请核对 275°C / 5kg 负荷")).toBeInTheDocument();
    expect(screen.getByText("PA66 MFR g/10min")).toBeInTheDocument();

    // Filter by flag (纠错)
    fireEvent.click(screen.getByRole("button", { name: "纠错" }));
    await waitFor(() => {
      expect(feedbackUrls.some((u) => u.includes("rating=flag"))).toBe(true);
    });
  });

  it("M2 & M3 regression: PATCH preserves all 7 condition metadata fields, sends [] when unchanged, and resets across projects sharing R01", async () => {
    const patchBodies: Array<{ url: string; body: Record<string, unknown> }> = [];

    const projAList = {
      caller_scope_filter: "public",
      projects: [
        {
          project_id: "prj_a",
          project_code: "proj_a",
          scope_tag: "project:proj_a",
          title: "课题 A",
          polymer_family: "PA66",
          status: "active",
          run_count: 1,
        },
        {
          project_id: "prj_b",
          project_code: "proj_b",
          scope_tag: "project:proj_b",
          title: "课题 B",
          polymer_family: "PC",
          status: "active",
          run_count: 1,
        },
      ],
    };

    const snapA = {
      ...SNAPSHOT_PAYLOAD,
      project_id: "prj_a",
      project_code: "proj_a",
      scope_tag: "project:proj_a",
      title: "课题 A",
      runs: [
        {
          ...SNAPSHOT_PAYLOAD.runs[0],
          run_id: "a_r01",
          run_code: "R01",
          overall_status: "partial",
          properties: [
            {
              prop_id: "prop_a1",
              property_name_std: "dissipation_factor",
              raw_value_str: "0.015",
              raw_unit: "1",
              si_lower: 0.015,
              si_upper: 0.015,
              si_unit: "1",
              enum_value_std: null,
              value_role: "nominal",
              condition_state: "conditioned",
              test_standard_raw: "IEC 60250",
              specimen_code: "1A",
              condition_temp_c: 23,
              condition_humidity_pct: 50,
              condition_load_mpa: 1.8,
              condition_thickness_mm: 1.6,
              condition_frequency_hz: 1000000,
            },
          ],
        },
      ],
    };

    const snapB = {
      ...SNAPSHOT_PAYLOAD,
      project_id: "prj_b",
      project_code: "proj_b",
      scope_tag: "project:proj_b",
      title: "课题 B",
      runs: [
        {
          ...SNAPSHOT_PAYLOAD.runs[0],
          run_id: "b_r01",
          run_code: "R01",
          overall_status: "pending_test",
          properties: [
            {
              prop_id: "prop_b1",
              property_name_std: "hdt",
              raw_value_str: "145",
              raw_unit: "degC",
              si_lower: 145,
              si_upper: 145,
              si_unit: "degC",
              enum_value_std: null,
              value_role: "typical",
              condition_state: "dry",
              test_standard_raw: "ISO 75",
              specimen_code: null,
              condition_temp_c: null,
              condition_humidity_pct: null,
              condition_load_mpa: 1.8,
              condition_thickness_mm: null,
              condition_frequency_hz: null,
            },
          ],
        },
      ],
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/projects/proj_a/snapshot")) return jsonRes(snapA);
      if (url.includes("/api/v1/projects/proj_b/snapshot")) return jsonRes(snapB);
      if (url.includes("/runs/R01") && init?.method === "PATCH") {
        const body = JSON.parse(String(init.body));
        patchBodies.push({ url, body });
        return jsonRes({
          valid: true,
          dry_run: Boolean(body.dry_run),
          project_code: url.includes("proj_a") ? "proj_a" : "proj_b",
          run_code: "R01",
          scope_tag: url.includes("proj_a") ? "project:proj_a" : "project:proj_b",
          overall_status: body.overall_status,
          updated_properties: 1,
          inserted_properties: 0,
          inserted_outcomes: 0,
          changed_fields: ["overall_status"],
          outbox_enqueued: 0,
          errors: [],
          warnings: [],
          sync_summary: null,
        });
      }
      if (url.includes("/api/v1/projects")) return jsonRes(projAList);
      return jsonRes({}, 404);
    });

    renderWorkbench("/workbench?tab=clone");
    fireEvent.click(await screen.findByRole("tab", { name: "实测结果回填 (PATCH)" }));
    expect(await screen.findByDisplayValue("0.015")).toBeInTheDocument();

    // 1. Change only summary_notes (no property edited, replace unchecked) -> test_results MUST be []
    fireEvent.change(screen.getByLabelText("回填说明与结论摘要 (summary_notes)"), {
      target: { value: "仅更新状态说明" },
    });
    fireEvent.click(screen.getByRole("button", { name: "提交回填 (PATCH)" }));
    await waitFor(() => expect(patchBodies).toHaveLength(1));
    expect(patchBodies[0].body.test_results).toEqual([]);

    // 2. Edit existing property value -> all 7 metadata fields preserved
    fireEvent.change(screen.getByLabelText("回填第 1 行实测值"), { target: { value: "0.018" } });
    fireEvent.click(screen.getByRole("button", { name: "提交回填 (PATCH)" }));
    await waitFor(() => expect(patchBodies).toHaveLength(2));
    expect(patchBodies[1].body.test_results).toEqual([
      {
        property_name_std: "dissipation_factor",
        raw_value_str: "0.018",
        raw_unit: "1",
        value_role: "nominal",
        condition_state: "conditioned",
        test_standard_raw: "IEC 60250",
        specimen_code: "1A",
        condition_temp_c: 23,
        condition_humidity_pct: 50,
        condition_load_mpa: 1.8,
        condition_thickness_mm: 1.6,
        condition_frequency_hz: 1000000,
      },
    ]);

    // 3. Check replace_test_results, then switch proj_a(R01) -> proj_b(R01)
    const replaceCheckbox = screen.getByLabelText("整体替换已有测试结果") as HTMLInputElement;
    fireEvent.click(replaceCheckbox);
    expect(replaceCheckbox.checked).toBe(true);

    fireEvent.change(screen.getByLabelText("实验课题"), { target: { value: "proj_b" } });
    // Form refreshes to proj_b's property (145 degC), summary_notes cleared, replaceCheckbox reset to false
    expect(await screen.findByDisplayValue("145")).toBeInTheDocument();
    expect(
      (screen.getByLabelText("回填说明与结论摘要 (summary_notes)") as HTMLInputElement).value,
    ).toBe("");
    expect((screen.getByLabelText("整体替换已有测试结果") as HTMLInputElement).checked).toBe(false);
  });
});
