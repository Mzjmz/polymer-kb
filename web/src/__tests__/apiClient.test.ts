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
import type { GatedPropertyFact } from "../api/types";
import {
  buildComparisonXlsxBytes,
  buildGradeComparisonMatrix,
  sanitizeSpreadsheetCell,
  serializeComparisonCsv,
  serializeComparisonExcelXml,
} from "../utils/exportCompare";
import {
  EXTENDED_POLYMER_FAMILIES,
  EXTENDED_PROPERTY_VOCABULARY,
  formatDisplayUnit,
  formatPropertyLabel,
} from "../utils/format";
import { extractBboxesForPage } from "../components/EvidenceDrawer";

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
    expect(cancelled.reason).toContain("网关已向服务端发送中断信号并释放并发槽位");
    expect(cancelled.reason).not.toContain("是否已停止上游模型调用目前未知");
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

  it("handles answer_revised and answer_abstained SSE frames in postAnswerStream", async () => {
    const encoder = new TextEncoder();
    const makeDonePayload = (overrides: Record<string, unknown> = {}) => ({
      query: "PA66 阻燃机理",
      resolved_query: "PA66 无卤阻燃机理",
      route: {
        mode: "B",
        triggered_mode_a: false,
        trigger_reasons: ["mechanism_intent"],
        has_mechanism_intent: true,
        routing_enabled: true,
      },
      abstained: false,
      abstention_reason: null,
      answer_text: "修订后最终回答",
      structured_answer_text: null,
      mechanism_answer_text: "修订后机理回答",
      citations: [],
      warnings: [],
      verification_status: "verified_patched",
      verification_patch_count: 2,
      query_response: {
        query: "PA66 阻燃机理",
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
      ...overrides,
    });

    const revisedStream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(
            'event: token\ndata: {"delta":"初稿文本","stage":"synthesizing","elapsed_ms":30}\n\n',
          ),
        );
        controller.enqueue(
          encoder.encode(
            'event: answer_revised\ndata: {"answer_text":"修订后最终回答","mechanism_answer_text":"修订后机理回答","verification_status":"verified_patched","verification_patch_count":2}\n\n',
          ),
        );
        controller.enqueue(
          encoder.encode(`event: done\ndata: ${JSON.stringify(makeDonePayload())}\n\n`),
        );
        controller.close();
      },
    });

    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(revisedStream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream", "X-Request-ID": "req_rev_1" },
      }),
    );

    const revisedEvents: Array<{ answer_text: string; verification_patch_count?: number }> = [];
    const res1 = await apiClient.postAnswerStream(
      {
        query: "PA66 阻燃机理",
        conversation_history: [{ query: "PA66 牌号有哪些", answer_summary: "Zytel 70G33L" }],
      },
      {
        onRevised: (evt) => revisedEvents.push(evt),
      },
    );
    expect(revisedEvents).toHaveLength(1);
    expect(revisedEvents[0].answer_text).toBe("修订后最终回答");
    expect(revisedEvents[0].verification_patch_count).toBe(2);
    expect(res1.data.resolved_query).toBe("PA66 无卤阻燃机理");

    const abstainedStream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(
            'event: answer_abstained\ndata: {"answer_text":"证据不足，拒答","abstention_reason":"unverified_citations","verification_status":"verified_patched"}\n\n',
          ),
        );
        controller.enqueue(
          encoder.encode(
            `event: done\ndata: ${JSON.stringify(
              makeDonePayload({
                abstained: true,
                abstention_reason: "unverified_citations",
                answer_text: "证据不足，拒答",
              }),
            )}\n\n`,
          ),
        );
        controller.close();
      },
    });

    vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(abstainedStream, {
        status: 200,
        headers: { "Content-Type": "text/event-stream" },
      }),
    );

    const abstainedEvents: Array<{ answer_text: string; abstention_reason?: string | null }> = [];
    const res2 = await apiClient.postAnswerStream(
      { query: "未知材料机理" },
      { onAbstained: (evt) => abstainedEvents.push(evt) },
    );
    expect(abstainedEvents).toHaveLength(1);
    expect(abstainedEvents[0].abstention_reason).toBe("unverified_citations");
    expect(res2.data.abstained).toBe(true);
  });

  it("streams Mode D postProjectAdviseStream events including snapshot, literature, token, proposal_revised, and done", async () => {
    setStoredApiKey("pkb_workbench_key");
    const encoder = new TextEncoder();
    const snapshotObj = {
      project_id: "prj_123",
      project_code: "epoxy_fr",
      scope_tag: "project:epoxy_fr",
      title: "环氧阻燃课题",
      polymer_family: "EPOXY",
      status: "active",
      target_spec: [],
      constraints: {},
      run_count: 2,
      runs: [],
      target_gaps: [],
      lineage_deltas: [],
      redlines: [],
      joint_feasible: false,
      joint_best_run_code: "R02",
      joint_must_met_count: 1,
      joint_must_total: 2,
      joint_summary: "1/2 must targets met",
    };
    const doeObj = {
      method: "orthogonal_l4",
      confidence: "medium",
      n_runs_used: 2,
      active_factors: [],
      candidates: [],
      notes: [],
      surrogate_model: "linear_ridge",
      loocv_r2: 0.85,
      loocv_rmse: 1.2,
      uncertainty_tier: "medium",
      ul94_modeling: null,
    };
    const litRef = {
      doc_id: "doc_lit_1",
      block_id: "blk_lit_1",
      page_no: 3,
      file_name: "epoxy_fr.pdf",
      excerpt: "磷氮协效成炭",
    };
    const adviseDone = {
      project_code: "epoxy_fr",
      query: "如何提升冲击强度同时保持 V-0？",
      mode: "D",
      abstained: false,
      abstention_reason: null,
      proposal_text: "修复后的建议：调整增韧剂至 6 wt%。",
      snapshot: snapshotObj,
      literature_refs: [litRef],
      guardrail_warnings: [{ code: "WT_SUM", severity: "warning", message: "已自动修正配方守恒" }],
      doe_recommendation: doeObj,
      blocked_by_guardrail: false,
      self_repair_attempted: true,
      self_repair_succeeded: true,
    };

    const adviseStream = new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(
          encoder.encode(
            `event: stage\ndata: ${JSON.stringify({ stage: "snapshot", label: "正在分析课题快照...", elapsed_ms: 5 })}\n\n`,
          ),
        );
        controller.enqueue(
          encoder.encode(
            `event: snapshot\ndata: ${JSON.stringify({ snapshot: snapshotObj, doe_recommendation: doeObj, elapsed_ms: 25 })}\n\n`,
          ),
        );
        controller.enqueue(
          encoder.encode(
            `event: literature\ndata: ${JSON.stringify({ literature_refs: [litRef], elapsed_ms: 40 })}\n\n`,
          ),
        );
        controller.enqueue(
          encoder.encode(
            `event: token\ndata: ${JSON.stringify({ delta: "初稿建议", elapsed_ms: 60 })}\n\n`,
          ),
        );
        controller.enqueue(
          encoder.encode(
            `event: proposal_revised\ndata: ${JSON.stringify({
              proposal_text: adviseDone.proposal_text,
              blocked_by_guardrail: false,
              self_repair_attempted: true,
              self_repair_succeeded: true,
              guardrail_warnings: adviseDone.guardrail_warnings,
              elapsed_ms: 95,
            })}\n\n`,
          ),
        );
        controller.enqueue(
          encoder.encode(`event: done\ndata: ${JSON.stringify(adviseDone)}\n\n`),
        );
        controller.close();
      },
    });

    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(adviseStream, {
        status: 200,
        headers: {
          "Content-Type": "text/event-stream",
          "X-Request-ID": "req_advise_01",
        },
      }),
    );

    const seenStages: string[] = [];
    let gotSnapshot = false;
    let gotLitCount = 0;
    let tokens = "";
    let revisedProposal = "";

    const res = await apiClient.postProjectAdviseStream(
      "epoxy_fr",
      { query: "如何提升冲击强度同时保持 V-0？", caller_scope_filter: "project:epoxy_fr" },
      {
        onStage: (e) => seenStages.push(e.stage),
        onSnapshot: (e) => {
          gotSnapshot = e.snapshot.project_code === "epoxy_fr" && e.doe_recommendation.method === "orthogonal_l4";
        },
        onLiterature: (e) => {
          gotLitCount = e.literature_refs.length;
        },
        onToken: (e) => {
          tokens += e.delta;
        },
        onProposalRevised: (e) => {
          revisedProposal = e.proposal_text;
        },
      },
    );

    expect(fetchSpy.mock.calls[0][0]).toBe("/api/v1/projects/epoxy_fr/advise/stream");
    expect((fetchSpy.mock.calls[0][1]?.headers as Record<string, string>)["X-API-Key"]).toBe("pkb_workbench_key");
    expect(seenStages).toEqual(["snapshot"]);
    expect(gotSnapshot).toBe(true);
    expect(gotLitCount).toBe(1);
    expect(tokens).toBe("初稿建议");
    expect(revisedProposal).toContain("调整增韧剂");
    expect(res.data.self_repair_succeeded).toBe(true);
    expect(res.requestId).toBe("req_advise_01");
  });

  it("rejects with not_found on Mode D postProjectAdviseStream HTTP 404 without duplicate POST", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      mockJsonResponse(
        {
          detail: "project not found or out of scope",
          error: {
            code: "not_found_or_out_of_scope",
            message: "project not found or out of scope",
            request_id: "req_advise_404",
          },
        },
        404,
        { "X-Request-ID": "req_advise_404" },
      ),
    );

    await expect(
      apiClient.postProjectAdviseStream("missing_proj", {
        query: "如何提升阻燃等级？",
        caller_scope_filter: "project:missing_proj",
      }),
    ).rejects.toMatchObject({
      name: "ApiClientError",
      structured: {
        kind: "not_found",
        status: 404,
        requestId: "req_advise_404",
      },
    });
    expect(fetchSpy).toHaveBeenCalledTimes(1);
    expect(fetchSpy.mock.calls[0][0]).toBe("/api/v1/projects/missing_proj/advise/stream");
  });

  it("supports getEvidencePageImageBlob, feedback endpoints, and 409 frozen v1 read-only errors", async () => {
    setStoredApiKey("pkb_pdf_key");
    const origCreateObjectUrl = URL.createObjectURL;
    const createUrlMock = vi.fn().mockReturnValue("blob:mock-pdf-page");
    Object.defineProperty(URL, "createObjectURL", {
      value: createUrlMock,
      configurable: true,
      writable: true,
    });

    const pngBytes = new Uint8Array([137, 80, 78, 71]);
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(
      new Response(pngBytes, {
        status: 200,
        headers: {
          "Content-Type": "image/png",
          "X-PDF-Page-No": "2",
          "X-PDF-Page-Count": "8",
          "X-PDF-Page-Width": "595",
          "X-PDF-Page-Height": "842",
          "X-PDF-BBox-Space": "normalized_1000",
        },
      }),
    );

    try {
      const img = await apiClient.getEvidencePageImageBlob("blk_p2_tbl", {
        page_no: 2,
        caller_scope_filter: "public",
        scale: 1.5,
      });
      expect(img).toEqual({
        blobUrl: "blob:mock-pdf-page",
        pageNo: 2,
        pageCount: 8,
        width: 595,
        height: 842,
        bboxSpace: "normalized_1000",
      });
      expect(createUrlMock).toHaveBeenCalledTimes(1);
      expect(fetchSpy.mock.calls[0][0]).toContain("/api/v1/evidence/blk_p2_tbl/page-image?");
      expect(fetchSpy.mock.calls[0][1]?.cache).toBe("no-store");
      expect((fetchSpy.mock.calls[0][1]?.headers as Record<string, string>)["X-API-Key"]).toBe("pkb_pdf_key");
    } finally {
      Object.defineProperty(URL, "createObjectURL", {
        value: origCreateObjectUrl,
        configurable: true,
        writable: true,
      });
    }

    // 200 with non-image Content-Type rejects with clean ApiClientError
    fetchSpy.mockResolvedValueOnce(
      new Response("<html>not an image</html>", {
        status: 200,
        headers: {
          "Content-Type": "text/html; charset=utf-8",
          "X-Request-ID": "req_non_image",
        },
      }),
    );
    await expect(
      apiClient.getEvidencePageImageBlob("blk_bad_ct", { page_no: 1 }),
    ).rejects.toMatchObject({
      name: "ApiClientError",
      structured: {
        kind: "server",
        status: 200,
        requestId: "req_non_image",
      },
    });

    // Body read AbortError maps to ApiClientError(kind: "cancelled")
    const abortRes = new Response(new Uint8Array([1, 2, 3]), {
      status: 200,
      headers: { "Content-Type": "image/png" },
    });
    vi.spyOn(abortRes, "blob").mockRejectedValueOnce(new DOMException("Aborted", "AbortError"));
    fetchSpy.mockResolvedValueOnce(abortRes);
    await expect(
      apiClient.getEvidencePageImageBlob("blk_abort_blob", { page_no: 1 }),
    ).rejects.toMatchObject({
      name: "ApiClientError",
      structured: {
        kind: "cancelled",
      },
    });

    // Body read network error maps to structured ApiClientError(kind: "network")
    const netErrRes = new Response(new Uint8Array([1, 2, 3]), {
      status: 200,
      headers: { "Content-Type": "image/png", "X-Request-ID": "req_blob_net" },
    });
    vi.spyOn(netErrRes, "blob").mockRejectedValueOnce(new TypeError("stream disconnected"));
    fetchSpy.mockResolvedValueOnce(netErrRes);
    await expect(
      apiClient.getEvidencePageImageBlob("blk_net_blob", { page_no: 1 }),
    ).rejects.toMatchObject({
      name: "ApiClientError",
      structured: {
        kind: "network",
        requestId: "req_blob_net",
      },
    });

    // 404 pdf_source_unavailable graceful error
    fetchSpy.mockResolvedValueOnce(
      mockJsonResponse({ detail: "pdf_source_unavailable" }, 404),
    );
    await expect(
      apiClient.getEvidencePageImageBlob("blk_missing_pdf", { page_no: 1 }),
    ).rejects.toMatchObject({
      structured: {
        kind: "not_found",
        status: 404,
        code: "pdf_source_unavailable",
      },
    });

    // postFeedback success
    fetchSpy.mockResolvedValueOnce(
      mockJsonResponse({
        feedback_id: 7,
        scope_tag: "public",
        query: "PA66 拉伸强度",
        rating: "up",
      }),
    );
    const fbRes = await apiClient.postFeedback({
      query: "PA66 拉伸强度",
      rating: "up",
      caller_scope_filter: "public",
    });
    expect(fbRes.data.feedback_id).toBe(7);

    // postFeedback 409 FROZEN_V1_WRITE_BLOCKED
    fetchSpy.mockResolvedValueOnce(
      mockJsonResponse(
        {
          error: {
            code: "FROZEN_V1_WRITE_BLOCKED",
            message: "Refusing write to frozen v1 database",
            request_id: "req_frozen_1",
          },
        },
        409,
      ),
    );
    await expect(
      apiClient.postFeedback({ query: "PA66", rating: "down" }),
    ).rejects.toMatchObject({
      structured: {
        kind: "conflict",
        status: 409,
        code: "FROZEN_V1_WRITE_BLOCKED",
        reason: expect.stringContaining("冻结的 v1 只读基线"),
      },
    });
  });

  it("supports workbench clone, multipart import, review queue, and review decision endpoints", async () => {
    setStoredApiKey("pkb_wb_key");
    const fetchSpy = vi.spyOn(globalThis, "fetch");

    // postCloneRun
    fetchSpy.mockResolvedValueOnce(
      mockJsonResponse({
        project_code: "epoxy_fr",
        parent_run_code: "R01",
        new_run_code: "R02",
        scope_tag: "project:epoxy_fr",
        dry_run: true,
        valid: true,
        wt_sum: 100,
        changed_variables: ["DOPO: 8 -> 10 wt%"],
        runs_imported: 0,
        properties_imported: 0,
        outcomes_imported: 0,
        outbox_enqueued: 0,
        issues: [],
        warnings: [],
        sync_summary: null,
      }),
    );
    const cloneRes = await apiClient.postCloneRun("epoxy_fr", {
      parent_run_code: "R01",
      new_run_code: "R02",
      dry_run: true,
    });
    expect(cloneRes.data.valid).toBe(true);
    expect(fetchSpy.mock.calls[0][0]).toBe("/api/v1/projects/epoxy_fr/runs/clone");

    // postImportProject (FormData without manual Content-Type)
    fetchSpy.mockResolvedValueOnce(
      mockJsonResponse({
        project_code: "epoxy_fr",
        project_id: "prj_1",
        scope_tag: "project:epoxy_fr",
        dry_run: true,
        valid: true,
        runs_imported: 2,
        properties_imported: 4,
        outcomes_imported: 1,
        outbox_enqueued: 0,
        issues: [],
        sync_summary: null,
        warnings: [],
      }),
    );
    const fakeFile = new File(["{}"], "exp.json", { type: "application/json" });
    const importRes = await apiClient.postImportProject(fakeFile, {
      dry_run: true,
      sync: false,
      allow_v1_write: false,
    });
    expect(importRes.data.runs_imported).toBe(2);
    const importInit = fetchSpy.mock.calls[1][1];
    expect(importInit?.body).toBeInstanceOf(FormData);
    expect((importInit?.headers as Record<string, string>)["Content-Type"]).toBeUndefined();
    expect((importInit?.headers as Record<string, string>)["X-API-Key"]).toBe("pkb_wb_key");

    // getReviewQueue
    fetchSpy.mockResolvedValueOnce(
      mockJsonResponse({
        scope_tag: "public",
        status: "open",
        total: 1,
        limit: 20,
        offset: 0,
        items: [
          {
            review_id: 42,
            prop_id: "prp_42",
            block_id: "blk_42",
            doc_id: "doc_42",
            file_name: "tds.pdf",
            scope_tag: "public",
            reason_code: "unit_ambiguous",
            is_safe_deferral: true,
            status: "open",
            reviewer_note: null,
            payload_json: null,
            created_at: null,
            resolved_at: null,
            grade_id: "grd_42",
            canonical_grade: "Zytel 70G33L",
            property_name_std: "tensile_strength",
            review_status: "pending_review",
            trust_level: "model_extracted",
            raw_value_str: "200",
            raw_unit: "MPa",
            value_role: "typical",
            condition_state: "dry",
            conflict_group_id: null,
            si_lower: 200,
            si_upper: 200,
          },
        ],
      }),
    );
    const queueRes = await apiClient.getReviewQueue({
      caller_scope_filter: "public",
      status: "open",
      limit: 20,
      offset: 0,
    });
    expect(queueRes.data.total).toBe(1);
    expect(queueRes.data.items[0].review_id).toBe(42);

    // postReviewDecision
    fetchSpy.mockResolvedValueOnce(
      mockJsonResponse({
        review_id: 42,
        action: "approve",
        prop_id: "prp_42",
        review_status: "approved",
        trust_level: "expert_verified",
        conflict_group_id: null,
        outbox_seq_ids: [101],
        rechecked_singleton_ids: [],
        restored_auto_approved_ids: [],
        demoted_pending_ids: [],
        secondary_conflict_groups: [],
      }),
    );
    const decRes = await apiClient.postReviewDecision(42, {
      action: "approve",
      caller_scope_filter: "public",
      reviewer_note: "verified against TDS",
    });
    expect(decRes.data.review_status).toBe("approved");
    expect(fetchSpy.mock.calls[3][0]).toBe("/api/v1/review/42/decision");
  });
});

