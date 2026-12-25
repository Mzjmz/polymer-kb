import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ConditionBucketGroup, GatedPropertyFact } from "../api/types";
import { CloneRunTab } from "../components/workbench/CloneRunTab";
import { ImportDraftTab } from "../components/workbench/ImportDraftTab";
import { PdfUploadPanel } from "../components/workbench/PdfUploadPanel";
import { WorkbenchPage } from "../pages/WorkbenchPage";
import { PortalProvider } from "../state/PortalContext";
import {
  analyzeMultiConditionDiffs,
  formatMultiConditionWarning,
} from "../utils/conditions";
import { buildComparisonXlsxBytes } from "../utils/exportCompare";
import {
  EXTENDED_POLYMER_FAMILIES,
  EXTENDED_PROPERTY_CATEGORY_ORDER,
  EXTENDED_PROPERTY_LABELS,
  EXTENDED_PROPERTY_VOCABULARY,
} from "../utils/ontology";
import {
  EXTENDED_POLYMER_FAMILIES as FORMAT_FAMILIES,
  EXTENDED_PROPERTY_LABELS as FORMAT_LABELS,
  EXTENDED_PROPERTY_VOCABULARY as FORMAT_VOCAB,
} from "../utils/format";

function jsonRes(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeReady() {
  return {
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
}

function makeOverview(overrides: { db_name?: string | null; profile?: string } = {}) {
  return {
    scope_tag: "public",
    profile: overrides.profile ?? "stress100",
    db_name: overrides.db_name !== undefined ? overrides.db_name : "polymer_kb_stress100",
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
      open_reviews: 0,
      outbox_pending: 0,
    },
    family_distribution: [],
    doc_type_distribution: [],
    polymer_families: ["PA66", "PC", "EPOXY"],
    property_vocabulary: [],
  };
}

function extractStoredZipEntries(zipBytes: Uint8Array): Map<string, string> {
  const view = new DataView(zipBytes.buffer, zipBytes.byteOffset, zipBytes.byteLength);
  const decoder = new TextDecoder("utf-8");
  const entries = new Map<string, string>();
  let offset = 0;

  while (offset + 30 <= zipBytes.byteLength) {
    const sig = view.getUint32(offset, true);
    if (sig !== 0x04034b50) break;
    const compMethod = view.getUint16(offset + 8, true);
    expect(compMethod).toBe(0);
    const compSize = view.getUint32(offset + 18, true);
    const nameLen = view.getUint16(offset + 26, true);
    const extraLen = view.getUint16(offset + 28, true);
    const nameStart = offset + 30;
    const dataStart = nameStart + nameLen + extraLen;
    const name = decoder.decode(zipBytes.subarray(nameStart, nameStart + nameLen));
    const data = decoder.decode(zipBytes.subarray(dataStart, dataStart + compSize));
    entries.set(name, data);
    offset = dataStart + compSize;
  }
  return entries;
}

function makeFact(overrides: Partial<GatedPropertyFact> = {}): GatedPropertyFact {
  return {
    prop_id: "p_1",
    doc_id: "doc_1",
    doc_revision: "rev1",
    block_id: "blk_1",
    grade_id: "g_1",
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
      test_standard_raw: "ISO 527",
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
      doc_id: "doc_1",
      block_id: "blk_1",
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

describe("W13-02 Slice 3 UX & Data Integrity", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.sessionStorage.clear();
    vi.restoreAllMocks();
  });

  it("re-exports identical ontology constants from format.ts and formats Chinese warnings for all 9 new properties", () => {
    expect(EXTENDED_POLYMER_FAMILIES).toHaveLength(34);
    expect(EXTENDED_PROPERTY_VOCABULARY).toHaveLength(26);
    expect(EXTENDED_PROPERTY_CATEGORY_ORDER.length).toBeGreaterThanOrEqual(6);
    expect(FORMAT_FAMILIES).toBe(EXTENDED_POLYMER_FAMILIES);
    expect(FORMAT_LABELS).toBe(EXTENDED_PROPERTY_LABELS);
    expect(FORMAT_VOCAB).toBe(EXTENDED_PROPERTY_VOCABULARY);

    const newProps: Array<[string, string]> = [
      ["melt_flow_rate", "熔体流动速率 (MFR)"],
      ["limiting_oxygen_index", "极限氧指数 (LOI)"],
      ["comparative_tracking_index", "相比漏电起痕指数 (CTI)"],
      ["glow_wire_ignition_temp", "灼热丝起燃温度 (GWIT)"],
      ["glow_wire_flammability_index", "灼热丝可燃性指数 (GWFI)"],
      ["vicat_softening_temp", "维卡软化温度 (VST)"],
      ["flexural_strain", "弯曲应变"],
      ["compressive_strength", "压缩强度"],
      ["dissipation_factor", "介电损耗因数 (Df)"],
    ];

    for (const [propKey, expectedLabel] of newProps) {
      const buckets: ConditionBucketGroup[] = [
        {
          grade_id: "g_1",
          canonical_grade: "TestGrade-A",
          property_name_std: propKey,
          value_role_bucket: "typical_or_nominal",
          conditions: {
            test_standard_raw: "ISO",
            test_standard_family: "ISO",
            specimen_code: null,
            condition_state: "dry",
            condition_temp_c: 23,
            condition_humidity_pct: null,
            condition_load_mpa: null,
            condition_thickness_mm: 1.6,
            condition_frequency_hz: null,
            condition_extra_json: {},
          },
          facts: [],
          multi_source_values: false,
        },
        {
          grade_id: "g_1",
          canonical_grade: "TestGrade-A",
          property_name_std: propKey,
          value_role_bucket: "typical_or_nominal",
          conditions: {
            test_standard_raw: "ISO",
            test_standard_family: "ISO",
            specimen_code: null,
            condition_state: "conditioned",
            condition_temp_c: 23,
            condition_humidity_pct: 50,
            condition_load_mpa: null,
            condition_thickness_mm: 1.6,
            condition_frequency_hz: null,
            condition_extra_json: {},
          },
          facts: [],
          multi_source_values: false,
        },
      ];

      const diffs = analyzeMultiConditionDiffs({ buckets });
      expect(diffs).toHaveLength(1);
      const warning = formatMultiConditionWarning(diffs);
      expect(warning).toContain(`TestGrade-A 的 ${expectedLabel}命中不同`);
      expect(warning).not.toContain(`TestGrade-A 的 ${propKey}命中不同`);
    }
  });

  it("keeps ModeDTab mounted and preserves query, adviseResult, DoE data, literature, and warnings across tab switches", async () => {
    const encoder = new TextEncoder();
    let doeFetchCount = 0;

    const projectsPayload = {
      caller_scope_filter: "public",
      projects: [
        {
          project_id: "prj_1",
          project_code: "epoxy_fr",
          scope_tag: "project:epoxy_fr",
          title: "环氧阻燃课题",
          polymer_family: "EPOXY",
          status: "active",
          run_count: 1,
        },
      ],
    };

    const snapshotPayload = {
      project_id: "prj_1",
      project_code: "epoxy_fr",
      scope_tag: "project:epoxy_fr",
      title: "环氧阻燃课题",
      polymer_family: "EPOXY",
      status: "active",
      target_spec: [],
      constraints: {},
      run_count: 1,
      runs: [
        {
          run_id: "r1",
          run_code: "R01",
          parent_run_code: null,
          run_date: "2026-05-01",
          operator: "李工",
          hypothesis_text: "基线配方",
          overall_status: "partial",
          changed_variables: [],
          formulation: [
            { component_role: "matrix", material_name: "E-51", amount_value: 80, amount_unit: "wt%" },
            { component_role: "curing_agent", material_name: "DDS", amount_value: 20, amount_unit: "wt%" },
          ],
          process_params: [],
          properties: [],
          outcomes: [],
        },
      ],
      target_gaps: [],
      joint_feasible: false,
      joint_must_met_count: 0,
      joint_must_total: 1,
      joint_best_run_code: "R01",
      joint_summary: "等待下一轮迭代",
      redlines: [],
    };

    const doePayload = {
      project_code: "epoxy_fr",
      method: "rsm_ccd",
      n_runs_used: 1,
      active_factors: [],
      surrogate_model: "gp_matern52_keepalive",
      loocv_r2: 0.91,
      loocv_rmse: 1.2,
      uncertainty_tier: "medium",
      ul94_modeling: "ordinal",
      confidence: "high",
      candidates: [],
      notes: ["keepalive test"],
    };

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(makeReady());
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(makeOverview());
      if (url.includes("/api/v1/projects/epoxy_fr/snapshot")) return jsonRes(snapshotPayload);
      if (url.includes("/api/v1/projects/epoxy_fr/doe")) {
        doeFetchCount += 1;
        return jsonRes(doePayload);
      }
      if (url.includes("/api/v1/projects/epoxy_fr/advise/stream")) {
        const events = [
          {
            event: "literature",
            data: {
              literature_refs: [
                {
                  doc_id: "doc_lit_1",
                  block_id: "blk_lit_1",
                  file_name: "KeepAlive_Ref.pdf",
                  page_no: 4,
                  excerpt: "磷氮协效成炭机理摘录",
                  score: 0.9,
                },
              ],
            },
          },
          {
            event: "done",
            data: {
              project_code: "epoxy_fr",
              query: "保活测试问题",
              proposal_text: "保活结果：建议固化温度保持 182 °C。",
              doe_recommendation: doePayload,
              literature_refs: [
                {
                  doc_id: "doc_lit_1",
                  block_id: "blk_lit_1",
                  file_name: "KeepAlive_Ref.pdf",
                  page_no: 4,
                  excerpt: "磷氮协效成炭机理摘录",
                  score: 0.9,
                },
              ],
              guardrail_warnings: [
                {
                  code: "temp_margin",
                  severity: "warning",
                  message: "接近工艺温度上限提示",
                },
              ],
              blocked_by_guardrail: false,
              self_repair_attempted: false,
              self_repair_succeeded: false,
              abstained: false,
              abstention_reason: null,
            },
          },
        ];
        const sse = events
          .map((e) => `event: ${e.event}\ndata: ${JSON.stringify(e.data)}\n\n`)
          .join("");
        return new Response(
          new ReadableStream({
            start(controller) {
              controller.enqueue(encoder.encode(sse));
              controller.close();
            },
          }),
          { status: 200, headers: { "Content-Type": "text/event-stream" } },
        );
      }
      if (url.includes("/api/v1/projects")) return jsonRes(projectsPayload);
      return jsonRes({}, 404);
    });

    render(
      <MemoryRouter initialEntries={["/workbench?tab=advise"]}>
        <PortalProvider>
          <Routes>
            <Route path="/workbench" element={<WorkbenchPage />} />
          </Routes>
        </PortalProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByText(/gp_matern52_keepalive/)).toBeInTheDocument();
    expect(doeFetchCount).toBe(1);

    const textarea = screen.getByLabelText("输入实验方案推理问题") as HTMLTextAreaElement;
    fireEvent.change(textarea, { target: { value: "保活测试问题" } });
    fireEvent.click(screen.getByRole("button", { name: /发起实验方案推理/ }));

    expect(await screen.findByText(/保活结果：建议固化温度保持 182 °C。/)).toBeInTheDocument();
    expect(screen.getByText(/KeepAlive_Ref\.pdf/)).toBeInTheDocument();
    expect(screen.getByText(/接近工艺温度上限提示/)).toBeInTheDocument();

    // Switch to Clone Run tab -> ModeD panel stays mounted with hidden & aria-hidden
    fireEvent.click(screen.getByRole("tab", { name: "批次克隆微调 (Clone Run)" }));
    const modeDPanel = textarea.closest(".wb-tab-panel");
    expect(modeDPanel).not.toBeNull();
    expect(modeDPanel).toHaveAttribute("hidden");
    expect(modeDPanel).toHaveAttribute("aria-hidden", "true");

    // Switch to Import tab
    fireEvent.click(screen.getByRole("tab", { name: "周报与表格导入" }));
    expect(modeDPanel).toHaveAttribute("hidden");

    // Switch back to Mode D tab -> all state preserved & no duplicate DoE fetch
    fireEvent.click(screen.getByRole("tab", { name: "实验方案助手 (Mode D & DoE)" }));
    expect(modeDPanel).not.toHaveAttribute("hidden");
    expect(modeDPanel).toHaveAttribute("aria-hidden", "false");
    expect(textarea.value).toBe("保活测试问题");
    expect(screen.getByText(/保活结果：建议固化温度保持 182 °C。/)).toBeInTheDocument();
    expect(screen.getByText(/KeepAlive_Ref\.pdf/)).toBeInTheDocument();
    expect(screen.getByText(/接近工艺温度上限提示/)).toBeInTheDocument();
    expect(screen.getByText(/gp_matern52_keepalive/)).toBeInTheDocument();
    expect(doeFetchCount).toBe(1);
  });

  it("shows frozen v1 read-only guidance banner on polymer_kb/v1 without disabling buttons, and hides it on polymer_kb_stress100", async () => {
    const projectEntry = {
      project_id: "prj_1",
      project_code: "epoxy_fr",
      scope_tag: "project:epoxy_fr",
      title: "环氧阻燃课题",
      polymer_family: "EPOXY",
      status: "active",
      run_count: 1,
    };

    const cloneSnapshot = {
      project_id: "prj_1",
      project_code: "epoxy_fr",
      scope_tag: "project:epoxy_fr",
      title: "环氧阻燃课题",
      polymer_family: "EPOXY",
      status: "active",
      target_spec: [],
      constraints: {},
      run_count: 1,
      runs: [
        {
          run_id: "r1",
          run_code: "R01",
          parent_run_code: null,
          run_date: "2026-05-01",
          operator: "李工",
          hypothesis_text: "基线配方",
          overall_status: "partial",
          changed_variables: [],
          formulation: [
            { component_role: "matrix", material_name: "E-51", amount_value: 80, amount_unit: "wt%" },
            { component_role: "curing_agent", material_name: "DDS", amount_value: 20, amount_unit: "wt%" },
          ],
          process_params: [],
          properties: [],
          outcomes: [],
        },
      ],
      target_gaps: [],
      joint_feasible: false,
      joint_must_met_count: 0,
      joint_must_total: 1,
      joint_best_run_code: "R01",
      joint_summary: "",
      redlines: [],
      lineage_deltas: [],
    };

    // Case 1: Frozen v1 (db_name === "polymer_kb")
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(makeReady());
      if (url.includes("/api/v1/catalog/overview")) {
        return jsonRes(makeOverview({ db_name: "polymer_kb", profile: "v1" }));
      }
      if (url.includes("/api/v1/documents/upload-jobs")) return jsonRes({ jobs: [] });
      return jsonRes({}, 404);
    });

    const { unmount: unmountV1 } = render(
      <PortalProvider>
        <PdfUploadPanel />
        <CloneRunTab
          projects={[projectEntry]}
          selectedProjectCode="epoxy_fr"
          onSelectProject={vi.fn()}
          snapshot={cloneSnapshot}
          snapshotLoading={false}
          clonePrefill={null}
          onClearPrefill={vi.fn()}
          onProjectMutated={vi.fn()}
          onJumpToImport={vi.fn()}
        />
        <ImportDraftTab
          projects={[projectEntry]}
          selectedProjectCode="epoxy_fr"
          onSelectProject={vi.fn()}
          onProjectMutated={vi.fn()}
        />
      </PortalProvider>,
    );

    await waitFor(() => {
      const banners = document.querySelectorAll(".frozen-v1-banner");
      // PdfUploadPanel + CloneRunTab + ImportDraftTab (inner PdfUploadPanel sets hideFrozenBanner)
      expect(banners.length).toBe(3);
    });
    expect(screen.getAllByText(/HTTP 409/).length).toBe(3);
    // Clone commit button remains clickable (not disabled by banner)
    expect(screen.getByRole("button", { name: "确认提交写入" })).not.toBeDisabled();
    unmountV1();

    // Case 2: Live DB (polymer_kb_stress100 / stress100)
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(makeReady());
      if (url.includes("/api/v1/catalog/overview")) {
        return jsonRes(makeOverview({ db_name: "polymer_kb_stress100", profile: "stress100" }));
      }
      if (url.includes("/api/v1/documents/upload-jobs")) return jsonRes({ jobs: [] });
      return jsonRes({}, 404);
    });

    const { unmount: unmountLive } = render(
      <PortalProvider>
        <PdfUploadPanel />
        <CloneRunTab
          projects={[projectEntry]}
          selectedProjectCode="epoxy_fr"
          onSelectProject={vi.fn()}
          snapshot={cloneSnapshot}
          snapshotLoading={false}
          clonePrefill={null}
          onClearPrefill={vi.fn()}
          onProjectMutated={vi.fn()}
          onJumpToImport={vi.fn()}
        />
        <ImportDraftTab
          projects={[projectEntry]}
          selectedProjectCode="epoxy_fr"
          onSelectProject={vi.fn()}
          onProjectMutated={vi.fn()}
        />
      </PortalProvider>,
    );

    await waitFor(() => {
      expect(globalThis.fetch).toHaveBeenCalledWith(
        expect.stringContaining("/api/v1/catalog/overview"),
        expect.anything(),
      );
    });
    expect(document.querySelectorAll(".frozen-v1-banner").length).toBe(0);
    unmountLive();
  });

  it("writes genuine OOXML numeric cells (t=\"n\") in sheet1.xml & sheet2.xml while keeping formula strings inlineStr-escaped", () => {
    const facts: GatedPropertyFact[] = [
      makeFact({
        prop_id: "p_formula",
        grade_id: "g_formula",
        canonical_grade: "=CMD|' /C calc'!A0",
        manufacturer: "+DuPont",
        property_name_std: "tensile_strength",
        raw_value_str: "185.5",
        si_lower: 185.5,
        si_upper: 185.5,
        si_unit: "MPa",
        citation: {
          ...makeFact().citation,
          evidence_page: 2,
        },
      }),
      makeFact({
        prop_id: "p_normal",
        grade_id: "g_normal",
        canonical_grade: "Ultramid A3EG6",
        manufacturer: "BASF",
        property_name_std: "hdt",
        raw_value_str: "250",
        raw_unit: "degC",
        si_lower: 250,
        si_upper: 250,
        si_unit: "degC",
        citation: {
          ...makeFact().citation,
          evidence_page: 5,
        },
      }),
      makeFact({
        prop_id: "p_range",
        grade_id: "g_normal",
        canonical_grade: "Ultramid A3EG6",
        manufacturer: "BASF",
        property_name_std: "elongation_at_break",
        raw_value_str: "3.0-4.0",
        raw_unit: "%",
        value_relation: "between",
        si_lower: 3.0,
        si_upper: 4.0,
        si_unit: "%",
      }),
      makeFact({
        prop_id: "p_enum",
        grade_id: "g_normal",
        canonical_grade: "Ultramid A3EG6",
        manufacturer: "BASF",
        property_name_std: "ul94_rating",
        raw_value_str: "V-0",
        raw_unit: null,
        si_lower: null,
        si_upper: null,
        si_unit: "enum",
        enum_value_std: "V-0",
      }),
      makeFact({
        prop_id: "p_missing_si_unit",
        grade_id: "g_missing_si",
        canonical_grade: "NoSiUnit-1",
        manufacturer: "TestCo",
        property_name_std: "tensile_modulus",
        raw_value_str: "0.2",
        raw_unit: "GPa",
        si_lower: 200,
        si_upper: 200,
        si_unit: null,
      }),
    ];

    const xlsxBytes = buildComparisonXlsxBytes(facts, ["g_normal"]);
    const entries = extractStoredZipEntries(xlsxBytes);
    const sheet1 = entries.get("xl/worksheets/sheet1.xml") ?? "";
    const sheet2 = entries.get("xl/worksheets/sheet2.xml") ?? "";

    // sheet1.xml: exact finite numeric scalars use OOXML t="n"><v>...</v></c>
    expect(sheet1).toMatch(/<c r="[A-Z]+\d+" t="n"><v>185\.5<\/v><\/c>/);
    expect(sheet1).toMatch(/<c r="[A-Z]+\d+" t="n"><v>250<\/v><\/c>/);
    expect(sheet1).toContain("[MPa]");
    expect(sheet1).toContain("[°C]");

    // Formula-injection strings stay strictly t="inlineStr" with leading single-quote escape
    expect(sheet1).toContain(
      't="inlineStr"><is><t xml:space="preserve">&apos;=CMD|&apos; /C calc&apos;!A0</t></is></c>',
    );
    expect(sheet1).toContain(
      't="inlineStr"><is><t xml:space="preserve">&apos;+DuPont</t></is></c>',
    );
    // Ranges and enums stay t="inlineStr"
    expect(sheet1).toContain("3.0-4.0 %");
    expect(sheet1).toContain("V-0 UL94");

    // sheet2.xml: exact scalar values and page numbers are genuine numeric cells
    expect(sheet2).toMatch(/<c r="E\d+" t="n"><v>185\.5<\/v><\/c>/);
    expect(sheet2).toMatch(/<c r="E\d+" t="n"><v>250<\/v><\/c>/);
    expect(sheet2).toMatch(/<c r="M\d+" t="n"><v>2<\/v><\/c>/);
    expect(sheet2).toMatch(/<c r="M\d+" t="n"><v>5<\/v><\/c>/);
    expect(sheet2).toContain("&apos;=CMD|&apos; /C calc&apos;!A0");
    expect(sheet2).not.toContain('t="n"><v>=CMD');
    // When si_unit is missing, sheet2 must NOT pair si_lower (200) with raw_unit (GPa)
    expect(sheet2).toContain(
      't="inlineStr"><is><t xml:space="preserve">0.2</t></is></c><c r="F6" t="inlineStr"><is><t xml:space="preserve">GPa</t></is></c>',
    );
    expect(sheet2).not.toMatch(/<c r="E6" t="n"><v>200<\/v><\/c>/);
  });
});
