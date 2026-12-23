import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  ApiClientError,
  apiClient,
  makeCancelledWaitError,
  makeEmptyQueryError,
  makeRangeInvalidError,
  setStoredApiKey,
  setStoredScope,
} from "../api/client";

function mockJsonResponse(
  body: unknown,
  status = 200,
  headers: Record<string, string> = {},
): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      "Content-Type": "application/json",
      ...headers,
    },
  });
}

describe("apiClient", () => {
  beforeEach(() => {
    window.sessionStorage.clear();
    window.localStorage.clear();
    vi.restoreAllMocks();
  });

  it("attaches X-API-Key from sessionStorage only and captures X-Request-ID", async () => {
    setStoredApiKey("pkb_test_secret_123");
    setStoredScope("project:demo");
    expect(window.localStorage.getItem("polymer_kb_api_key")).toBeNull();
    expect(window.sessionStorage.getItem("polymer_kb_api_key")).toBe("pkb_test_secret_123");

    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      mockJsonResponse(
        {
          scope_tag: "project:demo",
          profile: "v1",
          db_name: "polymer_kb",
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
            searchable_properties: 2,
            open_reviews: 0,
            outbox_pending: 0,
          },
          family_distribution: [],
          doc_type_distribution: [],
          polymer_families: ["PA66"],
          property_vocabulary: [],
        },
        200,
        { "X-Request-ID": "req_abc123" },
      ),
    );

    const res = await apiClient.getCatalogOverview("project:demo");
    expect(res.requestId).toBe("req_abc123");
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    const [, init] = fetchSpy.mock.calls[0];
    expect((init?.headers as Record<string, string>)["X-API-Key"]).toBe("pkb_test_secret_123");
  });

  it("maps 401/403/429/5xx/404-evidence/network to UX V1.5 4-element errors", async () => {
    const cases: Array<{
      mock: () => void;
      run: () => Promise<unknown>;
      expectedKind: string;
      expectedStep: string;
      needsCreds?: boolean;
    }> = [
      {
        mock: () =>
          vi
            .spyOn(globalThis, "fetch")
            .mockResolvedValueOnce(
              mockJsonResponse(
                { detail: "unauthorized", error: { code: "UNAUTHORIZED", message: "bad key", request_id: "r1" } },
                401,
              ),
            ),
        run: () => apiClient.resolveEntity({ query: "70G33L" }),
        expectedKind: "unauthorized",
        expectedStep: "查询未完成",
        needsCreds: true,
      },
      {
        mock: () =>
          vi
            .spyOn(globalThis, "fetch")
            .mockResolvedValueOnce(
              mockJsonResponse(
                { detail: "forbidden", error: { code: "FORBIDDEN", message: "scope denied", request_id: "r2" } },
                403,
              ),
            ),
        run: () => apiClient.getCatalogOverview("project:secret"),
        expectedKind: "forbidden",
        expectedStep: "查询被拒绝",
        needsCreds: true,
      },
      {
        mock: () =>
          vi
            .spyOn(globalThis, "fetch")
            .mockResolvedValueOnce(mockJsonResponse({ detail: "too many" }, 429)),
        run: () => apiClient.postAnswer({ query: "PA66" }),
        expectedKind: "rate_limited",
        expectedStep: "查询暂未受理",
      },
      {
        mock: () =>
          vi
            .spyOn(globalThis, "fetch")
            .mockResolvedValueOnce(
              mockJsonResponse({ detail: "boom" }, 500, { "X-Request-ID": "req_srv_500" }),
            ),
        run: () => apiClient.postAnswer({ query: "PA66" }),
        expectedKind: "server",
        expectedStep: "查询执行失败",
      },
      {
        mock: () =>
          vi
            .spyOn(globalThis, "fetch")
            .mockResolvedValueOnce(mockJsonResponse({ found: false, block_id: "blk_missing" }, 404)),
        run: () => apiClient.getEvidenceSource("blk_missing", { caller_scope_filter: "public" }),
        expectedKind: "not_found",
        expectedStep: "原文证据加载失败",
      },
      {
        mock: () =>
          vi.spyOn(globalThis, "fetch").mockRejectedValueOnce(new TypeError("Failed to fetch")),
        run: () => apiClient.postAnswer({ query: "PA66" }),
        expectedKind: "network",
        expectedStep: "查询结果未知",
      },
    ];

    for (const c of cases) {
      c.mock();
      try {
        await c.run();
        expect.fail(`Expected error ${c.expectedKind}`);
      } catch (err) {
        expect(err).toBeInstanceOf(ApiClientError);
        const s = (err as ApiClientError).structured;
        expect(s.kind).toBe(c.expectedKind);
        expect(s.step).toBe(c.expectedStep);
        expect(s.reason.length).toBeGreaterThan(0);
        expect(s.impact.length).toBeGreaterThan(0);
        expect(s.nextStep.length).toBeGreaterThan(0);
        if (c.needsCreds) expect(s.needsCredentials).toBe(true);
      }
    }
  });

  it("parses FastAPI 422 validation errors and exposes local 4-element helpers", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      mockJsonResponse(
        {
          detail: [{ loc: ["body", "predicates", 0, "value_si_min"], msg: "must be <= value_si_max" }],
        },
        422,
      ),
    );

    try {
      await apiClient.queryProperties({ predicates: [{ property_name_std: "tensile_strength" }] });
      expect.fail("Expected 422 error");
    } catch (err) {
      const s = (err as ApiClientError).structured;
      expect(s.kind).toBe("validation");
      expect(s.reason).toContain("value_si_min");
    }

    expect(makeEmptyQueryError().step).toBe("提问未发起");
    expect(makeRangeInvalidError(2).reason).toContain("第 2 条");
    const cancelled = makeCancelledWaitError();
    expect(cancelled.step).toBe("已停止前端等待");
    expect(cancelled.reason).toContain("未知");
  });

  it("allows 503 readiness payload so UI renders degraded status details", async () => {
    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      mockJsonResponse(
        {
          status: "degraded",
          postgres_ok: true,
          index_ok: false,
          retrieval_backend: "milvus",
          documents_ready: 4,
          active_blocks: 100,
          searchable_properties: 12,
          outbox_pending: 3,
          detail: "milvus unreachable",
        },
        503,
      ),
    );

    const res = await apiClient.getReadiness();
    expect(res.status).toBe(503);
    expect(res.data.status).toBe("degraded");
    expect(res.data.index_ok).toBe(false);
  });
});
