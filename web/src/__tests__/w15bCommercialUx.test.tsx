import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  apiClient,
  buildHttpStructuredError,
  getStoredApiKey,
  getStoredAuthTokenType,
  setStoredApiKey,
  setStoredAuthTokenType,
} from "../api/client";
import type { GatedPropertyFact, ProjectAnalysisSnapshot, ReviewQueueItemPayload } from "../api/types";
import { AppShell } from "../components/AppShell";
import { CloneRunTab } from "../components/workbench/CloneRunTab";
import { ImportDraftTab } from "../components/workbench/ImportDraftTab";
import { ModeDTab } from "../components/workbench/ModeDTab";
import { PdfUploadPanel } from "../components/workbench/PdfUploadPanel";
import { ReviewQueueTab } from "../components/workbench/ReviewQueueTab";
import { CatalogPage } from "../pages/CatalogPage";
import { WorkbenchPage } from "../pages/WorkbenchPage";
import { PortalProvider, usePortal } from "../state/PortalContext";
import { buildComparisonXlsxBytes, buildGradeComparisonMatrix } from "../utils/exportCompare";
import { renderSafeMarkdown } from "../utils/safeMarkdown";

const OVERVIEW_PAYLOAD = {
  scope_tag: "public",
  profile: "stress100",
  db_name: "polymer_kb_stress100",
  collection_name: "polymer_knowledge_chunks",
  capabilities: {
    mcp_http_enabled: true,
    mcp_endpoint: "/mcp",
    openai_compat_enabled: false,
    auth_mode: "api_key",
  },
  counts: {
    documents_ready: 2,
    documents_total: 2,
    grades_total: 2,
    active_blocks: 20,
    searchable_properties: 10,
    open_reviews: 2,
    outbox_pending: 0,
  },
  family_distribution: [
    { polymer_family: "PA66", document_count: 2, grade_count: 2, searchable_property_count: 10 },
  ],
  doc_type_distribution: [{ doc_type: "TDS", document_count: 2 }],
  polymer_families: ["PA66", "PC", "PEEK", "PPA", "PTFE"],
  property_vocabulary: [
    { property_name_std: "tensile_strength", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
    { property_name_std: "dielectric_constant", category: "Electrical", si_unit: "dimensionless", is_enum: false, enum_values: [] },
  ],
};

const READY_PAYLOAD = {
  status: "ready",
  postgres_ok: true,
  index_ok: true,
  retrieval_backend: "milvus",
  documents_ready: 2,
  active_blocks: 20,
  searchable_properties: 10,
  outbox_pending: 0,
  detail: null,
};

const READER_ME = {
  authenticated: true,
  auth_mode: "api_key" as const,
  caller_id: "alice@example.com",
  role: "reader" as const,
  allowed_scopes: ["public", "project:proj_a"],
  auth_method: "oidc" as const,
  can_write: false,
  can_admin: false,
};

const REVIEWER_ME = {
  authenticated: true,
  auth_mode: "api_key" as const,
  caller_id: "bob@example.com",
  role: "reviewer" as const,
  allowed_scopes: ["public", "project:proj_a"],
  auth_method: "oidc" as const,
  can_write: true,
  can_admin: false,
};

const TWO_PROP_SNAPSHOT: ProjectAnalysisSnapshot = {
  project_id: "prj_1",
  project_code: "proj_a",
  scope_tag: "project:proj_a",
  title: "课题 A",
  polymer_family: "PA66",
  status: "active",
  target_spec: [],
  constraints: {},
  run_count: 1,
  runs: [
    {
      run_id: "run_1",
      run_code: "R01",
      parent_run_code: null,
      run_date: "2026-12-20",
      operator: "tester",
      hypothesis_text: "基线配方",
      overall_status: "passed",
      changed_variables: [],
      formulation: [{ component_role: "matrix", material_name: "PA66", amount_value: 100, amount_unit: "wt%" }],
      process_params: [],
      properties: [
        {
          prop_id: "prop_1",
          property_name_std: "tensile_strength",
          raw_value_str: "180",
          raw_unit: "MPa",
          si_lower: 180,
          si_upper: 180,
          si_unit: "MPa",
          enum_value_std: null,
          condition_state: "dry",
          test_standard_raw: "ISO 527",
        },
        {
          prop_id: "prop_2",
          property_name_std: "tensile_modulus",
          raw_value_str: "9500",
          raw_unit: "MPa",
          si_lower: 9500,
          si_upper: 9500,
          si_unit: "MPa",
          enum_value_std: null,
          condition_state: "dry",
          test_standard_raw: "ISO 527",
        },
      ],
      outcomes: [],
    },
  ],
  target_gaps: [],
  lineage_deltas: [],
  redlines: [],
  joint_feasible: true,
  joint_best_run_code: "R01",
  joint_must_met_count: 0,
  joint_must_total: 0,
  joint_summary: "",
};

function jsonRes(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="loc-search">{loc.search}</div>;
}

function EvidenceOpener({ blockId }: { blockId: string }) {
  const { openEvidence } = usePortal();
  return (
    <button type="button" onClick={() => openEvidence({ blockId, titleHint: "test.pdf" })}>
      打开证据抽屉
    </button>
  );
}

function makeFact(overrides: Partial<GatedPropertyFact> = {}): GatedPropertyFact {
  return {
    prop_id: "p1",
    doc_id: "doc_1",
    doc_revision: "rev1",
    block_id: "blk_1",
    grade_id: "g_1",
    canonical_grade: "Grade A",
    polymer_family: "PA66",
    manufacturer: "BASF",
    property_category: "Electrical",
    property_name_std: "dielectric_constant",
    property_name_raw: "Dielectric Constant",
    value_role: "typical",
    raw_value_str: "3.2",
    raw_unit: "dimensionless",
    value_relation: "exact",
    si_lower: 3.2,
    si_lower_inclusive: true,
    si_upper: 3.2,
    si_upper_inclusive: true,
    is_approximate: false,
    si_unit: "dimensionless",
    enum_value_std: null,
    trust_level: "expert_verified",
    review_status: "approved",
    scope_tag: "public",
    match_certainty: "strict_guaranteed",
    predicate_idx: 0,
    conditions: {
      test_standard_raw: "IEC 60250",
      test_standard_family: "IEC 60250",
      specimen_code: null,
      condition_state: "dry",
      condition_temp_c: 23,
      condition_humidity_pct: null,
      condition_load_mpa: null,
      condition_thickness_mm: null,
      condition_frequency_hz: 1000,
      condition_extra_json: {},
    },
    citation: {
      doc_id: "doc_1",
      block_id: "blk_1",
      evidence_quote: "3.2",
      evidence_page: 2,
      evidence_bbox: null,
      source_row_idx: null,
      source_col_idx: null,
      bound_col_header: null,
      bound_footnote_markers: [],
    },
    ...overrides,
  };
}

function readZipEntryText(bytes: Uint8Array, targetName: string): string | null {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const decoder = new TextDecoder("utf-8");
  let offset = 0;
  while (offset + 30 <= bytes.length) {
    if (view.getUint32(offset, true) !== 0x04034b50) break;
    const compSize = view.getUint32(offset + 18, true);
    const nameLen = view.getUint16(offset + 26, true);
    const extraLen = view.getUint16(offset + 28, true);
    const name = decoder.decode(bytes.subarray(offset + 30, offset + 30 + nameLen));
    const dataStart = offset + 30 + nameLen + extraLen;
    if (name === targetName) {
      return decoder.decode(bytes.subarray(dataStart, dataStart + compSize));
    }
    offset = dataStart + compSize;
  }
  return null;
}

describe("Wave 15-B Slice 15B-2 commercial UX & red-team fixes", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("supports OIDC Bearer token header (without X-API-Key), /api/v1/auth/me identity display, and logout reset", async () => {
    const authHeaders: Array<{ url: string; auth: string | null; apiKey: string | null }> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const headers = new Headers(init?.headers);
      authHeaders.push({
        url,
        auth: headers.get("Authorization"),
        apiKey: headers.get("X-API-Key"),
      });
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      return jsonRes({});
    });

    setStoredAuthTokenType("bearer");
    setStoredApiKey("eyJ.oidc.token");

    render(
      <MemoryRouter>
        <PortalProvider>
          <AppShell>
            <div>home</div>
          </AppShell>
        </PortalProvider>
      </MemoryRouter>,
    );

    await screen.findByText("reviewer");
    const meCall = authHeaders.find((c) => c.url.includes("/api/v1/auth/me"));
    expect(meCall?.auth).toBe("Bearer eyJ.oidc.token");
    expect(meCall?.apiKey).toBeNull();

    // Open CredentialModal and verify identity & scopes
    fireEvent.click(screen.getByRole("button", { name: /凭证与作用域/ }));
    const dialog = await screen.findByRole("dialog");
    expect(within(dialog).getByText("bob@example.com")).toBeInTheDocument();
    expect(within(dialog).getByText("审核与写入 (reviewer)")).toBeInTheDocument();
    expect(within(dialog).getByText("OIDC Bearer")).toBeInTheDocument();
    expect(within(dialog).getByText("project:proj_a")).toBeInTheDocument();

    // Logout clears token & resets auth type back to api_key
    fireEvent.click(within(dialog).getByRole("button", { name: "清除凭证并重置为 public" }));
    expect(getStoredApiKey()).toBe("");
    expect(getStoredAuthTokenType()).toBe("api_key");
  });

  it("disables write entrypoints across workbench, upload, review, and catalog for reader role", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(READER_ME);
      if (url.includes("/api/v1/projects?")) {
        return jsonRes({
          caller_scope_filter: "public",
          projects: [
            { project_id: "p1", project_code: "proj_a", scope_tag: "project:proj_a", title: "课题 A", polymer_family: "PA66", status: "active", run_count: 1 },
          ],
        });
      }
      if (url.includes("/snapshot")) return jsonRes(TWO_PROP_SNAPSHOT);
      if (url.includes("/doe")) {
        return jsonRes({
          method: "insufficient_data",
          confidence: "low",
          n_runs_used: 1,
          active_factors: [],
          candidates: [],
          notes: [],
          surrogate_model: "none",
          loocv_r2: null,
          loocv_rmse: null,
          uncertainty_tier: null,
          ul94_modeling: null,
        });
      }
      if (url.includes("/api/v1/documents/jobs")) return jsonRes({ scope_tag: "public", jobs: [] });
      if (url.includes("/api/v1/catalog/documents")) {
        return jsonRes({
          scope_tag: "public",
          total: 1,
          limit: 20,
          offset: 0,
          items: [
            {
              doc_id: "doc_1",
              file_name: "zytel.pdf",
              doc_type: "TDS",
              polymer_family: "PA66",
              manufacturer: "DuPont",
              doc_revision: "rev1",
              is_latest_revision: true,
              parse_status: "ready_for_index",
              scope_tag: "public",
              active_block_count: 10,
              searchable_property_count: 5,
              created_at: "2026-12-20T00:00:00Z",
            },
          ],
        });
      }
      if (url.includes("/api/v1/review/queue")) {
        return jsonRes({
          scope_tag: "public",
          status: "open",
          total: 1,
          limit: 20,
          offset: 0,
          items: [
            {
              review_id: 1,
              prop_id: "prop_1",
              block_id: "blk_1",
              doc_id: "doc_1",
              file_name: "zytel.pdf",
              scope_tag: "public",
              reason_code: "low_confidence",
              is_safe_deferral: false,
              status: "open",
              reviewer_note: null,
              payload_json: null,
              created_at: null,
              resolved_at: null,
              grade_id: "g_1",
              canonical_grade: "Zytel 70G33L",
              property_name_std: "tensile_strength",
              review_status: "pending_review",
              trust_level: "model_extracted",
              raw_value_str: "180",
              raw_unit: "MPa",
              value_role: "typical",
              condition_state: "dry",
              conflict_group_id: null,
              si_lower: 180,
              si_upper: 180,
            },
          ],
        });
      }
      return jsonRes({});
    });

    const { unmount } = render(
      <MemoryRouter initialEntries={["/workbench?tab=advise"]}>
        <PortalProvider>
          <WorkbenchPage />
        </PortalProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByText(/当前账号为只读权限（reader）/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "+ 新建课题" })).toBeDisabled();
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "编辑 / 归档课题" })).toBeDisabled();
    });
    unmount();

    const u2 = render(
      <MemoryRouter>
        <PortalProvider>
          <PdfUploadPanel />
          <ImportDraftTab
            projects={[{ project_id: "p1", project_code: "proj_a", scope_tag: "project:proj_a", title: "A", polymer_family: "PA66", status: "active", run_count: 1 }]}
            selectedProjectCode="proj_a"
            onSelectProject={() => {}}
            onProjectMutated={() => {}}
          />
          <CloneRunTab
            projects={[{ project_id: "p1", project_code: "proj_a", scope_tag: "project:proj_a", title: "A", polymer_family: "PA66", status: "active", run_count: 1 }]}
            selectedProjectCode="proj_a"
            onSelectProject={() => {}}
            snapshot={TWO_PROP_SNAPSHOT}
            snapshotLoading={false}
            clonePrefill={null}
            onClearPrefill={() => {}}
            onProjectMutated={() => {}}
            onJumpToImport={() => {}}
          />
          <ReviewQueueTab />
        </PortalProvider>
      </MemoryRouter>,
    );

    await screen.findByRole("button", { name: "提交审核裁决" });
    const uploadBtns = screen.getAllByRole("button", { name: "上传并解析入库" });
    expect(uploadBtns.length).toBeGreaterThanOrEqual(1);
    for (const btn of uploadBtns) expect(btn).toBeDisabled();
    expect(screen.getByRole("button", { name: "执行导入" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "上传抽取草案" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "确认提交写入" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "提交审核裁决" })).toBeDisabled();
    u2.unmount();

    render(
      <MemoryRouter initialEntries={["/catalog"]}>
        <PortalProvider>
          <CatalogPage />
        </PortalProvider>
      </MemoryRouter>,
    );
    expect(await screen.findByRole("button", { name: "下架文档" })).toBeDisabled();
  });

  it("supports project create/archive, stale ?project= cleanup, document retire, and CatalogPage URL sync", async () => {
    const projectList = [
      { project_id: "p1", project_code: "proj_a", scope_tag: "project:proj_a", title: "课题 A", polymer_family: "PA66", status: "active", run_count: 1 },
    ];
    let docItems = [
      {
        doc_id: "doc_retire_1",
        file_name: "old_tds.pdf",
        doc_type: "TDS",
        polymer_family: "PA66",
        manufacturer: "DuPont",
        doc_revision: "rev1",
        is_latest_revision: true,
        parse_status: "ready_for_index",
        scope_tag: "public",
        active_block_count: 12,
        searchable_property_count: 6,
        created_at: "2026-12-20T00:00:00Z",
      },
    ];
    const retireCalls: string[] = [];

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/api/v1/projects") && method === "POST") {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        const created = {
          project_id: "p2",
          project_code: String(body.project_code),
          scope_tag: `project:${body.project_code}`,
          title: String(body.title),
          polymer_family: String(body.polymer_family),
          status: String(body.status ?? "active"),
          run_count: 0,
        };
        projectList.push(created);
        return jsonRes(created, 201);
      }
      if (url.includes("/api/v1/projects/proj_new") && method === "PATCH") {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        const target = projectList.find((p) => p.project_code === "proj_new")!;
        target.status = String(body.status ?? target.status);
        return jsonRes(target);
      }
      if (url.includes("/api/v1/projects?")) {
        return jsonRes({ caller_scope_filter: "public", projects: [...projectList] });
      }
      if (url.includes("/snapshot")) return jsonRes(TWO_PROP_SNAPSHOT);
      if (url.includes("/doe")) {
        return jsonRes({
          method: "insufficient_data",
          confidence: "low",
          n_runs_used: 1,
          active_factors: [],
          candidates: [],
          notes: [],
          surrogate_model: "none",
          loocv_r2: null,
          loocv_rmse: null,
          uncertainty_tier: null,
          ul94_modeling: null,
        });
      }
      if (url.includes("/api/v1/documents/jobs")) return jsonRes({ scope_tag: "public", jobs: [] });
      if (url.includes("/api/v1/documents/doc_retire_1") && method === "DELETE") {
        retireCalls.push(url);
        docItems = [];
        return jsonRes({
          doc_id: "doc_retire_1",
          scope_tag: "public",
          retired: true,
          blocks_deactivated: 12,
          properties_superseded: 6,
          reviews_dismissed: 1,
          outbox_enqueued: 3,
          synced_chunks: 0,
          warnings: [],
        });
      }
      if (url.includes("/api/v1/catalog/documents")) {
        return jsonRes({ scope_tag: "public", total: docItems.length, limit: 20, offset: 0, items: docItems });
      }
      if (url.includes("/api/v1/catalog/grades")) {
        return jsonRes({ scope_tag: "public", total: 0, limit: 20, offset: 0, items: [] });
      }
      return jsonRes({});
    });

    // WorkbenchPage with stale ?project=ghost_proj
    const wb = render(
      <MemoryRouter initialEntries={["/workbench?tab=advise&project=ghost_proj"]}>
        <PortalProvider>
          <Routes>
            <Route
              path="/workbench"
              element={
                <>
                  <WorkbenchPage />
                  <LocationProbe />
                </>
              }
            />
          </Routes>
        </PortalProvider>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("loc-search").textContent).toContain("project=proj_a");
      expect(screen.getByTestId("loc-search").textContent).not.toContain("ghost_proj");
    });

    // Create project
    fireEvent.click(screen.getByRole("button", { name: "+ 新建课题" }));
    const createDialog = await screen.findByRole("dialog");
    fireEvent.change(within(createDialog).getByLabelText("课题编号 (project_code)"), { target: { value: "proj_new" } });
    fireEvent.change(within(createDialog).getByLabelText("课题名称 (title)"), { target: { value: "新阻燃课题" } });
    fireEvent.change(within(createDialog).getByLabelText(/材料家族/), { target: { value: "PPA" } });
    fireEvent.click(within(createDialog).getByRole("button", { name: "确认创建课题" }));

    await waitFor(() => {
      expect(screen.getByText(/已新建课题 proj_new/)).toBeInTheDocument();
      expect(screen.getByTestId("loc-search").textContent).toContain("project=proj_new");
    });

    // Archive project
    fireEvent.click(screen.getByRole("button", { name: "编辑 / 归档课题" }));
    const editDialog = await screen.findByRole("dialog");
    fireEvent.change(within(editDialog).getByLabelText("课题状态 (status)"), { target: { value: "archived" } });
    fireEvent.click(within(editDialog).getByRole("button", { name: "保存课题变更" }));
    expect(await screen.findByText(/已更新课题 proj_new.*已归档/)).toBeInTheDocument();
    wb.unmount();

    // CatalogPage URL sync & document retire
    render(
      <MemoryRouter initialEntries={["/catalog?family=PA66&q=old"]}>
        <PortalProvider>
          <Routes>
            <Route
              path="/catalog"
              element={
                <>
                  <CatalogPage />
                  <LocationProbe />
                </>
              }
            />
          </Routes>
        </PortalProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByText("old_tds.pdf")).toBeInTheDocument();
    expect(screen.getByTestId("loc-search").textContent).toContain("family=PA66");
    expect(screen.getByTestId("loc-search").textContent).toContain("q=old");

    fireEvent.click(screen.getByRole("button", { name: "下架文档" }));
    const confirmDlg = await screen.findByRole("alertdialog");
    fireEvent.click(within(confirmDlg).getByRole("button", { name: "确认下架文档" }));

    await waitFor(() => {
      expect(retireCalls.length).toBe(1);
      expect(
        screen.getByText(
          (_content, element) =>
            element?.tagName === "SPAN" &&
            Boolean(element.textContent?.includes("doc_retire_1")) &&
            Boolean(element.textContent?.includes("已下架")),
        ),
      ).toBeInTheDocument();
    });
  });

  it("translates 400 page_out_of_range with page_count and differentiates 413 by endpoint path", () => {
    const err400 = buildHttpStructuredError({
      status: 400,
      payload: { detail: "page_out_of_range", page_count: 8 },
      scope: "public",
      requestId: "req_p",
      context: "pdf",
      path: "/api/v1/evidence/blk_1/page-image?page_no=9",
    });
    expect(err400.code).toBe("page_out_of_range");
    expect(err400.pageCount).toBe(8);
    expect(err400.reason).toContain("共 8 页");

    const err413Pdf = buildHttpStructuredError({
      status: 413,
      payload: { code: "PAYLOAD_TOO_LARGE" },
      scope: "public",
      requestId: "r1",
      path: "/api/v1/documents/upload",
    });
    expect(err413Pdf.reason).toContain("30 MiB");

    const err413Excel = buildHttpStructuredError({
      status: 413,
      payload: { code: "PAYLOAD_TOO_LARGE" },
      scope: "public",
      requestId: "r2",
      path: "/api/v1/projects/import",
    });
    expect(err413Excel.reason).toContain("10 MiB");

    const err413Json = buildHttpStructuredError({
      status: 413,
      payload: { code: "PAYLOAD_TOO_LARGE" },
      scope: "public",
      requestId: "r3",
      path: "/api/v1/query/properties",
    });
    expect(err413Json.reason).toContain("2 MiB");
    expect(err413Json.reason).toContain("精简筛选条件或分页查询");
  });

  it("keeps EvidenceDrawer next button disabled after page_out_of_range and supports page jump + zoom scale", async () => {
    const scaleSeen: string[] = [];
    const origCreateObjectUrl = URL.createObjectURL;
    const origRevokeObjectUrl = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:mock-pdf-page");
    URL.revokeObjectURL = vi.fn();

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/page-image")) {
        const parsed = new URL(url, "http://localhost");
        const pageNo = Number(parsed.searchParams.get("page_no") ?? "1");
        scaleSeen.push(parsed.searchParams.get("scale") ?? "");
        if (pageNo > 3) {
          return jsonRes({ detail: "page_out_of_range", page_count: 3 }, 400);
        }
        return new Response(new Blob(["png"], { type: "image/png" }), {
          status: 200,
          headers: {
            "Content-Type": "image/png",
            "X-PDF-Page-No": String(pageNo),
            "X-PDF-Page-Count": "3",
            "X-PDF-Page-Width": "1000",
            "X-PDF-Page-Height": "1000",
            "X-PDF-BBox-Space": "normalized_1000",
          },
        });
      }
      if (url.includes("/api/v1/evidence/blk_pdf")) {
        return jsonRes({
          found: true,
          block_id: "blk_pdf",
          doc_id: "doc_pdf",
          file_name: "sample.pdf",
          page_no: 2,
          page_span: [2],
          bbox: null,
          content_text: "hello",
        });
      }
      return jsonRes({});
    });

    try {
      render(
        <MemoryRouter>
          <PortalProvider>
            <AppShell>
              <EvidenceOpener blockId="blk_pdf" />
            </AppShell>
          </PortalProvider>
        </MemoryRouter>,
      );

      fireEvent.click(screen.getByRole("button", { name: "打开证据抽屉" }));
      fireEvent.click(await screen.findByRole("tab", { name: "原 PDF 页红框定位" }));
      expect(await screen.findByText("第 2 / 3 页")).toBeInTheDocument();

      // Switch zoom scale to 2.0x
      fireEvent.change(screen.getByLabelText("PDF 渲染缩放"), { target: { value: "2" } });
      await waitFor(() => {
        expect(scaleSeen).toContain("2");
      });

      // Jump beyond page count -> clamped to 3 and next button disabled
      const jumpInput = screen.getByLabelText("跳转 PDF 页码");
      fireEvent.change(jumpInput, { target: { value: "99" } });
      fireEvent.click(screen.getByRole("button", { name: "跳转" }));
      expect(await screen.findByText("第 3 / 3 页")).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "下一页" })).toBeDisabled();
    } finally {
      URL.createObjectURL = origCreateObjectUrl;
      URL.revokeObjectURL = origRevokeObjectUrl;
    }
  });

  it("sends clear_fields for cleared nullable condition fields, formats Chinese condition_state, and cancels batch keeping un-succeeded checked", async () => {
    const decisionBodies: Array<{ id: number; body: Record<string, unknown> }> = [];
    const items: ReviewQueueItemPayload[] = [
      {
        review_id: 201,
        prop_id: "prop_201",
        block_id: "blk_1",
        doc_id: "doc_1",
        file_name: "a.pdf",
        scope_tag: "public",
        reason_code: "low_confidence",
        is_safe_deferral: false,
        status: "open",
        reviewer_note: null,
        payload_json: null,
        created_at: null,
        resolved_at: null,
        grade_id: "g_1",
        canonical_grade: "PA66-A",
        property_name_std: "tensile_strength",
        review_status: "pending_review",
        trust_level: "model_extracted",
        raw_value_str: "180",
        raw_unit: "MPa",
        value_role: "typical",
        condition_state: "conditioned",
        test_standard_raw: "ISO 527-2",
        condition_temp_c: 23,
        condition_thickness_mm: 4,
        condition_frequency_hz: null,
        condition_load_mpa: null,
        condition_load_kg: null,
        condition_direction: "MD",
        conflict_group_id: null,
        si_lower: 180,
        si_upper: 180,
      },
      {
        review_id: 202,
        prop_id: "prop_202",
        block_id: "blk_2",
        doc_id: "doc_1",
        file_name: "a.pdf",
        scope_tag: "public",
        reason_code: "low_confidence",
        is_safe_deferral: false,
        status: "open",
        reviewer_note: null,
        payload_json: null,
        created_at: null,
        resolved_at: null,
        grade_id: "g_2",
        canonical_grade: "PA66-B",
        property_name_std: "tensile_strength",
        review_status: "pending_review",
        trust_level: "model_extracted",
        raw_value_str: "190",
        raw_unit: "MPa",
        value_role: "typical",
        condition_state: "unspecified",
        conflict_group_id: null,
        si_lower: 190,
        si_upper: 190,
      },
    ];

    let releaseSecond: (() => void) | null = null;
    vi.spyOn(apiClient, "postReviewDecision").mockImplementation(async (id, body, signalOrOpts) => {
      decisionBodies.push({ id, body: body as unknown as Record<string, unknown> });
      if (id === 202 && releaseSecond === null) {
        await new Promise<void>((resolve, reject) => {
          releaseSecond = resolve;
          const sig = signalOrOpts && "aborted" in signalOrOpts ? signalOrOpts : undefined;
          sig?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
        });
      }
      return {
        data: {
          review_id: id,
          action: body.action,
          prop_id: `prop_${id}`,
          review_status: "approved",
          trust_level: "expert_verified",
          conflict_group_id: null,
          outbox_seq_ids: [],
          rechecked_singleton_ids: [],
          restored_auto_approved_ids: [],
          demoted_pending_ids: [],
          secondary_conflict_groups: [],
        },
        requestId: "r",
        status: 200,
        elapsedMs: 5,
      };
    });

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/api/v1/review/queue")) {
        return jsonRes({ scope_tag: "public", status: "open", total: items.length, limit: 20, offset: 0, items });
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <ReviewQueueTab />
        </PortalProvider>
      </MemoryRouter>,
    );

    // Chinese condition_state display
    expect(await screen.findByText("条件状态：调湿态")).toBeInTheDocument();
    expect(screen.getByText("条件状态：状态未注明")).toBeInTheDocument();

    // Test edit_approve clearing nullable fields
    const card201 = screen.getByRole("article", { name: "审核条目 #201" });
    fireEvent.change(within(card201).getByLabelText("裁决动作"), { target: { value: "edit_approve" } });
    fireEvent.change(within(card201).getByLabelText("测试标准 (test_standard_raw)"), { target: { value: "" } });
    fireEvent.change(within(card201).getByLabelText("温度 (°C)"), { target: { value: "" } });
    fireEvent.change(within(card201).getByLabelText("测试方向"), { target: { value: "" } });
    fireEvent.click(within(card201).getByRole("button", { name: "提交审核裁决" }));

    await waitFor(() => {
      expect(decisionBodies.length).toBeGreaterThanOrEqual(1);
    });
    expect(decisionBodies[0].body.clear_fields).toEqual([
      "test_standard_raw",
      "condition_temp_c",
      "condition_direction",
    ]);

    // Test batch cancel keeps un-succeeded items checked (via server batch-decide)
    vi.spyOn(apiClient, "batchDecideReviews").mockImplementation(async (_body, signal) => {
      await new Promise<void>((_resolve, reject) => {
        signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      });
      throw new Error("unreachable");
    });
    const cb201 = screen.getByLabelText("选择审核条目 #201") as HTMLInputElement;
    const cb202 = screen.getByLabelText("选择审核条目 #202") as HTMLInputElement;
    fireEvent.click(cb201);
    fireEvent.click(cb202);
    fireEvent.click(screen.getByRole("button", { name: "批量批准 (2)" }));

    const cancelBtn = await screen.findByRole("button", { name: "取消批量" });
    fireEvent.click(cancelBtn);

    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "取消批量" })).not.toBeInTheDocument();
    });
    expect(cb201.checked).toBe(true);
    expect(cb202.checked).toBe(true);
  });

  it("requires confirmation on partial delete when replace_test_results=true in CloneRunTab", async () => {
    const patchBodies: Array<Record<string, unknown>> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (init?.method === "PATCH") {
        patchBodies.push(JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>);
        return jsonRes({
          valid: true,
          dry_run: false,
          project_code: "proj_a",
          run_code: "R01",
          scope_tag: "project:proj_a",
          overall_status: "passed",
          updated_properties: 1,
          inserted_properties: 0,
          inserted_outcomes: 0,
          changed_fields: ["test_results"],
          outbox_enqueued: 0,
          errors: [],
          warnings: [],
          sync_summary: null,
        });
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <CloneRunTab
            projects={[{ project_id: "p1", project_code: "proj_a", scope_tag: "project:proj_a", title: "课题 A", polymer_family: "PA66", status: "active", run_count: 1 }]}
            selectedProjectCode="proj_a"
            onSelectProject={() => {}}
            snapshot={TWO_PROP_SNAPSHOT}
            snapshotLoading={false}
            clonePrefill={null}
            onClearPrefill={() => {}}
            onProjectMutated={() => {}}
            onJumpToImport={() => {}}
          />
        </PortalProvider>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("tab", { name: "实测结果回填 (PATCH)" }));
    // Delete 1 of 2 existing rows (partial delete!)
    const deleteBtn = await screen.findByLabelText("删除回填第 1 行物性");
    await waitFor(() => expect(deleteBtn).not.toBeDisabled());
    fireEvent.click(deleteBtn);
    fireEvent.click(screen.getByRole("button", { name: "一键勾选整体替换" }));
    fireEvent.click(screen.getByRole("button", { name: "提交回填 (PATCH)" }));

    expect(patchBodies.length).toBe(0);
    const dlg = screen.getByRole("alertdialog", { name: "确认替换并删除已有实测结果" });
    expect(within(dlg).getByText(/删除 1 条已有实测结果/)).toBeInTheDocument();

    fireEvent.click(within(dlg).getByRole("button", { name: "确认替换并保存" }));
    await waitFor(() => {
      expect(patchBodies.length).toBe(1);
    });
  });

  it("fixes dimensionless mixedNote and duplicate-display citations in exportCompare.ts", () => {
    const facts = [
      makeFact({ prop_id: "p1", doc_id: "doc_A", block_id: "blk_A", canonical_grade: "G1" }),
      makeFact({ prop_id: "p2", doc_id: "doc_B", block_id: "blk_B", canonical_grade: "G1" }),
      makeFact({
        prop_id: "p3",
        doc_id: "doc_C",
        block_id: "blk_C",
        canonical_grade: "G2",
        raw_value_str: "3.1–3.4",
        value_relation: "range",
        si_lower: 3.1,
        si_upper: 3.4,
      }),
    ];

    const matrix = buildGradeComparisonMatrix(facts);
    const g1Cite = matrix.rows.find((r) => r.canonicalGrade === "G1")?.cells.dielectric_constant.citation;
    expect(g1Cite).toContain("doc_A (blk_A p.2)");
    expect(g1Cite).toContain("doc_B (blk_B p.2)");

    const xlsxBytes = buildComparisonXlsxBytes(facts);
    const sheet1 = readZipEntryText(xlsxBytes, "xl/worksheets/sheet1.xml") ?? "";
    expect(sheet1).toContain("（含多值/文本，统计请见明细表）");
  });

  it("handles \\\\| in markdown tables and skips punctuation cleanup inside fenced code blocks", () => {
    const md = [
      "| A | B |",
      "| --- | --- |",
      "| left\\\\|right | ok |",
      "",
      "```txt",
      "keep；。and，。and;.",
      "```",
    ].join("\n");
    const { container } = render(renderSafeMarkdown(md) as React.ReactElement);
    const tds = container.querySelectorAll("td");
    expect(tds.length).toBe(2);
    expect(tds[0]?.textContent).toBe("left\\");
    expect(tds[1]?.textContent).toBe("right");
    expect(container.querySelector("code")?.textContent).toBe("keep；。and，。and;.");
  });

  it("orders ModeDTab citation badges by first appearance in proposal text", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/doe")) {
        return jsonRes({
          method: "insufficient_data",
          confidence: "low",
          n_runs_used: 1,
          active_factors: [],
          candidates: [],
          notes: [],
          surrogate_model: "none",
          loocv_r2: null,
          loocv_rmse: null,
          uncertainty_tier: null,
          ul94_modeling: null,
        });
      }
      if (url.includes("/advise/stream")) {
        return jsonRes({
          project_code: "proj_a",
          query: "test",
          mode: "D",
          abstained: false,
          abstention_reason: null,
          proposal_text: "先引第二篇 [doc_second|blk_second|p.5] 再引第一篇 [doc_first|blk_first|p.1]",
          snapshot: TWO_PROP_SNAPSHOT,
          literature_refs: [
            { doc_id: "doc_first", block_id: "blk_first", page_no: 1, file_name: "first.pdf", excerpt: "first" },
            { doc_id: "doc_second", block_id: "blk_second", page_no: 5, file_name: "second.pdf", excerpt: "second" },
          ],
          guardrail_warnings: [],
          doe_recommendation: null,
          blocked_by_guardrail: false,
          self_repair_attempted: false,
          self_repair_succeeded: false,
        });
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <ModeDTab
            projects={[{ project_id: "p1", project_code: "proj_a", scope_tag: "project:proj_a", title: "课题 A", polymer_family: "PA66", status: "active", run_count: 1 }]}
            projectsLoading={false}
            projectsError={null}
            selectedProjectCode="proj_a"
            projectScope="project:proj_a"
            onSelectProject={() => {}}
            snapshot={TWO_PROP_SNAPSHOT}
            snapshotLoading={false}
            snapshotError={null}
            onRefresh={() => {}}
            onJumpToImport={() => {}}
            onPrefillClone={() => {}}
          />
        </PortalProvider>
      </MemoryRouter>,
    );

    fireEvent.change(screen.getByLabelText("输入实验方案推理问题"), { target: { value: "推荐方案" } });
    fireEvent.click(screen.getByRole("button", { name: /发起实验方案推理/ }));

    const firstBadge = await screen.findByRole("button", { name: /引用 \[1\]：second\.pdf/ });
    const secondBadge = screen.getByRole("button", { name: /引用 \[2\]：first\.pdf/ });
    expect(firstBadge).toBeInTheDocument();
    expect(secondBadge).toBeInTheDocument();
  });

  it("M3 & m9-CloneRunTab: triggers replace confirmation when clearing raw_value_str and disables row buttons for reader", async () => {
    const patchBodies: Array<Record<string, unknown>> = [];
    let currentMe = REVIEWER_ME;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(currentMe);
      if (init?.method === "PATCH") {
        patchBodies.push(JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>);
        return jsonRes({
          valid: true,
          dry_run: false,
          project_code: "proj_a",
          run_code: "R01",
          scope_tag: "project:proj_a",
          overall_status: "passed",
          updated_properties: 1,
          inserted_properties: 0,
          inserted_outcomes: 0,
          changed_fields: ["test_results"],
          outbox_enqueued: 0,
          errors: [],
          warnings: [],
          sync_summary: null,
        });
      }
      return jsonRes({});
    });

    const { unmount } = render(
      <MemoryRouter>
        <PortalProvider>
          <CloneRunTab
            projects={[{ project_id: "p1", project_code: "proj_a", scope_tag: "project:proj_a", title: "课题 A", polymer_family: "PA66", status: "active", run_count: 1 }]}
            selectedProjectCode="proj_a"
            onSelectProject={() => {}}
            snapshot={TWO_PROP_SNAPSHOT}
            snapshotLoading={false}
            clonePrefill={null}
            onClearPrefill={() => {}}
            onProjectMutated={() => {}}
            onJumpToImport={() => {}}
          />
        </PortalProvider>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("tab", { name: "实测结果回填 (PATCH)" }));
    // Do NOT click X — clear raw_value_str of row 1 instead
    const valInput = await screen.findByLabelText("回填第 1 行实测值");
    await waitFor(() => expect(valInput).not.toBeDisabled());
    fireEvent.change(valInput, { target: { value: "" } });
    fireEvent.click(screen.getByRole("checkbox", { name: /整体替换已有测试结果/ }));
    fireEvent.click(screen.getByRole("button", { name: "提交回填 (PATCH)" }));

    expect(patchBodies.length).toBe(0);
    const dlg = screen.getByRole("alertdialog", { name: "确认替换并删除已有实测结果" });
    expect(within(dlg).getByText(/删除 1 条已有实测结果/)).toBeInTheDocument();

    fireEvent.click(within(dlg).getByRole("button", { name: "确认替换并保存" }));
    await waitFor(() => {
      expect(patchBodies.length).toBe(1);
    });
    expect((patchBodies[0].test_results as unknown[]).length).toBe(1);
    unmount();

    // m9-CloneRunTab: reader disables add/delete draft row buttons
    currentMe = READER_ME as unknown as typeof REVIEWER_ME;
    render(
      <MemoryRouter>
        <PortalProvider>
          <CloneRunTab
            projects={[{ project_id: "p1", project_code: "proj_a", scope_tag: "project:proj_a", title: "课题 A", polymer_family: "PA66", status: "active", run_count: 1 }]}
            selectedProjectCode="proj_a"
            onSelectProject={() => {}}
            snapshot={TWO_PROP_SNAPSHOT}
            snapshotLoading={false}
            clonePrefill={null}
            onClearPrefill={() => {}}
            onProjectMutated={() => {}}
            onJumpToImport={() => {}}
          />
        </PortalProvider>
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "添加组分" })).toBeDisabled();
    });
    expect(screen.getByRole("button", { name: "删除第 1 行配方组分" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "添加工艺参数" })).toBeDisabled();
    fireEvent.click(screen.getByRole("tab", { name: "实测结果回填 (PATCH)" }));
    expect(screen.getByRole("button", { name: "添加实测物性" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "删除回填第 1 行物性" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "添加现象备注" })).toBeDisabled();
  });

  it("m7: treats auth/me 401 as explicit authError disabling writes, 404 as fallback, and isolates API Key vs Bearer inputs", async () => {
    let authStatus = 401;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) {
        if (authStatus === 401) return jsonRes({ detail: "invalid_token" }, 401);
        return jsonRes({ detail: "not_found" }, 404);
      }
      if (url.includes("/api/v1/documents/jobs")) return jsonRes({ scope_tag: "public", jobs: [] });
      return jsonRes({});
    });

    const { unmount } = render(
      <MemoryRouter>
        <PortalProvider>
          <AppShell>
            <PdfUploadPanel />
          </AppShell>
        </PortalProvider>
      </MemoryRouter>,
    );

    // 401 must disable writes and display explicit error inside CredentialModal
    expect(await screen.findByText(/当前账号为只读权限/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /凭证与作用域/ }));
    const dialog = await screen.findByRole("dialog");
    expect(
      within(dialog).getByText("当前凭证无效或已过期，请重新配置 API Key 或 OIDC Token"),
    ).toBeInTheDocument();

    // Switching tabs must isolate API Key vs OIDC Bearer inputs
    const secretInput = within(dialog).getByLabelText(/API Key/) as HTMLInputElement;
    fireEvent.change(secretInput, { target: { value: "pkb_secret_api_key" } });
    fireEvent.click(within(dialog).getByRole("tab", { name: "OIDC / JWT Bearer Token" }));
    const bearerInput = within(dialog).getByLabelText(/OIDC \/ JWT Bearer Token/) as HTMLInputElement;
    expect(bearerInput.value).toBe("");
    fireEvent.click(within(dialog).getByRole("tab", { name: "API Key" }));
    expect((within(dialog).getByLabelText(/API Key/) as HTMLInputElement).value).toBe("pkb_secret_api_key");
    unmount();

    // 404 degrades silently so legacy offline/mock tests remain writable
    authStatus = 404;
    function WriteProbe() {
      const { canWrite, authError } = usePortal();
      return (
        <div data-testid="probe">
          {String(canWrite)}|{String(authError)}
        </div>
      );
    }
    render(
      <MemoryRouter>
        <PortalProvider>
          <WriteProbe />
        </PortalProvider>
      </MemoryRouter>,
    );
    await waitFor(() => {
      expect(screen.getByTestId("probe").textContent).toBe("true|null");
    });
  });

  it("m1 & m6 & m8: pre-populates/clears notes, prevents closing modal while submitting, resets on scope switch, and keeps cross-scope created project selected", async () => {
    const projectRows: Array<{
      project_id: string;
      project_code: string;
      scope_tag: string;
      title: string;
      polymer_family: string;
      status: string;
      run_count: number;
      notes: string | null;
    }> = [
      {
        project_id: "p1",
        project_code: "proj_old",
        scope_tag: "project:proj_old",
        title: "旧课题",
        polymer_family: "PA66",
        status: "active",
        run_count: 1,
        notes: "初始课题备注",
      },
    ];
    let patchBody: Record<string, unknown> = {};
    let releasePatch: () => void = () => {};

    setStoredApiKey("admin_key");
    window.sessionStorage.setItem("polymer_kb_scope", "project:proj_old");

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/api/v1/projects/proj_old") && method === "PATCH") {
        patchBody = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        await new Promise<void>((resolve) => {
          releasePatch = resolve;
        });
        projectRows[0].notes = patchBody.notes === null ? "" : String(patchBody.notes ?? "");
        return jsonRes({
          project_id: "p1",
          project_code: "proj_old",
          scope_tag: "project:proj_old",
          title: projectRows[0].title,
          polymer_family: projectRows[0].polymer_family,
          status: "active",
          target_spec: [],
          constraints: {},
          notes: patchBody.notes ?? null,
          created_at: "2026-12-20T00:00:00Z",
          updated_at: "2026-12-26T00:00:00Z",
        });
      }
      if (url.includes("/api/v1/projects") && method === "POST") {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        const created = {
          project_id: "p2",
          project_code: String(body.project_code),
          scope_tag: `project:${body.project_code}`,
          title: String(body.title),
          polymer_family: String(body.polymer_family),
          status: "active",
          run_count: 0,
          notes: body.notes ? String(body.notes) : null,
        };
        projectRows.push(created);
        return jsonRes(
          {
            project_id: created.project_id,
            project_code: created.project_code,
            scope_tag: created.scope_tag,
            title: created.title,
            polymer_family: created.polymer_family,
            status: "active",
            target_spec: [],
            constraints: {},
            notes: created.notes,
            created_at: "2026-12-26T00:00:00Z",
            updated_at: "2026-12-26T00:00:00Z",
          },
          201,
        );
      }
      if (url.includes("/api/v1/projects?")) {
        if (url.includes("discover=true")) {
          return jsonRes({ caller_scope_filter: "public", projects: [...projectRows] });
        }
        return jsonRes({
          caller_scope_filter: "project:proj_old",
          projects: projectRows.filter((p) => p.scope_tag === "project:proj_old"),
        });
      }
      if (url.includes("/snapshot")) return jsonRes(TWO_PROP_SNAPSHOT);
      if (url.includes("/doe")) {
        return jsonRes({
          method: "insufficient_data",
          confidence: "low",
          n_runs_used: 1,
          active_factors: [],
          candidates: [],
          notes: [],
          surrogate_model: "none",
          loocv_r2: null,
          loocv_rmse: null,
          uncertainty_tier: null,
          ul94_modeling: null,
        });
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter initialEntries={["/workbench?tab=advise"]}>
        <PortalProvider>
          <WorkbenchPage />
        </PortalProvider>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect((screen.getByLabelText("当前实验课题") as HTMLSelectElement).value).toBe("proj_old");
    });

    // Edit modal pre-populates notes and clears to explicit null
    fireEvent.click(screen.getByRole("button", { name: "编辑 / 归档课题" }));
    const editDlg = await screen.findByRole("dialog");
    const notesEl = within(editDlg).getByLabelText(/课题备注/) as HTMLTextAreaElement;
    expect(notesEl.value).toBe("初始课题备注");
    fireEvent.change(notesEl, { target: { value: "" } });
    fireEvent.click(within(editDlg).getByRole("button", { name: "保存课题变更" }));

    // While submitting, Escape and close button must NOT dismiss modal
    await waitFor(() => {
      expect(within(editDlg).getByRole("button", { name: "关闭课题弹窗" })).toBeDisabled();
    });
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.getByRole("dialog")).toBeInTheDocument();

    releasePatch();
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(patchBody.notes).toBeNull();

    // Create project:proj_new while still in scope project:proj_old -> discover fallback keeps it selected
    fireEvent.click(screen.getByRole("button", { name: "+ 新建课题" }));
    const createDlg = await screen.findByRole("dialog");
    fireEvent.change(within(createDlg).getByLabelText("课题编号 (project_code)"), { target: { value: "proj_new" } });
    fireEvent.change(within(createDlg).getByLabelText("课题名称 (title)"), { target: { value: "跨作用域新课题" } });
    fireEvent.click(within(createDlg).getByRole("button", { name: "确认创建课题" }));

    await waitFor(() => {
      expect((screen.getByLabelText("当前实验课题") as HTMLSelectElement).value).toBe("proj_new");
    });
  });

  it("m9-CatalogPage: syncs external URL changes (Back/Forward) back into component state without looping", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/api/v1/documents/jobs")) return jsonRes({ scope_tag: "public", jobs: [] });
      if (url.includes("/api/v1/catalog/documents")) {
        return jsonRes({ scope_tag: "public", total: 0, limit: 20, offset: 0, items: [] });
      }
      if (url.includes("/api/v1/catalog/grades")) {
        return jsonRes({ scope_tag: "public", total: 0, limit: 20, offset: 0, items: [] });
      }
      return jsonRes({});
    });

    function ExternalNavBtn() {
      const navigate = useNavigate();
      return (
        <button type="button" onClick={() => navigate("/catalog?tab=grades&family=PC&mfg=BASF&q=Macrolon")}>
          模拟前进至牌号筛选
        </button>
      );
    }

    render(
      <MemoryRouter initialEntries={["/catalog?family=PA66&q=old"]}>
        <PortalProvider>
          <ExternalNavBtn />
          <Routes>
            <Route path="/catalog" element={<CatalogPage />} />
          </Routes>
        </PortalProvider>
      </MemoryRouter>,
    );

    expect((await screen.findByLabelText("搜索文档") as HTMLInputElement).value).toBe("old");
    fireEvent.click(screen.getByRole("button", { name: "模拟前进至牌号筛选" }));

    await waitFor(() => {
      expect(screen.getByRole("tab", { name: "牌号目录" }).getAttribute("aria-selected")).toBe("true");
      expect((screen.getByLabelText("按厂商筛选") as HTMLInputElement).value).toBe("BASF");
      expect((screen.getByLabelText("搜索牌号") as HTMLInputElement).value).toBe("Macrolon");
      expect(screen.getByText("当前家族: PC")).toBeInTheDocument();
    });
  });

  it("m1-CatalogPage: prevents closing retire modal while retiring is in flight and resets on scope change", async () => {
    let releaseRetire: () => void = () => {};
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/api/v1/documents/jobs")) return jsonRes({ scope_tag: "public", jobs: [] });
      if (url.includes("/api/v1/documents/doc_lock") && method === "DELETE") {
        await new Promise<void>((resolve) => {
          releaseRetire = resolve;
        });
        return jsonRes({
          doc_id: "doc_lock",
          scope_tag: "public",
          retired: true,
          blocks_deactivated: 1,
          properties_superseded: 0,
          reviews_dismissed: 0,
          outbox_enqueued: 0,
          synced_chunks: 0,
          warnings: [],
        });
      }
      if (url.includes("/api/v1/catalog/documents")) {
        return jsonRes({
          scope_tag: "public",
          total: 1,
          limit: 20,
          offset: 0,
          items: [
            {
              doc_id: "doc_lock",
              file_name: "lock.pdf",
              doc_type: "TDS",
              polymer_family: "PA66",
              manufacturer: "DuPont",
              doc_revision: "rev1",
              is_latest_revision: true,
              parse_status: "ready_for_index",
              scope_tag: "public",
              active_block_count: 1,
              searchable_property_count: 0,
              created_at: "2026-12-20T00:00:00Z",
            },
          ],
        });
      }
      return jsonRes({});
    });

    function ScopeSwitchBtn() {
      const { saveCredentials } = usePortal();
      return (
        <button type="button" onClick={() => saveCredentials("", "project:other", "api_key")}>
          切换作用域
        </button>
      );
    }

    render(
      <MemoryRouter initialEntries={["/catalog"]}>
        <PortalProvider>
          <ScopeSwitchBtn />
          <CatalogPage />
        </PortalProvider>
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole("button", { name: "下架文档" }));
    const dlg = await screen.findByRole("alertdialog");
    fireEvent.click(within(dlg).getByRole("button", { name: "确认下架文档" }));

    await waitFor(() => {
      expect(within(dlg).getByRole("button", { name: "关闭下架确认弹窗" })).toBeDisabled();
    });
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.getByRole("alertdialog")).toBeInTheDocument();

    releaseRetire();
    await waitFor(() => {
      expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
      expect(
        screen.getByText(
          (_c, el) =>
            el?.tagName === "SPAN" &&
            Boolean(el.textContent?.includes("doc_lock")) &&
            Boolean(el.textContent?.includes("已下架")),
        ),
      ).toBeInTheDocument();
    });

    // Switching scope must clear retireOutcome banner
    fireEvent.click(screen.getByRole("button", { name: "切换作用域" }));
    await waitFor(() => {
      expect(
        screen.queryByText(
          (_c, el) =>
            el?.tagName === "SPAN" &&
            Boolean(el.textContent?.includes("doc_lock")) &&
            Boolean(el.textContent?.includes("已下架")),
        ),
      ).not.toBeInTheDocument();
    });
  });
});
