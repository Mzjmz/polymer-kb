import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { apiClient, setStoredApiKey } from "../api/client";
import { AppShell } from "../components/AppShell";
import { ReviewQueueTab } from "../components/workbench/ReviewQueueTab";
import { CatalogPage } from "../pages/CatalogPage";
import { IntegrationsPage } from "../pages/IntegrationsPage";
import { PortalProvider, usePortal } from "../state/PortalContext";

const READY_PAYLOAD = {
  status: "ready",
  postgres_ok: true,
  index_ok: true,
  retrieval_backend: "milvus",
  documents_ready: 1,
  active_blocks: 10,
  searchable_properties: 5,
  outbox_pending: 0,
  detail: null,
};

const OVERVIEW_PAYLOAD = {
  scope_tag: "public",
  profile: "stress100",
  db_name: "polymer_kb_v2",
  collection_name: "polymer_knowledge_chunks",
  capabilities: {
    mcp_http_enabled: true,
    mcp_endpoint: "/mcp",
    openai_compat_enabled: false,
    auth_mode: "api_key",
  },
  counts: {
    documents_ready: 1,
    documents_total: 1,
    grades_total: 1,
    active_blocks: 10,
    searchable_properties: 5,
    open_reviews: 2,
    outbox_pending: 0,
  },
  family_distribution: [
    { polymer_family: "PA66", document_count: 1, grade_count: 1, searchable_property_count: 5 },
  ],
  doc_type_distribution: [{ doc_type: "TDS", document_count: 1 }],
  polymer_families: ["PA66"],
  property_vocabulary: [],
};

const REVIEWER_ME = {
  authenticated: true,
  auth_mode: "api_key" as const,
  caller_id: "rev@example.com",
  role: "reviewer" as const,
  allowed_scopes: ["public"],
  auth_method: "api_key" as const,
  can_write: true,
  can_admin: false,
};

