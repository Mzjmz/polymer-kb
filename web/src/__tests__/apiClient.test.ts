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

  it("streams SSE stage events, ignores keepalive comments, normalizes CRLF, and resolves on done", async () => {
    setStoredApiKey("pkb_sse_secret");
    const encoder = new TextEncoder();
    const ssePayload = [
      ": keepalive\r\n\r\n",
      'event: stage\r\ndata: {"stage":"routing","label":"正在判断路由模式","elapsed_ms":12}\r\n\r\n',
      'event: stage\r\ndata: {"stage":"retrieving","label":"正在检索证据","elapsed_ms":120}\r\n\r\n',
      `event: done\r\ndata: ${JSON.stringify({
        query: "PA66",
        route: {
          mode: "A",
          triggered_mode_a: true,
          trigger_reasons: ["grade_filter_or_lookup"],
          has_mechanism_intent: false,
          routing_enabled: true,
        },
        abstained: false,
        abstention_reason: null,
        answer_text: "ok",
        structured_answer_text: "ok",
        mechanism_answer_text: null,
        citations: [],
        warnings: [],
        query_response: {
          query: "PA66",
          route: {
            mode: "A",
            triggered_mode_a: true,
            trigger_reasons: [],
            has_mechanism_intent: false,
            routing_enabled: true,
          },
          abstained: false,
          abstention_reason: null,
          experiment_id: "E4b",
          gated_structured_facts: null,
          supplementary_context: [],
          mechanism_context: [],
        },
      })}\r\n\r\n`,
    ];

    const stream = new ReadableStream<Uint8Array>({
      start(controller) {
        for (const chunk of ssePayload) {
          controller.enqueue(encoder.encode(chunk));
        }
        controller.close();
      },
    });

    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(stream, {
        status: 200,
        headers: {
          "Content-Type": "text/event-stream; charset=utf-8",
          "X-Request-ID": "req_sse_01",
        },
      }),
    );

    const stages: string[] = [];
    const res = await apiClient.postAnswerStream(
      { query: "PA66", caller_scope_filter: "public" },
      { onStage: (evt) => stages.push(evt.stage) },
    );

    expect(stages).toEqual(["routing", "retrieving"]);
    expect(res.requestId).toBe("req_sse_01");
    expect(res.data.answer_text).toBe("ok");
    const [url, init] = fetchSpy.mock.calls[0];
    expect(url).toBe("/api/v1/answer/stream");
    expect((init?.headers as Record<string, string>)["Accept"]).toBe("text/event-stream");
    expect((init?.headers as Record<string, string>)["X-API-Key"]).toBe("pkb_sse_secret");
  });

  it("throws structured ApiClientError on SSE event:error and on HTTP 401/403/429", async () => {
    const encoder = new TextEncoder();
    const properErrStream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(
            'event: error\ndata: {"code":"INTERNAL","message":"upstream boom","request_id":"req_sse_err"}\n\n',
          ),
        );
        controller.close();
      },
    });

    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(properErrStream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream" },
      }),
    );

    await expect(apiClient.postAnswerStream({ query: "PA66" })).rejects.toMatchObject({
      name: "ApiClientError",
      structured: {
        kind: "server",
        requestId: "req_sse_err",
      },
    });

    for (const [status, expectedKind] of [
      [401, "unauthorized"],
      [403, "forbidden"],
      [429, "rate_limited"],
    ] as const) {
      vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
        mockJsonResponse({ detail: `err ${status}` }, status),
      );
      await expect(apiClient.postAnswerStream({ query: "PA66" })).rejects.toMatchObject({
        name: "ApiClientError",
        structured: { kind: expectedKind, status },
      });
    }
  });

  it("falls back cleanly to POST /api/v1/answer on 404 or 405", async () => {
    for (const status of [404, 405]) {
      const fetchSpy = vi
        .spyOn(globalThis, "fetch")
        .mockResolvedValueOnce(new Response("not found", { status }))
        .mockResolvedValueOnce(
          mockJsonResponse(
            {
              query: "PA66",
              route: {
                mode: "B",
                triggered_mode_a: false,
                trigger_reasons: [],
                has_mechanism_intent: true,
                routing_enabled: true,
              },
              abstained: false,
              abstention_reason: null,
              answer_text: "fallback ok",
              structured_answer_text: null,
              mechanism_answer_text: "fallback ok",
              citations: [],
              warnings: [],
              query_response: {
                query: "PA66",
                route: {
                  mode: "B",
                  triggered_mode_a: false,
                  trigger_reasons: [],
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
            200,
            { "X-Request-ID": `req_fb_${status}` },
          ),
        );

      const res = await apiClient.postAnswerStream({ query: "PA66" });
      expect(res.data.answer_text).toBe("fallback ok");
      expect(res.requestId).toBe(`req_fb_${status}`);
      expect(fetchSpy).toHaveBeenCalledTimes(2);
      expect(fetchSpy.mock.calls[0][0]).toBe("/api/v1/answer/stream");
      expect(fetchSpy.mock.calls[1][0]).toBe("/api/v1/answer");
      fetchSpy.mockRestore();
    }
  });

  it("returns 200 JSON stream responses directly without duplicate POST and rejects malformed done payloads", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      mockJsonResponse(
        {
          query: "PA66",
          route: {
            mode: "A",
            triggered_mode_a: true,
            trigger_reasons: [],
            has_mechanism_intent: false,
            routing_enabled: true,
          },
          abstained: false,
          abstention_reason: null,
          answer_text: "direct json ok",
          structured_answer_text: "direct json ok",
          mechanism_answer_text: null,
          citations: [],
          warnings: [],
          query_response: {
            query: "PA66",
            route: {
              mode: "A",
              triggered_mode_a: true,
              trigger_reasons: [],
              has_mechanism_intent: false,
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
        200,
        { "X-Request-ID": "req_direct_json" },
      ),
    );

    const directRes = await apiClient.postAnswerStream({ query: "PA66" });
    expect(directRes.data.answer_text).toBe("direct json ok");
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    const encoder = new TextEncoder();
    const badStream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode('event: done\ndata: {"invalid":true}\n\n'));
        controller.close();
      },
    });
    fetchSpy.mockResolvedValueOnce(
      new Response(badStream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream", "X-Request-ID": "req_bad_done" },
      }),
    );

    await expect(apiClient.postAnswerStream({ query: "PA66" })).rejects.toMatchObject({
      structured: { kind: "server", requestId: "req_bad_done" },
    });

    // Malformed JSON in event: done throws a descriptive server parse error
    const malformedDoneStream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode("event: done\ndata: {not-valid-json\n\n"));
        controller.close();
      },
    });
    fetchSpy.mockResolvedValueOnce(
      new Response(malformedDoneStream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream", "X-Request-ID": "req_malformed_done" },
      }),
    );
    await expect(apiClient.postAnswerStream({ query: "PA66" })).rejects.toMatchObject({
      structured: {
        kind: "server",
        requestId: "req_malformed_done",
        reason: expect.stringContaining("JSON 解析失败"),
      },
    });

    // HTTP 501 falls back cleanly to non-streaming /api/v1/answer
    fetchSpy.mockReset();
    fetchSpy
      .mockResolvedValueOnce(new Response("Not Implemented", { status: 501 }))
      .mockResolvedValueOnce(
        mockJsonResponse({
          query: "PA66",
          route: {
            mode: "A",
            triggered_mode_a: true,
            trigger_reasons: [],
            has_mechanism_intent: false,
            routing_enabled: true,
          },
          abstained: false,
          abstention_reason: null,
          answer_text: "fallback 501 ok",
          structured_answer_text: null,
          mechanism_answer_text: null,
          citations: [],
          warnings: [],
          query_response: {
            query: "PA66",
            route: {
              mode: "A",
              triggered_mode_a: true,
              trigger_reasons: [],
              has_mechanism_intent: false,
              routing_enabled: true,
            },
            abstained: false,
            abstention_reason: null,
            experiment_id: "E4b",
            gated_structured_facts: null,
            supplementary_context: [],
            mechanism_context: [],
          },
        }),
      );
    const fb501Res = await apiClient.postAnswerStream({ query: "PA66" });
    expect(fb501Res.data.answer_text).toBe("fallback 501 ok");
    expect(fetchSpy).toHaveBeenCalledTimes(2);
    expect(fetchSpy.mock.calls[1][0]).toBe("/api/v1/answer");
  });
});
