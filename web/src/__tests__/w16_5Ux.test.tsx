import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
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

describe("Wave 16.5 Slice 2 frontend UX polish", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.restoreAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("EvidenceDrawer renders pypdf_fallback badge with amber .cond-tag-diff class", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/api/v1/evidence/blk_fb")) {
        return jsonRes({
          found: true,
          block_id: "blk_fb",
          doc_id: "doc_fb",
          file_name: "fallback.pdf",
          page_no: 1,
          page_span: [1],
          block_type: "text",
          parse_status: "ready_for_index",
          parser_fingerprint: "pypdf_fallback:v2",
          content_text: "plain text",
        });
      }
      return jsonRes({});
    });

    function OpenEvidenceBtn() {
      const { openEvidence } = usePortal();
      return (
        <button
          type="button"
          onClick={() => openEvidence({ blockId: "blk_fb", titleHint: "fallback.pdf" })}
        >
          打开证据
        </button>
      );
    }

    render(
      <MemoryRouter>
        <PortalProvider>
          <AppShell>
            <OpenEvidenceBtn />
          </AppShell>
        </PortalProvider>
      </MemoryRouter>,
    );

    fireEvent.click(screen.getByRole("button", { name: "打开证据" }));
    const badge = await screen.findByText("纯文本降级解析（无表格还原）");
    expect(badge).toHaveClass("cond-tag", "cond-tag-diff");
  });

  it("ReviewQueueTab supports 20/50/100/200 page size and optional sync=true checkbox", async () => {
    const queueUrls: string[] = [];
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
          requested_count: 1,
          succeeded_ids: [101],
          skipped_ids: [],
          failed: [],
          synced_docs: 1,
          warnings: [],
        });
      }
      if (url.includes("/api/v1/review/queue")) {
        queueUrls.push(url);
        return jsonRes({
          total: 250,
          limit: 20,
          offset: 0,
          items: [
            {
              review_id: 101,
              prop_id: "prop_101",
              doc_id: "doc_101",
              scope_tag: "public",
              status: "open",
              reason_code: "low_confidence",
              property_name_std: "tensile_strength",
              raw_value_str: "120",
              raw_unit: "MPa",
              condition_state: "dry",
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

    const pageSelect = (await screen.findByLabelText("每页显示条数")) as HTMLSelectElement;
    expect(pageSelect.value).toBe("20");
    expect(queueUrls.some((u) => u.includes("limit=20"))).toBe(true);

    fireEvent.change(pageSelect, { target: { value: "100" } });
    await waitFor(() => {
      expect(queueUrls.some((u) => u.includes("limit=100"))).toBe(true);
    });

    const pageSelectAfter100 = await screen.findByLabelText("每页显示条数");
    fireEvent.change(pageSelectAfter100, { target: { value: "200" } });
    await waitFor(() => {
      expect(queueUrls.some((u) => u.includes("limit=200"))).toBe(true);
    });

    const syncCheckbox = screen.getByLabelText("裁决后立即同步向量库（sync=true）") as HTMLInputElement;
    expect(syncCheckbox.checked).toBe(false);
    fireEvent.click(syncCheckbox);
    expect(syncCheckbox.checked).toBe(true);

    fireEvent.click(await screen.findByLabelText("全选或反选当前页"));
    fireEvent.click(screen.getByRole("button", { name: "批量批准 (1)" }));

    await waitFor(() => {
      expect(batchBodies).toHaveLength(1);
      expect(batchBodies[0].sync).toBe(true);
    });
  });

  it("CatalogPage renders warning callout when document retire returns warnings", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input, init) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      if (url.includes("/api/v1/documents/doc_warn") && init?.method === "DELETE") {
        return jsonRes({
          doc_id: "doc_warn",
          scope_tag: "public",
          already_retired: false,
          blocks_deactivated: 5,
          properties_superseded: 1,
          reviews_dismissed: 0,
          outbox_enqueued: 5,
          synced_chunks: 0,
          warnings: ["sync_failed: milvus offline"],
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
              doc_id: "doc_warn",
              file_name: "warn.pdf",
              doc_type: "TDS",
              polymer_family: "PA66",
              doc_revision: "rev1",
              is_latest_revision: true,
              parse_status: "ready_for_index",
              scope_tag: "public",
              active_blocks: 5,
              searchable_properties: 1,
            },
          ],
        });
      }
      return jsonRes({});
    });

    render(
      <MemoryRouter>
        <PortalProvider>
          <CatalogPage />
        </PortalProvider>
      </MemoryRouter>,
    );

    const retireBtn = await screen.findByRole("button", { name: "下架文档" });
    await waitFor(() => expect(retireBtn).not.toBeDisabled());
    fireEvent.click(retireBtn);
    const confirmBtn = await screen.findByRole("button", { name: "确认下架文档" });
    fireEvent.click(confirmBtn);

    const warningMsg = await screen.findByText(/sync_failed: milvus offline/);
    const callout = warningMsg.closest(".callout");
    expect(callout).toHaveClass("callout-warn");
    expect(callout).not.toHaveClass("callout-ok");
  });

  it("PortalContext keeps canWrite=false and canAdmin=false while auth/me is still loading, without flashing reader warning banner", async () => {
    let resolveAuthMe!: (res: Response) => void;
    vi.spyOn(globalThis, "fetch").mockImplementation((input) => {
      const url = String(input);
      if (url.includes("/readyz")) return Promise.resolve(jsonRes(READY_PAYLOAD));
      if (url.includes("/api/v1/catalog/overview")) return Promise.resolve(jsonRes(OVERVIEW_PAYLOAD));
      if (url.includes("/api/v1/catalog/documents")) {
        return Promise.resolve(jsonRes({ scope_tag: "public", total: 0, limit: 20, offset: 0, items: [] }));
      }
      if (url.includes("/api/v1/auth/me")) {
        return new Promise<Response>((resolve) => {
          resolveAuthMe = resolve;
        });
      }
      return Promise.resolve(jsonRes({}));
    });

    function Probe() {
      const { canWrite, canAdmin, authMeLoading } = usePortal();
      return (
        <div data-testid="probe">{`${String(authMeLoading)}|${String(canWrite)}|${String(canAdmin)}`}</div>
      );
    }

    render(
      <MemoryRouter>
        <PortalProvider>
          <Probe />
          <CatalogPage />
        </PortalProvider>
      </MemoryRouter>,
    );

    expect(screen.getByTestId("probe").textContent).toBe("true|false|false");
    expect(screen.queryByText(/当前账号为只读权限/)).not.toBeInTheDocument();

    resolveAuthMe(jsonRes(REVIEWER_ME));
    await waitFor(() => {
      expect(screen.getByTestId("probe").textContent).toBe("false|true|false");
    });
  });

  it("IntegrationsPage updates auth label, docs links, dual-header curl, and renders .callout-subtle", async () => {
    vi.spyOn(globalThis, "fetch").mockImplementation(async (input) => {
      const url = String(input);
      if (url.includes("/readyz")) return jsonRes(READY_PAYLOAD);
      if (url.includes("/api/v1/catalog/overview")) return jsonRes(OVERVIEW_PAYLOAD);
      if (url.includes("/api/v1/auth/me")) return jsonRes(REVIEWER_ME);
      return jsonRes({});
    });

    const { container } = render(
      <MemoryRouter>
        <PortalProvider>
          <IntegrationsPage />
        </PortalProvider>
      </MemoryRouter>,
    );

    expect(await screen.findByText("API Key / OIDC JWT 强鉴权")).toBeInTheDocument();
    expect(container.querySelector(".callout.callout-subtle")).not.toBeNull();
    expect(container.textContent).toContain("api_key 模式（支持 API Key 与 OIDC JWT）");
    expect(container.textContent).not.toContain("api_key / oidc");
    expect(container.textContent).toContain("X-API-Key: <YOUR_API_KEY>");
    expect(container.textContent).toContain("Authorization: Bearer <OIDC_JWT>");
    expect(container.textContent).toContain("36 路径");
    expect(screen.getByRole("link", { name: /\/docs（需鉴权）/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /\/redoc（需鉴权）/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /\/openapi\.json（需鉴权）/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /\/docs-full（需鉴权）/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /\/openapi-full\.json（需鉴权）/ })).toBeInTheDocument();
  });
});