function jsonRes(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function WriteStateProbe() {
  const { canWrite, authMe, authError, openEvidence } = usePortal();
  return (
    <div>
      <div data-testid="auth-probe">
        {String(canWrite)}|{authMe?.caller_id ?? "none"}|{authError ?? "ok"}
      </div>
      <button
        type="button"
        onClick={() => {
          void apiClient.getCatalogDocuments({ caller_scope_filter: "public" }).catch(() => {});
        }}
      >
        触发401请求
      </button>
      <button
        type="button"
        onClick={() => openEvidence({ blockId: "blk_fallback", titleHint: "fallback.pdf" })}
      >
        打开降级证据
      </button>
      <button
        type="button"
        onClick={() => openEvidence({ blockId: "blk_mineru", titleHint: "mineru.pdf" })}
      >
        打开正常证据
      </button>
    </div>
  );
}

describe("Wave 16 Slice 3 commercial UX & global 401 fail-closed", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("locks canWrite and shows AppShell authError banner on mid-session 401 and supports retry", async () => {
    let returnAuthOk = true;
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) {
        return returnAuthOk ? jsonRes(REVIEWER_ME) : jsonRes({ detail: "expired" }, 401);
      }
      if (url.includes("/api/v1/catalog/documents")) {
        return jsonRes({ detail: "token_expired" }, 401);
      }
      return jsonRes({});
    });

    setStoredApiKey("pk_valid");
    render(
      <MemoryRouter>
        <PortalProvider>
          <AppShell>
            <WriteStateProbe />
          </AppShell>
        </PortalProvider>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("auth-probe").textContent).toBe("true|rev@example.com|ok");
    });

    // Trigger a mid-session 401 from an unrelated endpoint
    fireEvent.click(screen.getByRole("button", { name: "触发401请求" }));

    const alertBanner = await screen.findByRole("alert");
    expect(within(alertBanner).getByText(/当前凭证无效或已过期/)).toBeInTheDocument();
    expect(within(alertBanner).getByRole("button", { name: "配置凭证" })).toBeInTheDocument();
    expect(within(alertBanner).getByRole("button", { name: "重试验证" })).toBeInTheDocument();
    expect(screen.getByTestId("auth-probe").textContent).toContain("false|none|");

    // Clicking Retry restores auth state when backend accepts
    returnAuthOk = true;
    fireEvent.click(within(alertBanner).getByRole("button", { name: "重试验证" }));
    await waitFor(() => {
      expect(screen.getByTestId("auth-probe").textContent).toBe("true|rev@example.com|ok");
    });
  });

  it("fails closed when /api/v1/auth/me returns 500 or network error", async () => {
    let mode: "500" | "network" = "500";
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) {
        if (mode === "500") return jsonRes({ detail: "boom" }, 500);
        throw new TypeError("Failed to fetch");
      }
      return jsonRes({});
    });

    const first = render(
      <MemoryRouter>
        <PortalProvider>
          <AppShell>
            <WriteStateProbe />
          </AppShell>
        </PortalProvider>
      </MemoryRouter>,
    );

    const banner = await screen.findByRole("alert");
    expect(within(banner).getByText(/无法验证当前身份权限/)).toBeInTheDocument();
    expect(screen.getByTestId("auth-probe").textContent).toContain("false|none|");
    first.unmount();

    mode = "network";
    render(
      <MemoryRouter>
        <PortalProvider>
          <AppShell>
            <WriteStateProbe />
          </AppShell>
        </PortalProvider>
      </MemoryRouter>,
    );

    const banner2 = await screen.findByRole("alert");
    expect(within(banner2).getByText(/已按安全策略锁定写入操作/)).toBeInTheDocument();
    expect(screen.getByTestId("auth-probe").textContent).toContain("false|none|");
  });

  it("CatalogPage retire dialog defaults sync=true and displays synced_chunks, already_retired, and warnings", async () => {
    const deleteUrls: string[] = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/api/v1/documents/jobs")) return jsonRes({ scope_tag: "public", jobs: [] });
      if (url.includes("/api/v1/documents/doc_1") && method === "DELETE") {
        deleteUrls.push(url);
        return jsonRes({
          doc_id: "doc_1",
          scope_tag: "public",
          retired: true,
          already_retired: true,
          blocks_deactivated: 0,
          properties_superseded: 0,
          reviews_dismissed: 0,
          outbox_enqueued: 0,
          synced_chunks: 4,
          warnings: ["mock_warning"],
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
              doc_id: "doc_1",
              file_name: "dup.pdf",
              doc_type: "TDS",
              polymer_family: "PA66",
              manufacturer: "BASF",
              doc_revision: "rev1",
              is_latest_revision: true,
              parse_status: "ready_for_index",
              scope_tag: "public",
              active_block_count: 4,
              searchable_property_count: 2,
              created_at: "2026-12-20T00:00:00Z",
            },
          ],
        });
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter initialEntries={["/catalog"]}>
        <PortalProvider>
          <CatalogPage />
        </PortalProvider>
      </MemoryRouter>,
    );

    fireEvent.click(await screen.findByRole("button", { name: "下架文档" }));
    const dlg = await screen.findByRole("alertdialog");
    const syncCheckbox = within(dlg).getByRole("checkbox", {
      name: /下架后立即同步向量库/,
    }) as HTMLInputElement;
    expect(syncCheckbox.checked).toBe(true);
    fireEvent.click(within(dlg).getByRole("button", { name: "确认下架文档" }));

    await waitFor(() => {
      expect(deleteUrls[0]).toContain("sync=true");
      expect(screen.getByText(/already_retired/)).toBeInTheDocument();
      expect(screen.getByText(/同步向量 4/)).toBeInTheDocument();
      expect(screen.getByText(/mock_warning/)).toBeInTheDocument();
    });
  });

  it("IntegrationsPage exposes /openapi-full.json and /docs-full links distinct from 15-path public schema", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <IntegrationsPage />
        </PortalProvider>
      </MemoryRouter>,
    );

    const fullSpec = await screen.findByRole("link", { name: /完整规范 \/openapi-full\.json/ });
    const fullDocs = screen.getByRole("link", { name: /完整文档 \/docs-full/ });
    expect(fullSpec).toHaveAttribute("href", "/openapi-full.json");
    expect(fullDocs).toHaveAttribute("href", "/docs-full");
    expect(screen.getByText(/15 路径/)).toBeInTheDocument();
    expect(screen.getByText(/不会自动附带门户/)).toBeInTheDocument();
    expect(screen.getByText(/curl -sS -H "X-API-Key: <YOUR_API_KEY>" '.*\/openapi-full\.json'/)).toBeInTheDocument();
  });

  it("ReviewQueueTab calls server batch-decide and renders succeeded/skipped/failed summary", async () => {
    const batchBodies: Array<Record<string, unknown>> = [];
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/api/v1/review-queue/batch-decide")) {
        batchBodies.push(JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>);
        return jsonRes({
          action: "approve",
          requested_count: 2,
          succeeded_ids: [101],
          skipped_ids: [102],
          failed: [{ review_id: 103, code: "forbidden_scope", detail: "access denied" }],
          synced_docs: 0,
          warnings: [],
        });
      }
      if (url.includes("/api/v1/review/queue")) {
        return jsonRes({
          scope_tag: "public",
          status: "open",
          total: 2,
          limit: 20,
          offset: 0,
          items: [
            {
              review_id: 101,
              prop_id: "p_101",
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
              grade_id: "g1",
              canonical_grade: "PA66-A",
              property_name_std: "tensile_strength",
              review_status: "pending_review",
              trust_level: "model_extracted",
              raw_value_str: "100",
              raw_unit: "MPa",
              value_role: "typical",
              condition_state: "dry",
              conflict_group_id: null,
              si_lower: 100,
              si_upper: 100,
            },
            {
              review_id: 102,
              prop_id: "p_102",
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
              grade_id: "g1",
              canonical_grade: "PA66-B",
              property_name_std: "tensile_strength",
              review_status: "pending_review",
              trust_level: "model_extracted",
              raw_value_str: "110",
              raw_unit: "MPa",
              value_role: "typical",
              condition_state: "dry",
              conflict_group_id: null,
              si_lower: 110,
              si_upper: 110,
            },
          ],
        });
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

    const selectAll = await screen.findByLabelText("全选或反选当前页");
    fireEvent.click(selectAll);
    fireEvent.change(screen.getByLabelText("批量审核备注"), { target: { value: "批量核验通过" } });
    fireEvent.click(screen.getByRole("button", { name: "批量批准 (2)" }));

    await waitFor(() => {
      expect(batchBodies).toHaveLength(1);
      expect(batchBodies[0]).toMatchObject({
        review_ids: [101, 102],
        action: "approve",
        note: "批量核验通过",
      });
      expect(screen.getByText(/成功 1 条 · 跳过 1 条 · 失败 1 条/)).toBeInTheDocument();
      expect(screen.getByText(/forbidden_scope/)).toBeInTheDocument();
    });

    // Batch reject also routes through server batch-decide
    const selectAllAgain = await screen.findByLabelText("全选或反选当前页");
    fireEvent.click(selectAllAgain);
    fireEvent.change(screen.getByLabelText("批量审核备注"), { target: { value: "批量驳回" } });
    fireEvent.click(screen.getByRole("button", { name: "批量驳回 (2)" }));

    await waitFor(() => {
      expect(batchBodies).toHaveLength(2);
      expect(batchBodies[1]).toMatchObject({
        review_ids: [101, 102],
        action: "reject",
        note: "批量驳回",
      });
    });
  });

  it("EvidenceDrawer shows fallback badge only when parser_fingerprint starts with pypdf_fallback", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/api/v1/evidence/blk_fallback")) {
        return jsonRes({
          found: true,
          block_id: "blk_fallback",
          doc_id: "doc_fb",
          file_name: "fallback.pdf",
          page_no: 1,
          page_span: [1],
          block_type: "text",
          parse_status: "ready_for_index",
          parser_fingerprint: "  PYPDF_FALLBACK:v1  ",
          content_text: "plain fallback text",
        });
      }
      if (url.includes("/api/v1/evidence/blk_mineru")) {
        return jsonRes({
          found: true,
          block_id: "blk_mineru",
          doc_id: "doc_mn",
          file_name: "mineru.pdf",
          page_no: 1,
          page_span: [1],
          block_type: "text",
          parse_status: "ready_for_index",
          parser_fingerprint: "mineru:pipeline:v2",
          content_text: "structured text",
        });
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <AppShell>
            <WriteStateProbe />
          </AppShell>
        </PortalProvider>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: "打开降级证据" }));
    expect(await screen.findByText("纯文本降级解析（无表格还原）")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "关闭证据抽屉" }));

    fireEvent.click(screen.getByRole("button", { name: "打开正常证据" }));
    await screen.findByText("structured text");
    expect(screen.queryByText("纯文本降级解析（无表格还原）")).not.toBeInTheDocument();
  });

  it("ignores delayed 401 from previous credential generation after saving new valid credentials", async () => {
    let rejectOld!: () => void;
    let calls = 0;
    function CredRaceProbe() {
      const { canWrite, authMe, authError, saveCredentials } = usePortal();
      return (
        <div>
          <div data-testid="race-probe">
            {String(canWrite)}|{authMe?.caller_id ?? "none"}|{authError ?? "ok"}
          </div>
          <button
            type="button"
            onClick={() => {
              void apiClient.getCatalogDocuments({ caller_scope_filter: "public" }).catch(() => {});
            }}
          >
            发起旧请求
          </button>
          <button
            type="button"
            onClick={() => saveCredentials("pk_new_valid", "public", "api_key")}
          >
            保存新凭证
          </button>
        </div>
      );
    }

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/api/v1/catalog/documents")) {
        calls += 1;
        if (calls === 1) {
          return await new Promise<Response>((resolve) => {
            rejectOld = () => resolve(jsonRes({ detail: "old_expired" }, 401));
          });
        }
      }
      return jsonRes({});
    });

    setStoredApiKey("pk_old");
    render(
      <MemoryRouter>
        <PortalProvider>
          <AppShell>
            <CredRaceProbe />
          </AppShell>
        </PortalProvider>
      </MemoryRouter>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("race-probe").textContent).toBe("true|rev@example.com|ok");
    });

    // Start in-flight request with old credential generation, then replace credential
    fireEvent.click(screen.getByRole("button", { name: "发起旧请求" }));
    fireEvent.click(screen.getByRole("button", { name: "保存新凭证" }));
    await waitFor(() => {
      expect(screen.getByTestId("race-probe").textContent).toBe("true|rev@example.com|ok");
    });

    // Now the old request returns 401 — must NOT overwrite or lock the new credential session
    rejectOld();
    await new Promise((r) => setTimeout(r, 30));
    expect(screen.getByTestId("race-probe").textContent).toBe("true|rev@example.com|ok");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("ReviewQueueTab aborts subsequent chunks immediately on 401 and preserves checked items", async () => {
    const batchCalls: number[][] = [];
    const manyItems = Array.from({ length: 5 }, (_, idx) => ({
      review_id: idx + 1,
      prop_id: `p_${idx + 1}`,
      block_id: `blk_${idx + 1}`,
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
      grade_id: "g1",
      canonical_grade: "PA66-A",
      property_name_std: "tensile_strength",
      review_status: "pending_review",
      trust_level: "model_extracted",
      raw_value_str: "100",
      raw_unit: "MPa",
      value_role: "typical",
      condition_state: "dry",
      conflict_group_id: null,
      si_lower: 100,
      si_upper: 100,
    }));

    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/api/v1/review-queue/batch-decide")) {
        const parsed = JSON.parse(String(init?.body ?? "{}")) as { review_ids: number[] };
        batchCalls.push(parsed.review_ids);
        return jsonRes({ detail: "expired" }, 401);
      }
      if (url.includes("/api/v1/review/queue")) {
        return jsonRes({
          scope_tag: "public",
          status: "open",
          total: manyItems.length,
          limit: 20,
          offset: 0,
          items: manyItems,
        });
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <ReviewQueueTab batchChunkSize={2} />
        </PortalProvider>
      </MemoryRouter>,
    );

    const selectAll = await screen.findByLabelText("全选或反选当前页");
    fireEvent.click(selectAll);
    fireEvent.click(screen.getByRole("button", { name: "批量批准 (5)" }));

    await waitFor(() => {
      expect(batchCalls).toHaveLength(1);
      expect(batchCalls[0]).toEqual([1, 2]);
      expect(screen.getByText(/失败 2 条/)).toBeInTheDocument();
    });
    expect((screen.getByLabelText("选择审核条目 #1") as HTMLInputElement).checked).toBe(true);
    expect((screen.getByLabelText("选择审核条目 #5") as HTMLInputElement).checked).toBe(true);
  });
});
