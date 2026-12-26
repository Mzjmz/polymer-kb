import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ErrorBoundary } from "../components/ErrorBoundary";
import { CloneRunTab } from "../components/workbench/CloneRunTab";
import { ModeDTab } from "../components/workbench/ModeDTab";
import { PdfUploadPanel } from "../components/workbench/PdfUploadPanel";
import { ReviewQueueTab } from "../components/workbench/ReviewQueueTab";
import { CatalogPage } from "../pages/CatalogPage";
import { WorkbenchPage } from "../pages/WorkbenchPage";
import { PortalProvider } from "../state/PortalContext";
import { formatParseStatus, formatReviewStatus } from "../utils/format";

function makeJsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json", "X-Request-ID": "req-w14b" },
  });
}

const OVERVIEW_PAYLOAD = {
  scope_tag: "public",
  profile: "stress100",
  db_name: "polymer_kb_stress100",
  collection_name: "polymer_knowledge_chunks",
  capabilities: {
    mcp_http_enabled: true,
    mcp_endpoint: "/mcp",
    openai_compat_enabled: false,
    auth_mode: "none",
  },
  counts: {
    documents_ready: 10,
    documents_total: 10,
    grades_total: 5,
    active_blocks: 100,
    searchable_properties: 50,
    open_reviews: 2,
    outbox_pending: 0,
  },
  family_distribution: [],
  doc_type_distribution: [],
  polymer_families: ["PA66", "PC"],
  property_vocabulary: [],
};