describe("exportCompare", () => {
  const sampleFacts: GatedPropertyFact[] = [
    {
      prop_id: "p1",
      doc_id: "doc_1",
      doc_revision: "rev1",
      block_id: "blk_1",
      grade_id: "grd_a",
      canonical_grade: "=CMD|' /C calc'!A0",
      polymer_family: "PA66",
      manufacturer: "+DuPont",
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
    },
    {
      prop_id: "p2",
      doc_id: "doc_2",
      doc_revision: "rev1",
      block_id: "blk_2",
      grade_id: "grd_b",
      canonical_grade: "Ultramid A3EG6",
      polymer_family: "PA66",
      manufacturer: "BASF",
      property_category: "Thermal",
      property_name_std: "hdt",
      property_name_raw: "HDT",
      value_role: "typical",
      raw_value_str: "250",
      raw_unit: "degC",
      value_relation: "exact",
      si_lower: 250,
      si_lower_inclusive: true,
      si_upper: 250,
      si_upper_inclusive: true,
      is_approximate: false,
      si_unit: "degC",
      enum_value_std: null,
      trust_level: "expert_verified",
      review_status: "approved",
      scope_tag: "public",
      match_certainty: "strict_guaranteed",
      predicate_idx: 1,
      conditions: {
        test_standard_raw: "ISO 75",
        test_standard_family: "ISO 75",
        specimen_code: null,
        condition_state: "dry",
        condition_temp_c: null,
        condition_humidity_pct: null,
        condition_load_mpa: 1.8,
        condition_thickness_mm: null,
        condition_frequency_hz: null,
        condition_extra_json: {},
      },
      citation: {
        doc_id: "doc_2",
        block_id: "blk_2",
        evidence_quote: "250 C",
        evidence_page: 3,
        evidence_bbox: null,
        source_row_idx: 2,
        source_col_idx: 1,
        bound_col_header: "Dry",
        bound_footnote_markers: [],
      },
    },
  ];

  it("neutralizes CSV formula injection prefixes and builds Pareto-sorted matrix", () => {
    expect(sanitizeSpreadsheetCell("=SUM(A1:A2)")).toBe("'=SUM(A1:A2)");
    expect(sanitizeSpreadsheetCell(" =1+1")).toBe("' =1+1");
    expect(sanitizeSpreadsheetCell("\u00A0+cmd")).toBe("'\u00A0+cmd");
    expect(sanitizeSpreadsheetCell("\n=1+1")).toBe("'\n=1+1");
    expect(sanitizeSpreadsheetCell("\t=1+1")).toBe("'\t=1+1");
    expect(sanitizeSpreadsheetCell("+123")).toBe("'+123");
    expect(sanitizeSpreadsheetCell("-50")).toBe("'-50");
    expect(sanitizeSpreadsheetCell("-cmd")).toBe("'-cmd");
    expect(sanitizeSpreadsheetCell("@import")).toBe("'@import");
    expect(sanitizeSpreadsheetCell("@SUM")).toBe("'@SUM");
    expect(sanitizeSpreadsheetCell("\tcmd")).toBe("'\tcmd");
    expect(sanitizeSpreadsheetCell("Zytel 70G33L")).toBe("Zytel 70G33L");

    const matrix = buildGradeComparisonMatrix(sampleFacts, ["grd_b"]);
    expect(matrix.properties.map((p) => p.propertyNameStd)).toEqual(["tensile_strength", "hdt"]);
    expect(matrix.rows).toHaveLength(2);
    // Pareto row sorts first
    expect(matrix.rows[0].gradeId).toBe("grd_b");
    expect(matrix.rows[0].isPareto).toBe(true);
    expect(matrix.rows[1].isPareto).toBe(false);

    const csv = serializeComparisonCsv(sampleFacts, ["grd_b"]);
    expect(csv.startsWith("\uFEFF")).toBe(true);
    expect(csv).toContain("'=CMD|' /C calc'!A0");
    expect(csv).toContain("'+DuPont");
    expect(csv).toContain("Ultramid A3EG6");

    const xml = serializeComparisonExcelXml(sampleFacts, ["grd_b"]);
    expect(xml).toContain('<?xml version="1.0" encoding="UTF-8"?>');
    expect(xml).toContain("牌号对比矩阵");
    expect(xml).toContain("放行物性明细");
    expect(xml).toContain("&apos;=CMD|&apos; /C calc&apos;!A0");

    // Illegal XML 1.0 control characters (\x00, \x07) are stripped from SpreadsheetML output
    const dirtyFacts: GatedPropertyFact[] = [
      {
        ...sampleFacts[1],
        canonical_grade: "Ultramid\x00A3\x07EG6",
        manufacturer: "BA\x00SF\x07",
      },
    ];
    const cleanXml = serializeComparisonExcelXml(dirtyFacts, []);
    expect(cleanXml).not.toContain("\x00");
    expect(cleanXml).not.toContain("\x07");
    expect(cleanXml).toContain("UltramidA3EG6");
    expect(cleanXml).toContain("BASF");
  });

  it("scales PDF-point bboxes with page_size into 0..1000 while preserving MinerU 0..1000 bboxes", () => {
    const pdfPointBoxes = extractBboxesForPage(
      [
        {
          page: 2,
          coords: [59.5, 84.2, 297.5, 421],
          page_size: [595, 842],
          coord_space: "pdf_points",
        },
      ],
      2,
      2,
    );
    expect(pdfPointBoxes).toHaveLength(1);
    expect(pdfPointBoxes[0].x0).toBeCloseTo(100, 4);
    expect(pdfPointBoxes[0].y0).toBeCloseTo(100, 4);
    expect(pdfPointBoxes[0].x1).toBeCloseTo(500, 4);
    expect(pdfPointBoxes[0].y1).toBeCloseTo(500, 4);

    // Standard MinerU content_list.json [0..1000] bbox without page_size stays unchanged
    const mineruBoxes = extractBboxesForPage(
      [{ page: 2, coords: [120, 240, 880, 910] }],
      2,
      2,
    );
    expect(mineruBoxes).toEqual([{ x0: 120, y0: 240, x1: 880, y1: 910 }]);
  });

  it("generates genuine OOXML .xlsx ZIP bytes with PK signature, required XML entries, and sanitized cells", () => {
    const bytes = buildComparisonXlsxBytes(sampleFacts, ["grd_b"]);
    // ZIP Local File Header magic: PK\x03\x04
    expect(bytes[0]).toBe(0x50);
    expect(bytes[1]).toBe(0x4b);
    expect(bytes[2]).toBe(0x03);
    expect(bytes[3]).toBe(0x04);

    // EOCD magic must exist near end of stored archive: PK\x05\x06
    const eocdOffset = bytes.length - 22;
    expect(bytes[eocdOffset]).toBe(0x50);
    expect(bytes[eocdOffset + 1]).toBe(0x4b);
    expect(bytes[eocdOffset + 2]).toBe(0x05);
    expect(bytes[eocdOffset + 3]).toBe(0x06);

    const decoded = new TextDecoder("utf-8").decode(bytes);
    expect(decoded).toContain("[Content_Types].xml");
    expect(decoded).toContain("_rels/.rels");
    expect(decoded).toContain("xl/workbook.xml");
    expect(decoded).toContain("xl/_rels/workbook.xml.rels");
    expect(decoded).toContain("xl/styles.xml");
    expect(decoded).toContain("xl/worksheets/sheet1.xml");
    expect(decoded).toContain("xl/worksheets/sheet2.xml");
    expect(decoded).toContain("牌号对比矩阵");
    expect(decoded).toContain("放行物性明细");
    // OWASP CWE-1236 formula injection neutralized in OOXML inlineStr
    expect(decoded).toContain("&apos;=CMD|&apos; /C calc&apos;!A0");
    expect(decoded).toContain("&apos;+DuPont");
  });

  it("exposes 34 polymer families and 33 standard properties with W12-01/W20 Chinese labels", () => {
    expect(EXTENDED_POLYMER_FAMILIES).toHaveLength(34);
    expect(EXTENDED_PROPERTY_VOCABULARY).toHaveLength(33);
    expect(formatPropertyLabel("melt_flow_rate")).toContain("熔体流动速率");
    expect(formatPropertyLabel("limiting_oxygen_index")).toContain("极限氧指数");
    expect(formatPropertyLabel("comparative_tracking_index")).toContain("相比漏电起痕指数");
    expect(formatPropertyLabel("glow_wire_ignition_temp")).toContain("灼热丝起燃温度");
    expect(formatPropertyLabel("glow_wire_flammability_index")).toContain("灼热丝可燃性指数");
    expect(formatPropertyLabel("vicat_softening_temp")).toContain("维卡软化温度");
    expect(formatPropertyLabel("flexural_strain")).toContain("弯曲应变");
    expect(formatPropertyLabel("compressive_strength")).toContain("压缩强度");
    expect(formatPropertyLabel("dissipation_factor")).toContain("介电损耗因数");
    expect(formatPropertyLabel("unnotched_impact_kj_m2")).toContain("无缺口冲击强度");
    expect(formatPropertyLabel("unnotched_impact_j_m")).toContain("无缺口冲击强度");
    expect(formatPropertyLabel("shore_hardness_d")).toContain("邵氏 D 硬度");
    expect(formatPropertyLabel("shore_hardness_a")).toContain("邵氏 A 硬度");
    expect(formatPropertyLabel("surface_resistivity")).toContain("表面电阻率");
    expect(formatPropertyLabel("dielectric_strength")).toContain("介电强度");
    expect(formatPropertyLabel("thermal_conductivity")).toContain("导热系数");
    expect(formatDisplayUnit("1")).toBe("");
    expect(formatDisplayUnit("g/10min")).toBe("g/10min");
  });

  it("supports Wave 12.2 PDF upload/job polling and wet-lab PATCH endpoints", async () => {
    const fetchSpy = vi.spyOn(globalThis, "fetch");
    fetchSpy.mockResolvedValueOnce(
      mockJsonResponse(
        {
          job_id: "job_123",
          status: "queued",
          file_name: "sample.pdf",
          doc_type: "TDS",
          polymer_family: "PEEK",
          scope_tag: "public",
          parser_backend: null,
          doc_id: null,
          blocks_count: 0,
          properties_count: 0,
          outbox_enqueued: 0,
          synced_chunks: 0,
          warnings: [],
          error: null,
          created_at: "2026-12-25T00:00:00Z",
          updated_at: "2026-12-25T00:00:00Z",
        },
        202,
      ),
    );
    const pdfFile = new File(["%PDF-1.4"], "sample.pdf", { type: "application/pdf" });
    const uploadRes = await apiClient.uploadDocumentPdf(pdfFile, {
      doc_type: "TDS",
      polymer_family: "PEEK",
      caller_scope_filter: "public",
      title: "PEEK TDS",
      sync: true,
    });
    expect(uploadRes.status).toBe(202);
    expect(uploadRes.data.job_id).toBe("job_123");
    expect(fetchSpy.mock.calls[0][0]).toBe("/api/v1/documents/upload");
    expect(fetchSpy.mock.calls[0][1]?.body).toBeInstanceOf(FormData);

    fetchSpy.mockResolvedValueOnce(
      mockJsonResponse({
        job_id: "job_123",
        status: "completed",
        file_name: "sample.pdf",
        doc_type: "TDS",
        polymer_family: "PEEK",
        scope_tag: "public",
        parser_backend: "pypdf_fallback",
        doc_id: "doc_peek_1",
        blocks_count: 14,
        properties_count: 5,
        outbox_enqueued: 1,
        synced_chunks: 14,
        warnings: ["MinerU unavailable"],
        error: null,
        created_at: "2026-12-25T00:00:00Z",
        updated_at: "2026-12-25T00:00:05Z",
      }),
    );
    const jobRes = await apiClient.getDocumentUploadJob("job_123", "public");
    expect(jobRes.data.status).toBe("completed");
    expect(jobRes.data.parser_backend).toBe("pypdf_fallback");

    fetchSpy.mockResolvedValueOnce(
      mockJsonResponse({
        valid: true,
        dry_run: false,
        project_code: "epoxy_fr",
        run_code: "R03",
        scope_tag: "project:epoxy_fr",
        overall_status: "passed",
        updated_properties: 1,
        inserted_properties: 1,
        inserted_outcomes: 1,
        changed_fields: ["overall_status", "tensile_strength"],
        outbox_enqueued: 1,
        errors: [],
        warnings: [],
        sync_summary: null,
      }),
    );
    const patchRes = await apiClient.patchRunResults("epoxy_fr", "R03", {
      overall_status: "passed",
      test_results: [
        { property_name_std: "tensile_strength", raw_value_str: "92", raw_unit: "MPa", condition_state: "dry" },
      ],
      outcomes: [{ outcome_type: "observation", severity: "info", summary_text: "测试完成" }],
      dry_run: false,
    });
    expect(fetchSpy.mock.calls[2][0]).toBe("/api/v1/projects/epoxy_fr/runs/R03");
    expect(fetchSpy.mock.calls[2][1]?.method).toBe("PATCH");
    expect(patchRes.data.inserted_properties).toBe(1);
  });
});