const REVIEW_ITEMS = [
  {
    review_id: 101,
    prop_id: "prop_101",
    block_id: "blk_101",
    doc_id: "doc_101",
    file_name: "tds_a.pdf",
    scope_tag: "public",
    reason_code: "conflict_detected",
    is_safe_deferral: true,
    status: "open",
    reviewer_note: null,
    payload_json: { trigger: "delta_gt_10pct", candidate: "92 MPa" },
    created_at: "2026-12-01T08:00:00Z",
    resolved_at: null,
    grade_id: "grd_1",
    canonical_grade: "PA66-GF30",
    property_name_std: "tensile_strength",
    review_status: "conflict",
    trust_level: "raw_fact",
    raw_value_str: "92",
    raw_unit: "MPa",
    value_role: "typical",
    condition_state: "dry",
    test_standard_raw: "ISO 527-2",
    test_standard_family: "ISO 527",
    condition_temp_c: 23,
    condition_thickness_mm: 4,
    condition_frequency_hz: null,
    condition_load_mpa: null,
    condition_load_kg: null,
    condition_direction: "MD",
    conflict_group_id: "cg_101",
    si_lower: 92,
    si_upper: 92,
  },
  {
    review_id: 102,
    prop_id: null,
    block_id: "blk_102",
    doc_id: "doc_102",
    file_name: "paper_b.pdf",
    scope_tag: "public",
    reason_code: "unresolved_grade",
    is_safe_deferral: false,
    status: "open",
    reviewer_note: null,
    payload_json: { raw_header: "Sample X" },
    created_at: "2026-12-01T09:00:00Z",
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
];

const SNAPSHOT_SAMPLE = {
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
      run_date: "2026-12-01",
      operator: "Li",
      hypothesis_text: "base",
      overall_status: "passed",
      changed_variables: [],
      formulation: [
        { component_role: "matrix", material_name: "PA66", amount_value: 100, amount_unit: "wt%" },
      ],
      process_params: [],
      properties: [
        {
          prop_id: "p1",
          property_name_std: "tensile_strength",
          raw_value_str: "80",
          raw_unit: "MPa",
          si_lower: 80,
          si_upper: 80,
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
  joint_must_met_count: 1,
  joint_must_total: 1,
  joint_summary: "ok",
};

const LocationProbe: React.FC = () => {
  const loc = useLocation();
  return <div data-testid="loc-search">{loc.search}</div>;
};

describe("Wave 14-B Slice B3 UX & safety upgrades", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    window.sessionStorage.clear();
  });

  it("formats extended parse/review statuses in Chinese", () => {
    expect(formatParseStatus("extracted")).toBe("已抽取");
    expect(formatParseStatus("parsed")).toBe("已解析");
    expect(formatParseStatus("conflict")).toBe("存在冲突");
    expect(formatParseStatus("superseded")).toBe("已替代");
    expect(formatReviewStatus("conflict")).toBe("存在冲突");
    expect(formatReviewStatus("superseded")).toBe("已替代");
  });

  it("gates ReviewQueueTab actions by prop_id, exposes payload_json, filters, and runs batch decision", async () => {
    const decisionCalls: Array<{ url: string; body: Record<string, unknown> }> = [];
    const queueUrls: string[] = [];

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.startsWith("/readyz")) {
          return makeJsonResponse({ status: "ready", postgres_ok: true, index_ok: true, retrieval_backend: "milvus" });
        }
        if (url.startsWith("/api/v1/catalog/overview")) {
          return makeJsonResponse(OVERVIEW_PAYLOAD);
        }
        if (url.startsWith("/api/v1/review/queue")) {
          queueUrls.push(url);
          return makeJsonResponse({
            scope_tag: "public",
            status: "open",
            total: REVIEW_ITEMS.length,
            limit: 20,
            offset: 0,
            items: REVIEW_ITEMS,
          });
        }
        if (url.includes("/api/v1/review-queue/batch-decide")) {
          decisionCalls.push({
            url,
            body: JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>,
          });
          return makeJsonResponse({
            action: "approve",
            requested_count: 1,
            succeeded_ids: [101],
            skipped_ids: [],
            failed: [],
            synced_docs: 0,
            warnings: [],
          });
        }
        if (url.includes("/decision")) {
          decisionCalls.push({
            url,
            body: JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>,
          });
          return makeJsonResponse({
            review_id: 101,
            action: "approve",
            prop_id: "prop_101",
            review_status: "approved",
            trust_level: "expert_verified",
            conflict_group_id: null,
            outbox_seq_ids: [],
            rechecked_singleton_ids: [],
            restored_auto_approved_ids: [],
            demoted_pending_ids: [],
            secondary_conflict_groups: [],
          });
        }
        return makeJsonResponse({});
      }),
    );

    render(
      <MemoryRouter>
        <PortalProvider>
          <ReviewQueueTab />
        </PortalProvider>
      </MemoryRouter>,
    );

    await screen.findByText(/PA66-GF30/);
    expect(screen.getAllByText(/delta_gt_10pct/).length).toBeGreaterThanOrEqual(1);

    // Item 101 (has prop_id): dismiss disabled, default approve
    const sel101 = screen.getByLabelText("裁决动作", { selector: "#rv-action-101" }) as HTMLSelectElement;
    expect(sel101.value).toBe("approve");
    expect((sel101.querySelector('option[value="dismiss"]') as HTMLOptionElement).disabled).toBe(true);

    // Item 102 (no prop_id): approve/edit_approve/reject disabled, default dismiss
    const sel102 = screen.getByLabelText("裁决动作", { selector: "#rv-action-102" }) as HTMLSelectElement;
    expect(sel102.value).toBe("dismiss");
    expect((sel102.querySelector('option[value="approve"]') as HTMLOptionElement).disabled).toBe(true);

    // Draft filter typing must NOT fire requests per keystroke
    const countBeforeTyping = queueUrls.length;
    fireEvent.change(screen.getByLabelText("原因码 (reason_code)"), {
      target: { value: "conflict_detected" },
    });
    expect(queueUrls.length).toBe(countBeforeTyping);

    // Submitting form applies reason_code draft; toggling checkbox applies immediately
    fireEvent.click(screen.getByRole("button", { name: "应用筛选" }));
    fireEvent.click(screen.getByLabelText(/仅看安全暂缓/));
    await waitFor(() => {
      expect(
        queueUrls.some((u) => u.includes("reason_code=conflict_detected") && u.includes("safe_deferral_only=true")),
      ).toBe(true);
    });

    // Select all & batch approve only linked-property item #101
    fireEvent.click(screen.getByLabelText("全选或反选当前页"));
    expect(screen.getByText(/含关联物性 1 · 无关联物性 1/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "批量批准 (1)" }));
    await waitFor(() => {
      expect(decisionCalls.length).toBe(1);
    });
    expect(decisionCalls[0].url).toContain("/api/v1/review-queue/batch-decide");
    expect(decisionCalls[0].body.review_ids).toEqual([101]);
    expect(decisionCalls[0].body.action).toBe("approve");
  });

  it("warns on deleted PATCH rows and requires explicit confirmation before empty replace", async () => {
    const patchBodies: Array<Record<string, unknown>> = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.startsWith("/readyz")) {
          return makeJsonResponse({ status: "ready", postgres_ok: true, index_ok: true, retrieval_backend: "milvus" });
        }
        if (url.startsWith("/api/v1/catalog/overview")) {
          return makeJsonResponse(OVERVIEW_PAYLOAD);
        }
        if (init?.method === "PATCH") {
          patchBodies.push(JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>);
          return makeJsonResponse({
            valid: true,
            dry_run: false,
            project_code: "proj_a",
            run_code: "R01",
            scope_tag: "project:proj_a",
            overall_status: "passed",
            updated_properties: 0,
            inserted_properties: 0,
            inserted_outcomes: 0,
            changed_fields: [],
            outbox_enqueued: 0,
            errors: [],
            warnings: [],
            sync_summary: null,
          });
        }
        return makeJsonResponse({});
      }),
    );

    render(
      <MemoryRouter>
        <PortalProvider>
          <CloneRunTab
            projects={[
              {
                project_id: "prj_1",
                project_code: "proj_a",
                scope_tag: "project:proj_a",
                title: "课题 A",
                polymer_family: "PA66",
                status: "active",
                run_count: 1,
              },
            ]}
            selectedProjectCode="proj_a"
            onSelectProject={() => {}}
            snapshot={SNAPSHOT_SAMPLE}
            snapshotLoading={false}
            clonePrefill={null}
            onClearPrefill={() => {}}
            onProjectMutated={() => {}}
            onJumpToImport={() => {}}
          />
        </PortalProvider>
      </MemoryRouter>,
    );

    // Switch to PATCH tab, wait for auth check to settle, and delete existing row
    fireEvent.click(screen.getByRole("tab", { name: "实测结果回填 (PATCH)" }));
    const deleteBtn = await screen.findByLabelText("删除回填第 1 行物性");
    await waitFor(() => expect(deleteBtn).not.toBeDisabled());
    fireEvent.click(deleteBtn);

    expect(screen.getByText(/PATCH 默认采用增量合并模式/)).toBeTruthy();

    // Enable replace_test_results via one-click button and try submitting empty list
    fireEvent.click(screen.getByRole("button", { name: "一键勾选整体替换" }));
    fireEvent.click(screen.getByRole("button", { name: "提交回填 (PATCH)" }));

    // Must block direct submit and show confirmation dialog
    expect(patchBodies.length).toBe(0);
    expect(screen.getByRole("alertdialog", { name: "确认清空全部实测结果" })).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "确认清空并保存" }));
    await waitFor(() => {
      expect(patchBodies.length).toBe(1);
    });
    expect(patchBodies[0].replace_test_results).toBe(true);
    expect(patchBodies[0].test_results).toEqual([]);
  });

  it("surfaces PdfUploadPanel job list errors instead of swallowing them", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/readyz")) {
          return makeJsonResponse({ status: "ready", postgres_ok: true, index_ok: true, retrieval_backend: "milvus" });
        }
        if (url.startsWith("/api/v1/catalog/overview")) {
          return makeJsonResponse(OVERVIEW_PAYLOAD);
        }
        if (url.startsWith("/api/v1/documents/jobs")) {
          return makeJsonResponse({ detail: "jobs endpoint down" }, 500);
        }
        return makeJsonResponse({});
      }),
    );

    render(
      <MemoryRouter>
        <PortalProvider>
          <PdfUploadPanel />
        </PortalProvider>
      </MemoryRouter>,
    );

    await screen.findByText(/查询执行失败/);
    expect(screen.getByRole("button", { name: "重试加载任务列表" })).toBeTruthy();
  });

  it("allows clearing ModeDTab Top-K input without snapping back to 5 before blur", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/readyz")) {
          return makeJsonResponse({ status: "ready", postgres_ok: true, index_ok: true, retrieval_backend: "milvus" });
        }
        if (url.startsWith("/api/v1/catalog/overview")) {
          return makeJsonResponse(OVERVIEW_PAYLOAD);
        }
        return makeJsonResponse({ method: "insufficient_data", confidence: "low", n_runs_used: 1, active_factors: [], candidates: [], notes: [], surrogate_model: "none", loocv_r2: null, loocv_rmse: null, uncertainty_tier: null, ul94_modeling: null });
      }),
    );

    render(
      <MemoryRouter>
        <PortalProvider>
          <ModeDTab
            projects={[
              {
                project_id: "prj_1",
                project_code: "proj_a",
                scope_tag: "project:proj_a",
                title: "课题 A",
                polymer_family: "PA66",
                status: "active",
                run_count: 1,
              },
            ]}
            projectsLoading={false}
            projectsError={null}
            selectedProjectCode="proj_a"
            projectScope="project:proj_a"
            onSelectProject={() => {}}
            snapshot={SNAPSHOT_SAMPLE}
            snapshotLoading={false}
            snapshotError={null}
            onRefresh={() => {}}
            onJumpToImport={() => {}}
            onPrefillClone={() => {}}
          />
        </PortalProvider>
      </MemoryRouter>,
    );

    const topKInput = screen.getByLabelText("文献 Top-K") as HTMLInputElement;
    fireEvent.change(topKInput, { target: { value: "" } });
    expect(topKInput.value).toBe("");
    fireEvent.change(topKInput, { target: { value: "12" } });
    expect(topKInput.value).toBe("12");
    fireEvent.change(topKInput, { target: { value: "99" } });
    fireEvent.blur(topKInput);
    expect(topKInput.value).toBe("20");
  });

  it("clears incompatible filters when switching CatalogPage tabs and syncs ?project= in WorkbenchPage", async () => {
    const docUrls: string[] = [];
    const gradeUrls: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.startsWith("/readyz")) {
          return makeJsonResponse({ status: "ready", postgres_ok: true, index_ok: true, retrieval_backend: "milvus" });
        }
        if (url.startsWith("/api/v1/catalog/overview")) {
          return makeJsonResponse(OVERVIEW_PAYLOAD);
        }
        if (url.startsWith("/api/v1/catalog/documents")) {
          docUrls.push(url);
          return makeJsonResponse({ scope_tag: "public", total: 0, limit: 20, offset: 0, items: [] });
        }
        if (url.startsWith("/api/v1/catalog/grades")) {
          gradeUrls.push(url);
          return makeJsonResponse({ scope_tag: "public", total: 0, limit: 20, offset: 0, items: [] });
        }
        if (url.startsWith("/api/v1/documents/jobs")) {
          return makeJsonResponse({ scope_tag: "public", jobs: [] });
        }
        if (url.startsWith("/api/v1/projects?")) {
          return makeJsonResponse({
            caller_scope_filter: "public",
            projects: [
              { project_id: "p1", project_code: "proj_a", scope_tag: "project:proj_a", title: "A", polymer_family: "PA66", status: "active", run_count: 1 },
              { project_id: "p2", project_code: "proj_b", scope_tag: "project:proj_b", title: "B", polymer_family: "PC", status: "active", run_count: 1 },
            ],
          });
        }
        if (url.includes("/snapshot")) {
          return makeJsonResponse(SNAPSHOT_SAMPLE);
        }
        if (url.includes("/doe")) {
          return makeJsonResponse({ method: "insufficient_data", confidence: "low", n_runs_used: 1, active_factors: [], candidates: [], notes: [], surrogate_model: "none", loocv_r2: null, loocv_rmse: null, uncertainty_tier: null, ul94_modeling: null });
        }
        return makeJsonResponse({});
      }),
    );

    const { unmount } = render(
      <MemoryRouter>
        <PortalProvider>
          <CatalogPage />
        </PortalProvider>
      </MemoryRouter>,
    );

    fireEvent.change(screen.getByLabelText("按文档类型筛选"), { target: { value: "TDS" } });
    fireEvent.click(screen.getByRole("tab", { name: "牌号目录" }));
    fireEvent.change(screen.getByLabelText("按厂商筛选"), { target: { value: "BASF" } });
    fireEvent.click(screen.getByRole("button", { name: "筛选" }));
    await waitFor(() => {
      expect(gradeUrls.some((u) => u.includes("manufacturer=BASF"))).toBe(true);
    });
    // Switch back to docs and verify docType was cleared
    fireEvent.click(screen.getByRole("tab", { name: "文档目录" }));
    await waitFor(() => {
      const lastDocUrl = docUrls[docUrls.length - 1];
      expect(lastDocUrl).not.toContain("doc_type=TDS");
    });
    unmount();

    // WorkbenchPage ?project= sync
    render(
      <MemoryRouter initialEntries={["/workbench?tab=advise"]}>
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
      expect((screen.getByLabelText("当前实验课题") as HTMLSelectElement).value).toBe("proj_a");
    });
    fireEvent.change(screen.getByLabelText("当前实验课题"), { target: { value: "proj_b" } });
    await waitFor(() => {
      expect(screen.getByTestId("loc-search").textContent).toContain("project=proj_b");
    });
  });

  it("renders friendly Chinese fallback UI inside ErrorBoundary", () => {
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    const Boom = () => {
      throw new Error("boom-render");
    };
    render(
      <ErrorBoundary>
        <Boom />
      </ErrorBoundary>,
    );
    expect(screen.getByText("页面渲染遇到意外错误")).toBeTruthy();
    expect(screen.getByText("boom-render")).toBeTruthy();
    expect(screen.getByRole("button", { name: "重新加载页面" })).toBeTruthy();
    expect(screen.getByRole("button", { name: "返回问答首页" })).toBeTruthy();
    spy.mockRestore();
  });

  it("does not track unsubmitted blank PATCH rows as persisted existing keys after commit", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.startsWith("/readyz")) {
          return makeJsonResponse({ status: "ready", postgres_ok: true, index_ok: true, retrieval_backend: "milvus" });
        }
        if (url.startsWith("/api/v1/catalog/overview")) {
          return makeJsonResponse(OVERVIEW_PAYLOAD);
        }
        if (init?.method === "PATCH") {
          return makeJsonResponse({
            valid: true,
            dry_run: false,
            project_code: "proj_a",
            run_code: "R01",
            scope_tag: "project:proj_a",
            overall_status: "passed",
            updated_properties: 0,
            inserted_properties: 0,
            inserted_outcomes: 0,
            changed_fields: [],
            outbox_enqueued: 0,
            errors: [],
            warnings: [],
            sync_summary: null,
          });
        }
        return makeJsonResponse({});
      }),
    );

    render(
      <MemoryRouter>
        <PortalProvider>
          <CloneRunTab
            projects={[
              {
                project_id: "prj_1",
                project_code: "proj_a",
                scope_tag: "project:proj_a",
                title: "课题 A",
                polymer_family: "PA66",
                status: "active",
                run_count: 1,
              },
            ]}
            selectedProjectCode="proj_a"
            onSelectProject={() => {}}
            snapshot={SNAPSHOT_SAMPLE}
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
    // Add a blank row (raw_value_str = ""), commit PATCH, then remove that blank row
    const addRowBtn = await screen.findByRole("button", { name: "添加实测物性" });
    await waitFor(() => expect(addRowBtn).not.toBeDisabled());
    fireEvent.click(addRowBtn);
    fireEvent.click(screen.getByRole("button", { name: "提交回填 (PATCH)" }));
    await screen.findByText(/实测结果已原位回填/);

    fireEvent.click(screen.getByLabelText("删除回填第 2 行物性"));
    expect(screen.queryByText(/PATCH 默认采用增量合并模式/)).toBeNull();
  });
});
