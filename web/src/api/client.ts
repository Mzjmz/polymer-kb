import type {
  AdviseLiteratureEvent,
  AdviseSnapshotEvent,
  AdviseStageEvent,
  AdviseTokenEvent,
  AnswerAbstainedEvent,
  AnswerEvidenceEvent,
  AnswerFeedbackCreateResponse,
  AnswerFeedbackListResponse,
  AnswerFeedbackRequest,
  AnswerRequest,
  AnswerResponse,
  AnswerRevisedEvent,
  AnswerStageEvent,
  AnswerStructuredEvent,
  AnswerTokenEvent,
  AuthMeResponse,
  AuthTokenType,
  CatalogDocumentsResponse,
  CatalogGradesResponse,
  CatalogOverviewResponse,
  CloneRunRequest,
  CloneRunResponse,
  ConfirmDraftRequest,
  DocumentRetireResponse,
  DocumentRevisionsResponse,
  DocumentUploadDocType,
  DocumentUploadJobListResponse,
  DocumentUploadJobStatus,
  DoeRecommendation,
  EvidenceSourceResponse,
  ExperimentAdviseRequest,
  ExperimentAdviseResult,
  FeedbackRating,
  GatedQueryResult,
  MultiPropertyFilterQuery,
  OidcBrowserConfigResponse,
  PatchRunResultsRequest,
  PatchRunResultsResponse,
  PdfPageImageResult,
  ProjectAnalysisSnapshot,
  ProjectCreateRequest,
  ProjectImportResponse,
  ProjectLifecycleResponse,
  ProjectListResponse,
  ProjectUpdateRequest,
  ProposalRevisedEvent,
  ReadinessResponse,
  ReportDraftExtractResponse,
  ResolveEntityResponse,
  ReviewBatchDecideRequest,
  ReviewBatchDecideResponse,
  ReviewDecisionRequest,
  ReviewDecisionResponse,
  ReviewQueueResponse,
  StructuredError,
} from "./types";
import { STORAGE_KEYS } from "../utils/constants";
import { isSafeRedirectPath } from "../utils/oidcPkce";

export type UnauthorizedListener = (error: StructuredError, authGen: number) => void;

let authGeneration = 0;
const unauthorizedListeners = new Set<UnauthorizedListener>();

export function getAuthGeneration(): number {
  return authGeneration;
}

export function bumpAuthGeneration(): number {
  authGeneration += 1;
  return authGeneration;
}

export function onUnauthorized(listener: UnauthorizedListener): () => void {
  unauthorizedListeners.add(listener);
  return () => {
    unauthorizedListeners.delete(listener);
  };
}

function emitIfUnauthorized(error: StructuredError, reqAuthGen: number): StructuredError {
  if (error.status === 401 || error.kind === "unauthorized") {
    for (const listener of unauthorizedListeners) {
      try {
        listener(error, reqAuthGen);
      } catch {
        // Keep API error propagation resilient against listener exceptions
      }
    }
  }
  return error;
}

export class ApiClientError extends Error {
  readonly structured: StructuredError;

  constructor(structured: StructuredError) {
    super(`${structured.step}：${structured.reason}`);
    this.name = "ApiClientError";
    this.structured = structured;
  }
}

export interface ApiResult<T> {
  data: T;
  requestId: string | null;
  status: number;
  elapsedMs: number;
}

export function getStoredApiKey(): string {
  try {
    return window.sessionStorage.getItem(STORAGE_KEYS.API_KEY) ?? "";
  } catch {
    return "";
  }
}

export function setStoredApiKey(value: string): void {
  try {
    const trimmed = value.trim();
    if (trimmed) {
      window.sessionStorage.setItem(STORAGE_KEYS.API_KEY, trimmed);
    } else {
      window.sessionStorage.removeItem(STORAGE_KEYS.API_KEY);
    }
  } catch {
    // Ignore storage quota / restriction errors
  }
}

export function getStoredAuthTokenType(): AuthTokenType {
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEYS.AUTH_TOKEN_TYPE)?.trim();
    return raw === "bearer" ? "bearer" : "api_key";
  } catch {
    return "api_key";
  }
}

export function setStoredAuthTokenType(value: AuthTokenType): void {
  try {
    if (value === "bearer") {
      window.sessionStorage.setItem(STORAGE_KEYS.AUTH_TOKEN_TYPE, "bearer");
    } else {
      window.sessionStorage.setItem(STORAGE_KEYS.AUTH_TOKEN_TYPE, "api_key");
    }
  } catch {
    // Ignore storage quota / restriction errors
  }
}

function applyAuthHeader(headers: Record<string, string>): void {
  const secret = getStoredApiKey();
  if (!secret) return;
  if (getStoredAuthTokenType() === "bearer") {
    headers["Authorization"] = `Bearer ${secret}`;
  } else {
    headers["X-API-Key"] = secret;
  }
}

export function getStoredScope(): string {
  try {
    const raw = window.sessionStorage.getItem(STORAGE_KEYS.SCOPE)?.trim();
    return raw || "public";
  } catch {
    return "public";
  }
}

export function setStoredScope(value: string): void {
  try {
    const trimmed = value.trim();
    window.sessionStorage.setItem(STORAGE_KEYS.SCOPE, trimmed || "public");
  } catch {
    // Ignore storage errors
  }
}

export function makeEmptyQueryError(): StructuredError {
  return {
    kind: "validation",
    step: "提问未发起",
    reason: "问题内容不能为空",
    impact: "当前页面已有结果未受影响",
    nextStep: "请输入材料或物性问题后重新提交。",
    retryable: false,
  };
}

export function makeRangeInvalidError(rowIndexOneBased: number): StructuredError {
  return {
    kind: "validation",
    step: "筛选未提交",
    reason: `第 ${rowIndexOneBased} 条物性条件的区间下限大于上限`,
    impact: "已填写的所有筛选条件已保留在当前页面，尚未发送至服务端",
    nextStep: "请修正该行上下限数值后重新筛选。",
    retryable: false,
  };
}

export function makeCancelledWaitError(): StructuredError {
  return {
    kind: "cancelled",
    step: "已停止前端等待",
    reason: "你已主动取消本次请求，网关已向服务端发送中断信号并释放并发槽位",
    impact: "你的原始问句已保留在输入框，此前展示的结果未受影响",
    nextStep: "你可以修改问题后重新提问或直接重试。",
    retryable: true,
  };
}

export function makeDegradedReadinessError(detail?: string | null): StructuredError {
  return {
    kind: "degraded",
    status: 503,
    step: "知识库未完全就绪",
    reason: detail
      ? `底层数据库或向量索引暂不可用（${detail}）`
      : "底层数据库或向量索引暂不可用（具体状态见展开明细）",
    impact: "页面只读配置未受影响，但部分检索功能可能失败",
    nextStep: "请检查 Docker 中 PostgreSQL / Milvus 容器状态后点击“重新检测”。",
    retryable: true,
  };
}

export function makeEvidenceNotFoundError(scope: string, blockId: string, requestId?: string | null): StructuredError {
  return {
    kind: "not_found",
    status: 404,
    requestId: requestId ?? null,
    step: "原文证据加载失败",
    reason: `当前作用域“${scope}”下未找到块 ${blockId}（可能不存在或不在当前作用域内）`,
    impact: "主页面当前问答与筛选结果未受影响",
    nextStep: "请确认顶部作用域设置，或关闭抽屉查看其他引用来源。",
    retryable: false,
  };
}

function extractErrorEnvelope(payload: unknown): {
  code?: string;
  message?: string;
  requestId?: string | null;
  detailText?: string;
  pageCount?: number | null;
} {
  if (!payload || typeof payload !== "object") return {};
  const obj = payload as Record<string, unknown>;
  const errObj = obj.error && typeof obj.error === "object" ? (obj.error as Record<string, unknown>) : null;
  const code =
    typeof errObj?.code === "string"
      ? errObj.code
      : typeof obj.code === "string"
        ? obj.code
        : undefined;
  const message =
    typeof errObj?.message === "string"
      ? errObj.message
      : typeof obj.message === "string"
        ? obj.message
        : undefined;
  const requestId = typeof errObj?.request_id === "string" ? errObj.request_id : null;

  let pageCount: number | null = null;
  const rawPageCount = errObj?.page_count ?? obj.page_count;
  if (typeof rawPageCount === "number" && Number.isInteger(rawPageCount) && rawPageCount > 0) {
    pageCount = rawPageCount;
  } else if (typeof rawPageCount === "string" && /^\d+$/.test(rawPageCount.trim())) {
    const parsed = Number.parseInt(rawPageCount.trim(), 10);
    if (Number.isInteger(parsed) && parsed > 0) pageCount = parsed;
  }

  let detailText: string | undefined;
  if (typeof obj.detail === "string") {
    detailText = obj.detail;
  } else if (Array.isArray(obj.detail)) {
    const parts = obj.detail
      .map((item) => {
        if (!item || typeof item !== "object") return "";
        const rec = item as Record<string, unknown>;
        const loc = Array.isArray(rec.loc) ? rec.loc.filter((p) => p !== "body").join(".") : "";
        const msg = typeof rec.msg === "string" ? rec.msg : "";
        return loc ? `${loc}: ${msg}` : msg;
      })
      .filter(Boolean);
    if (parts.length > 0) detailText = parts.join("；");
  } else if (obj.detail && typeof obj.detail === "object") {
    const detailRec = obj.detail as Record<string, unknown>;
    if (pageCount === null && typeof detailRec.page_count === "number" && Number.isInteger(detailRec.page_count) && detailRec.page_count > 0) {
      pageCount = detailRec.page_count;
    }
    if (typeof detailRec.error === "string") {
      detailText = detailRec.error;
    } else if (typeof detailRec.code === "string") {
      detailText = detailRec.code;
    }
  }

  if (pageCount === null) {
    const textForPageCount = `${message ?? ""} ${detailText ?? ""}`;
    const pcMatch = /page_count\s*[=:]\s*(\d+)|共\s*(\d+)\s*页/i.exec(textForPageCount);
    const matchedStr = pcMatch?.[1] ?? pcMatch?.[2];
    if (matchedStr) {
      const parsed = Number.parseInt(matchedStr, 10);
      if (Number.isInteger(parsed) && parsed > 0) pageCount = parsed;
    }
  }

  return { code, message, requestId, detailText, pageCount };
}

function parseRetryAfterSeconds(raw: string | null | undefined): number | null {
  if (!raw) return null;
  const trimmed = raw.trim();
  if (!trimmed) return null;
  if (/^\d+(?:\.\d+)?$/.test(trimmed)) {
    const secs = Number(trimmed);
    if (Number.isFinite(secs) && secs >= 0) {
      return Math.max(1, Math.ceil(secs));
    }
  }
  const parsedDate = Date.parse(trimmed);
  if (Number.isFinite(parsedDate)) {
    const diffSecs = Math.ceil((parsedDate - Date.now()) / 1000);
    if (diffSecs > 0) return diffSecs;
  }
  return null;
}

export function buildHttpStructuredError(params: {
  status: number;
  payload: unknown;
  scope: string;
  requestId: string | null;
  context?: "evidence" | "pdf" | "readiness" | "default";
  blockId?: string;
  retryAfter?: string | null;
  path?: string;
}): StructuredError {
  const env = extractErrorEnvelope(params.payload);
  const reqId = params.requestId || env.requestId || "未知";
  const rawDetail = env.message || env.detailText;

  if (params.status === 401) {
    return {
      kind: "unauthorized",
      status: 401,
      code: env.code,
      requestId: reqId === "未知" ? null : reqId,
      step: "查询未完成",
      reason: "请求未通过身份认证（缺少 API Key 或凭证无效）",
      impact: "你当前输入的查询条件已保留在页面，服务端未返回业务数据",
      nextStep: "请点击顶部“凭证与作用域”填写有效 API Key 后重试。",
      retryable: true,
      needsCredentials: true,
      rawDetail,
    };
  }

  if (params.status === 403) {
    const isPageOutOfRange =
      env.detailText === "page_out_of_range" ||
      env.code === "page_out_of_range" ||
      /page_out_of_range/i.test(rawDetail ?? "");
    const isPageOutOfBounds =
      isPageOutOfRange ||
      env.detailText === "page_out_of_block_window" ||
      env.code === "page_out_of_block_window" ||
      /page_out_of_block_window/i.test(rawDetail ?? "");
    if (isPageOutOfBounds) {
      const rangeReason = isPageOutOfRange
        ? env.pageCount
          ? `请求的页码超出该文档总页数（共 ${env.pageCount} 页）`
          : "请求的 PDF 页码超出该文档总页数范围"
        : "请求的 PDF 页码超出当前文档或证据块允许翻阅的页码范围";
      return {
        kind: "forbidden",
        status: 403,
        code: env.code ?? (isPageOutOfRange ? "page_out_of_range" : "page_out_of_block_window"),
        requestId: reqId === "未知" ? null : reqId,
        pageCount: env.pageCount ?? null,
        step: "页码超出允许范围",
        reason: rangeReason,
        impact: "当前证据文本溯源不受影响，未切换凭证或作用域",
        nextStep: "请回到合法页码范围（如点击“回到证据页”）或切回文本溯源查看。",
        retryable: false,
        needsCredentials: false,
        rawDetail,
      };
    }

    const isForbiddenRole =
      env.code !== "FORBIDDEN_SCOPE" &&
      (env.code === "FORBIDDEN_ROLE" ||
        /forbidden_role|insufficient\s+role/i.test(rawDetail ?? ""));
    if (isForbiddenRole) {
      return {
        kind: "forbidden",
        status: 403,
        code: env.code ?? "FORBIDDEN_ROLE",
        requestId: reqId === "未知" ? null : reqId,
        step: "操作权限不足",
        reason: "当前账号角色无权执行该写入/管理操作，请使用具备 reviewer/admin 权限的凭证",
        impact: "你的输入内容已保留在页面，服务端未执行任何写入或变更",
        nextStep: "请点击顶部“凭证与作用域”，更换具备 reviewer/admin 权限的 API Key 后重试。",
        retryable: true,
        needsCredentials: true,
        rawDetail,
      };
    }

    return {
      kind: "forbidden",
      status: 403,
      code: env.code,
      requestId: reqId === "未知" ? null : reqId,
      step: "查询被拒绝",
      reason: `当前凭证无权访问作用域“${params.scope}”`,
      impact: "你当前输入的查询条件已保留在页面，未读取或修改任何受限数据",
      nextStep: "请切换至已授权作用域或更换对应 API Key 后重试。",
      retryable: true,
      needsCredentials: true,
      rawDetail,
    };
  }

  if (params.status === 413) {
    const reqPath = params.path ?? "";
    const isPdfUpload = /\/documents\/upload/i.test(reqPath);
    const isExcelOrReportUpload = /\/projects\/import|\/report-drafts\/extract/i.test(reqPath);
    if (isPdfUpload) {
      return {
        kind: "validation",
        status: 413,
        code: env.code ?? "PAYLOAD_TOO_LARGE",
        requestId: reqId === "未知" ? null : reqId,
        step: "上传文件超过大小上限",
        reason: "上传 PDF 超过大小上限（PDF 上限 30 MiB，Excel 表格上限 10 MiB）",
        impact: "本次 PDF 文件未上传入库，已有知识库数据未受影响",
        nextStep: "请压缩 PDF 体积或拆分超大文档后重新上传。",
        retryable: false,
        rawDetail,
      };
    }
    if (isExcelOrReportUpload) {
      return {
        kind: "validation",
        status: 413,
        code: env.code ?? "PAYLOAD_TOO_LARGE",
        requestId: reqId === "未知" ? null : reqId,
        step: "上传文件超过大小上限",
        reason: "上传 Excel/周报文件超过大小上限（Excel/周报上限 10 MiB，PDF 上限 30 MiB）",
        impact: "本次文件未上传入库，已有课题数据未受影响",
        nextStep: "请精简工作表、压缩图片或拆分文件后重新上传。",
        retryable: false,
        rawDetail,
      };
    }
    return {
      kind: "validation",
      status: 413,
      code: env.code ?? "PAYLOAD_TOO_LARGE",
      requestId: reqId === "未知" ? null : reqId,
      step: "请求体超过大小上限",
      reason: "请求体 JSON 超过网关 2 MiB 上限，请精简筛选条件或分页查询",
      impact: "当前页面输入已保留，本次请求未执行",
      nextStep: "请减少筛选条件数量、缩短输入文本或改用分页查询后重试。",
      retryable: false,
      rawDetail,
    };
  }

  if (params.status === 409) {
    const isFrozenV1 =
      env.code === "FROZEN_V1_WRITE_BLOCKED" ||
      /frozen\s*v1/i.test(rawDetail ?? "") ||
      /allow_v1_write/i.test(rawDetail ?? "");
    if (isFrozenV1) {
      return {
        kind: "conflict",
        status: 409,
        code: env.code ?? "FROZEN_V1_WRITE_BLOCKED",
        requestId: reqId === "未知" ? null : reqId,
        step: "写入被冻结 v1 基线拦截",
        reason: "当前数据库处于冻结的 v1 只读基线保护状态，不允许直接写入反馈或业务变更",
        impact: "你的输入内容已保留在页面，冻结的 v1 基线数据保持只读未改动",
        nextStep: "如需写入，请切换至隔离实验库或由管理员显式开启 allow_v1_write 开关。",
        retryable: false,
        rawDetail,
      };
    }
    return {
      kind: "conflict",
      status: 409,
      code: env.code,
      requestId: reqId === "未知" ? null : reqId,
      step: "操作存在状态冲突",
      reason: rawDetail || "目标记录状态冲突或已被修改，无法直接执行本次写入",
      impact: "你的页面输入已保留，本次冲突操作未写入数据库",
      nextStep: "请刷新列表确认最新状态，或处理冲突项后重试。",
      retryable: false,
      rawDetail,
    };
  }

  if (params.status === 404 && params.context === "pdf") {
    return {
      kind: "not_found",
      status: 404,
      code: env.code ?? (env.detailText === "pdf_source_unavailable" ? "pdf_source_unavailable" : undefined),
      requestId: reqId === "未知" ? null : reqId,
      step: "原 PDF 页面暂不可用",
      reason:
        rawDetail === "pdf_source_unavailable"
          ? "当前部署环境未挂载原始 PDF 源文件，无法渲染原页图片"
          : rawDetail || `当前作用域“${params.scope}”下未找到对应的 PDF 页面图像`,
      impact: "文本溯源与表格网格视图仍可正常使用",
      nextStep: "请切回「文本溯源」查看结构化解析内容与单元格高亮。",
      retryable: false,
      rawDetail,
    };
  }

  if (params.status === 404 && params.context === "evidence" && params.blockId) {
    return makeEvidenceNotFoundError(params.scope, params.blockId, reqId === "未知" ? null : reqId);
  }

  if (params.status === 404) {
    return {
      kind: "not_found",
      status: 404,
      code: env.code,
      requestId: reqId === "未知" ? null : reqId,
      step: "请求目标未找到",
      reason: rawDetail || `当前作用域“${params.scope}”下未找到指定资源`,
      impact: "你当前页面的输入与已有结果未受影响",
      nextStep: "请确认资源编号与作用域设置后重试。",
      retryable: false,
      rawDetail,
    };
  }

  if (params.status === 422 || params.status === 400) {
    const isPageOutOfRange =
      params.status === 400 &&
      (env.detailText === "page_out_of_range" ||
        env.code === "page_out_of_range" ||
        /page_out_of_range/i.test(rawDetail ?? ""));
    if (isPageOutOfRange) {
      return {
        kind: "validation",
        status: 400,
        code: env.code ?? "page_out_of_range",
        requestId: reqId === "未知" ? null : reqId,
        pageCount: env.pageCount ?? null,
        step: "页码超出文档范围",
        reason: env.pageCount
          ? `请求的页码超出该文档总页数（共 ${env.pageCount} 页）`
          : "请求的页码超出该文档总页数范围",
        impact: "当前证据文本溯源不受影响，未切换凭证或作用域",
        nextStep: env.pageCount
          ? `请输入 1 至 ${env.pageCount} 之间的页码，或点击“回到证据页”。`
          : "请点击“回到证据页”或切回文本溯源查看。",
        retryable: false,
        rawDetail,
      };
    }
    return {
      kind: "validation",
      status: params.status,
      code: env.code,
      requestId: reqId === "未知" ? null : reqId,
      step: "参数校验未通过",
      reason: rawDetail || "请求参数格式或取值不符合服务端约束",
      impact: "已填写的查询条件已保留在当前页面，未返回业务数据",
      nextStep: "请检查输入参数后重新提交。",
      retryable: false,
      rawDetail,
    };
  }

  if (params.status === 429) {
    const retrySeconds = parseRetryAfterSeconds(params.retryAfter);
    const isUploadQueueFull =
      env.code === "UPLOAD_QUEUE_FULL" ||
      /upload.*queue|queue.*full/i.test(rawDetail ?? "") ||
      (/upload/i.test(params.path ?? "") && /queue|capacity|full|busy/i.test(rawDetail ?? ""));
    const isRateOrAuthLimit =
      env.code === "TOO_MANY_REQUESTS" ||
      env.code === "RATE_LIMITED" ||
      /rate\s*limit|auth|too\s*many\s*requests/i.test(rawDetail ?? "");

    let step = "查询暂未受理";
    let reason = "当前并发检索/合成请求达到网关上限";
    if (isUploadQueueFull) {
      step = "上传队列已满";
      reason = "当前服务端文档上传队列已满，暂无法接收新任务";
    } else if (isRateOrAuthLimit) {
      step = "请求触发限流";
      reason = "当前请求频率或认证尝试已触发网关限流保护";
    }

    return {
      kind: "rate_limited",
      status: 429,
      code: env.code,
      requestId: reqId === "未知" ? null : reqId,
      step,
      reason,
      impact: "你的输入内容已保留在页面，本次请求未执行",
      nextStep:
        retrySeconds !== null
          ? `请等待 ${retrySeconds} 秒后点击“重试”。`
          : "请等待数秒后点击“重试”。",
      retryable: true,
      rawDetail,
    };
  }

  if (params.status === 503 && params.context === "pdf") {
    return {
      kind: "degraded",
      status: 503,
      code: env.code ?? (env.detailText === "pdf_renderer_unavailable" ? "pdf_renderer_unavailable" : undefined),
      requestId: reqId === "未知" ? null : reqId,
      step: "PDF 渲染组件不可用",
      reason: "当前服务端未安装或未启用 PDF 渲染依赖（pypdfium2 / Pillow）",
      impact: "文本溯源与表格网格视图仍可正常使用",
      nextStep: "请切回「文本溯源」查看解析内容，或联系管理员检查 PDF 渲染依赖。",
      retryable: false,
      rawDetail,
    };
  }

  if (params.status === 503 && params.context === "readiness") {
    return makeDegradedReadinessError(rawDetail);
  }

  return {
    kind: "server",
    status: params.status,
    code: env.code,
    requestId: reqId === "未知" ? null : reqId,
    step: "查询执行失败",
    reason: `服务端返回异常（请求编号 ${reqId}，具体内部原因未知）`,
    impact: "你的页面输入已保留，本次未生成新结果，对后端只读知识库数据无写入影响",
    nextStep: "请稍后重试，或凭请求编号联系管理员排查日志。",
    retryable: true,
    rawDetail,
  };
}

interface RequestOptions {
  method?: "GET" | "POST" | "PATCH" | "DELETE";
  body?: unknown;
  formData?: FormData;
  signal?: AbortSignal;
  scope?: string;
  context?: "evidence" | "pdf" | "readiness" | "default";
  blockId?: string;
  allowStatusCodes?: number[];
}

async function apiRequest<T>(path: string, opts: RequestOptions = {}): Promise<ApiResult<T>> {
  const method = opts.method ?? "GET";
  const scope = opts.scope ?? getStoredScope();
  const reqAuthGen = authGeneration;
  const headers: Record<string, string> = {
    Accept: "application/json",
  };
  applyAuthHeader(headers);
  let requestBody: BodyInit | undefined;
  if (opts.formData !== undefined) {
    requestBody = opts.formData;
    // Do NOT set Content-Type manually so browser adds multipart boundary
  } else if (opts.body !== undefined) {
    headers["Content-Type"] = "application/json";
    requestBody = JSON.stringify(opts.body);
  }

  const startedAt = performance.now();
  let res: Response;
  try {
    res = await fetch(path, {
      method,
      headers,
      body: requestBody,
      signal: opts.signal,
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw new ApiClientError(makeCancelledWaitError());
    }
    if (err instanceof Error && err.name === "AbortError") {
      throw new ApiClientError(makeCancelledWaitError());
    }
    if (opts?.signal?.aborted) {
      throw new ApiClientError(makeCancelledWaitError());
    }

    throw new ApiClientError({
      kind: "network",
      step: "查询结果未知",
      reason: "与知识库网关的连接中断或超时，无法确认服务端是否已完成处理",
      impact: "你的页面输入已保留，知识库只读查询不会修改库内数据",
      nextStep: "请先点击顶部就绪状态检查服务连通性，确认正常后重新提交。",
      retryable: true,
      rawDetail: err instanceof Error ? err.message : undefined,
    });
  }

  const requestId = res.headers.get("X-Request-ID");
  const elapsedMs = Math.round(performance.now() - startedAt);
  let payload: unknown = null;
  const contentType = res.headers.get("Content-Type") ?? "";
  if (contentType.includes("application/json")) {
    try {
      payload = await res.json();
    } catch {
      payload = null;
    }
  } else {
    const text = await res.text().catch(() => "");
    try {
      payload = text ? JSON.parse(text) : null;
    } catch {
      payload = text ? { detail: text.slice(0, 300) } : null;
    }
  }

  const allowed = opts.allowStatusCodes ?? [];
  if (!res.ok && !allowed.includes(res.status)) {
    throw new ApiClientError(
      emitIfUnauthorized(
        buildHttpStructuredError({
          status: res.status,
          payload,
          scope,
          requestId,
          context: opts.context,
          blockId: opts.blockId,
          retryAfter: res.headers.get("Retry-After"),
          path,
        }),
        reqAuthGen,
      ),
    );
  }

  if (payload === null) {
    throw new ApiClientError({
      kind: "server",
      status: res.status,
      requestId,
      step: "查询执行失败",
      reason: `服务端返回了无法解析的空响应（请求编号 ${requestId ?? "未知"}，具体内部原因未知）`,
      impact: "你的页面输入已保留，本次未生成新结果，对后端只读知识库数据无写入影响",
      nextStep: "请稍后重试，或凭请求编号联系管理员排查日志。",
      retryable: true,
    });
  }

  return { data: payload as T, requestId, status: res.status, elapsedMs };
}

function buildQueryString(params: Record<string, string | number | boolean | null | undefined>): string {
  const sp = new URLSearchParams();
  for (const [key, val] of Object.entries(params)) {
    if (val === undefined || val === null || val === "") continue;
    sp.set(key, String(val));
  }
  const qs = sp.toString();
  return qs ? `?${qs}` : "";
}

export const apiClient = {
  getReadiness(signal?: AbortSignal): Promise<ApiResult<ReadinessResponse>> {
    return apiRequest<ReadinessResponse>("/readyz", {
      signal,
      context: "readiness",
      allowStatusCodes: [503],
    });
  },

  postAnswer(
    body: AnswerRequest,
    opts?: { signal?: AbortSignal; scope?: string },
  ): Promise<ApiResult<AnswerResponse>> {
    return apiRequest<AnswerResponse>("/api/v1/answer", {
      method: "POST",
      body,
      signal: opts?.signal,
      scope: opts?.scope ?? body.caller_scope_filter,
    });
  },

  async postAnswerStream(
    body: AnswerRequest,
    opts?: {
      signal?: AbortSignal;
      scope?: string;
      onStage?: (evt: AnswerStageEvent) => void;
      onStructured?: (evt: AnswerStructuredEvent) => void;
      onEvidence?: (evt: AnswerEvidenceEvent) => void;
      onToken?: (evt: AnswerTokenEvent) => void;
      onRevised?: (evt: AnswerRevisedEvent) => void;
      onAbstained?: (evt: AnswerAbstainedEvent) => void;
    },
  ): Promise<ApiResult<AnswerResponse>> {
    const scope = opts?.scope ?? body.caller_scope_filter ?? getStoredScope();
    const reqAuthGen = authGeneration;
    const headers: Record<string, string> = {
      Accept: "text/event-stream",
      "Content-Type": "application/json",
    };
    applyAuthHeader(headers);

    const startedAt = performance.now();
    let res: Response;
    try {
      res = await fetch("/api/v1/answer/stream", {
        method: "POST",
        headers,
        body: JSON.stringify(body),
        signal: opts?.signal,
      });
    } catch (err) {
      if (
        (err instanceof DOMException && err.name === "AbortError") ||
        (err instanceof Error && err.name === "AbortError")
      ) {
        throw new ApiClientError(makeCancelledWaitError());
      }
      throw new ApiClientError({
        kind: "network",
        step: "查询结果未知",
        reason: "与知识库网关的连接中断或超时，无法确认服务端是否已完成处理",
        impact: "你的页面输入已保留，知识库只读查询不会修改库内数据",
        nextStep: "请先点击顶部就绪状态检查服务连通性，确认正常后重新提交。",
        retryable: true,
        rawDetail: err instanceof Error ? err.message : undefined,
      });
    }

    if (res.status === 404 || res.status === 405 || res.status === 501) {
      void res.body?.cancel().catch(() => {});
      return apiClient.postAnswer(body, { signal: opts?.signal, scope });
    }

    const requestId = res.headers.get("X-Request-ID");
    const contentType = res.headers.get("Content-Type") ?? "";

    if (!res.ok) {
      let payload: unknown = null;
      if (contentType.includes("application/json")) {
        try {
          payload = await res.json();
        } catch {
          payload = null;
        }
      } else {
        const text = await res.text().catch(() => "");
        try {
          payload = text ? JSON.parse(text) : null;
        } catch {
          payload = text ? { detail: text.slice(0, 300) } : null;
        }
      }
      throw new ApiClientError(
        emitIfUnauthorized(
          buildHttpStructuredError({
            status: res.status,
            payload,
            scope,
            requestId,
            retryAfter: res.headers.get("Retry-After"),
            path: "/api/v1/answer/stream",
          }),
          reqAuthGen,
        ),
      );
    }

    if (contentType.includes("application/json")) {
      let jsonPayload: unknown = null;
      try {
        jsonPayload = await res.json();
      } catch {
        jsonPayload = null;
      }
      if (
        jsonPayload &&
        typeof jsonPayload === "object" &&
        !Array.isArray(jsonPayload) &&
        "route" in jsonPayload
      ) {
        return {
          data: jsonPayload as AnswerResponse,
          requestId,
          status: res.status,
          elapsedMs: Math.round(performance.now() - startedAt),
        };
      }
      throw new ApiClientError({
        kind: "server",
        status: res.status,
        requestId,
        step: "查询执行失败",
        reason: `服务端返回了结构不完整的回答载荷（请求编号 ${requestId ?? "未知"}）`,
        impact: "你的页面输入已保留，本次未生成新结果，对后端只读知识库数据无写入影响",
        nextStep: "请稍后重试，或凭请求编号联系管理员排查日志。",
        retryable: true,
      });
    }

    if (!contentType.includes("text/event-stream") || !res.body) {
      void res.body?.cancel().catch(() => {});
      return apiClient.postAnswer(body, { signal: opts?.signal, scope });
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let doneResult: AnswerResponse | null = null;
    const onAbort = () => {
      void reader.cancel().catch(() => {});
    };
    if (opts?.signal) {
      if (opts.signal.aborted) {
        onAbort();
      } else {
        opts.signal.addEventListener("abort", onAbort, { once: true });
      }
    }

    const processFrame = (rawFrame: string): void => {
      const lines = rawFrame.split("\n");
      let eventName = "message";
      const dataLines: string[] = [];

      for (const line of lines) {
        if (!line || line.startsWith(":")) continue;
        if (line.startsWith("event:")) {
          eventName = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          dataLines.push(line.slice(5).trimStart());
        }
      }

      if (dataLines.length === 0) return;
      const rawData = dataLines.join("\n");

      let parsed: unknown;
      try {
        parsed = JSON.parse(rawData);
      } catch (err) {
        if (eventName === "done") {
          throw new ApiClientError({
            kind: "server",
            status: res.status,
            requestId,
            step: "流式问答执行失败",
            reason: `服务端返回的完成事件 JSON 解析失败（请求编号 ${requestId ?? "未知"}）`,
            impact: "你的页面输入已保留，本次未生成完整结果，对后端只读知识库数据无写入影响",
            nextStep: "请稍后重试，或凭请求编号联系管理员排查日志。",
            retryable: true,
            rawDetail: err instanceof Error ? err.message : undefined,
          });
        }
        return;
      }

      if (eventName === "stage") {
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          try {
            opts?.onStage?.(parsed as AnswerStageEvent);
          } catch {
            // Keep SSE parser resilient to callback failures
          }
        }
      } else if (eventName === "structured") {
        if (
          parsed &&
          typeof parsed === "object" &&
          !Array.isArray(parsed) &&
          "gated_structured_facts" in parsed
        ) {
          try {
            opts?.onStructured?.(parsed as AnswerStructuredEvent);
          } catch {
            // Keep SSE parser resilient to callback failures
          }
        }
      } else if (eventName === "evidence") {
        if (
          parsed &&
          typeof parsed === "object" &&
          !Array.isArray(parsed) &&
          "highlights" in parsed &&
          Array.isArray((parsed as { highlights?: unknown }).highlights)
        ) {
          try {
            opts?.onEvidence?.(parsed as AnswerEvidenceEvent);
          } catch {
            // Keep SSE parser resilient to callback failures
          }
        }
      } else if (eventName === "token") {
        if (
          parsed &&
          typeof parsed === "object" &&
          !Array.isArray(parsed) &&
          typeof (parsed as { delta?: unknown }).delta === "string"
        ) {
          try {
            opts?.onToken?.(parsed as AnswerTokenEvent);
          } catch {
            // Keep SSE parser resilient to callback failures
          }
        }
      } else if (eventName === "answer_revised") {
        if (
          parsed &&
          typeof parsed === "object" &&
          !Array.isArray(parsed) &&
          typeof (parsed as { answer_text?: unknown }).answer_text === "string"
        ) {
          try {
            opts?.onRevised?.(parsed as AnswerRevisedEvent);
          } catch {
            // Keep SSE parser resilient to callback failures
          }
        }
      } else if (eventName === "answer_abstained") {
        if (
          parsed &&
          typeof parsed === "object" &&
          !Array.isArray(parsed) &&
          typeof (parsed as { answer_text?: unknown }).answer_text === "string"
        ) {
          try {
            opts?.onAbstained?.(parsed as AnswerAbstainedEvent);
          } catch {
            // Keep SSE parser resilient to callback failures
          }
        }
      } else if (eventName === "done") {
        if (
          parsed &&
          typeof parsed === "object" &&
          !Array.isArray(parsed) &&
          "route" in parsed
        ) {
          doneResult = parsed as AnswerResponse;
        } else {
          throw new ApiClientError({
            kind: "server",
            status: res.status,
            requestId,
            step: "流式问答执行失败",
            reason: `服务端返回的完成载荷结构异常（请求编号 ${requestId ?? "未知"}）`,
            impact: "你的页面输入已保留，本次未生成完整结果，对后端只读知识库数据无写入影响",
            nextStep: "请稍后重试，或凭请求编号联系管理员排查日志。",
            retryable: true,
          });
        }
      } else if (eventName === "error") {
        const env = extractErrorEnvelope(parsed);
        const rec = parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : null;
        const msg =
          (typeof rec?.message === "string" && rec.message) ||
          env.message ||
          env.detailText ||
          "流式问答执行中断";
        const errReqId =
          (typeof rec?.request_id === "string" && rec.request_id) ||
          env.requestId ||
          requestId ||
          null;
        throw new ApiClientError({
          kind: "server",
          status: res.status,
          code: (typeof rec?.code === "string" && rec.code) || env.code,
          requestId: errReqId,
          step: "流式问答执行失败",
          reason: `${msg}（请求编号 ${errReqId ?? "未知"}）`,
          impact: "你的页面输入已保留，本次未生成完整结果，对后端只读知识库数据无写入影响",
          nextStep: "请稍后重试，或凭请求编号联系管理员排查日志。",
          retryable: true,
          rawDetail: msg,
        });
      }
    };

    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) {
          buffer += decoder.decode();
          break;
        }
        buffer += decoder.decode(value, { stream: true });
        buffer = buffer.replace(/\r\n/g, "\n");

        let boundaryIdx = buffer.indexOf("\n\n");
        while (boundaryIdx !== -1) {
          const frame = buffer.slice(0, boundaryIdx);
          buffer = buffer.slice(boundaryIdx + 2);
          processFrame(frame);
          if (doneResult !== null) {
            // Drain the server's immediate EOF cleanly instead of prematurely cancelling
            // (premature reader.cancel() triggers Chromium net::ERR_ABORTED on a healthy 200 stream).
            let timerId: number | undefined;
            try {
              await Promise.race([
                reader.read(),
                new Promise<void>((resolve) => {
                  timerId = window.setTimeout(() => {
                    void reader.cancel().catch(() => {});
                    resolve();
                  }, 150);
                }),
              ]);
            } catch {
              // Ignore trailing drain errors; final AnswerResponse is already validated
            } finally {
              if (timerId !== undefined) window.clearTimeout(timerId);
            }
            return {
              data: doneResult,
              requestId,
              status: res.status,
              elapsedMs: Math.round(performance.now() - startedAt),
            };
          }
          boundaryIdx = buffer.indexOf("\n\n");
        }
      }

      if (buffer.trim()) {
        processFrame(buffer.replace(/\r\n/g, "\n"));
      }
    } catch (err) {
      if (err instanceof ApiClientError) {
        throw err;
      }
      if (
        (err instanceof DOMException && err.name === "AbortError") ||
        (err instanceof Error && err.name === "AbortError")
      ) {
        throw new ApiClientError(makeCancelledWaitError());
      }
      throw new ApiClientError({
        kind: "network",
        step: "查询结果未知",
        reason: "流式事件连接意外中断，无法确认服务端是否已完成回答合成",
        impact: "你的页面输入已保留，此前展示的结果未受影响",
        nextStep: "请检查网络连通性后重试。",
        retryable: true,
        rawDetail: err instanceof Error ? err.message : undefined,
      });
    } finally {
      opts?.signal?.removeEventListener("abort", onAbort);
      try {
        reader.releaseLock();
      } catch {
        // Ignore release errors
      }
    }

    if (doneResult !== null) {
      return {
        data: doneResult,
        requestId,
        status: res.status,
        elapsedMs: Math.round(performance.now() - startedAt),
      };
    }

    if (opts?.signal?.aborted) {
      throw new ApiClientError(makeCancelledWaitError());
    }

    throw new ApiClientError({
      kind: "network",
      step: "查询结果未知",
      reason: "流式连接在收到完成事件前已关闭，未获得完整问答结果",
      impact: "你的页面输入已保留，此前展示的结果未受影响",
      nextStep: "请重新提交本次查询，或检查网关服务状态。",
      retryable: true,
    });
  },

  resolveEntity(
    params: {
      query: string;
      polymer_family?: string | null;
      manufacturer?: string | null;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<ApiResult<ResolveEntityResponse>> {
    const qs = buildQueryString({
      query: params.query,
      polymer_family: params.polymer_family,
      manufacturer: params.manufacturer,
      limit: params.limit ?? 10,
    });
    return apiRequest<ResolveEntityResponse>(`/api/v1/entities/resolve${qs}`, { signal });
  },

  queryProperties(
    body: MultiPropertyFilterQuery,
    opts?: { signal?: AbortSignal; scope?: string },
  ): Promise<ApiResult<GatedQueryResult>> {
    return apiRequest<GatedQueryResult>("/api/v1/query/properties", {
      method: "POST",
      body,
      signal: opts?.signal,
      scope: opts?.scope ?? body.caller_scope_filter,
    });
  },

  getEvidenceSource(
    blockId: string,
    params: { prop_id?: string | null; caller_scope_filter: string },
    signal?: AbortSignal,
  ): Promise<ApiResult<EvidenceSourceResponse>> {
    const qs = buildQueryString({
      prop_id: params.prop_id,
      caller_scope_filter: params.caller_scope_filter,
    });
    return apiRequest<EvidenceSourceResponse>(
      `/api/v1/evidence/${encodeURIComponent(blockId)}${qs}`,
      {
        signal,
        scope: params.caller_scope_filter,
        context: "evidence",
        blockId,
      },
    );
  },

  getDocumentRevisions(
    docId: string,
    callerScopeFilter: string,
    signal?: AbortSignal,
  ): Promise<ApiResult<DocumentRevisionsResponse>> {
    const qs = buildQueryString({ caller_scope_filter: callerScopeFilter });
    return apiRequest<DocumentRevisionsResponse>(
      `/api/v1/documents/${encodeURIComponent(docId)}/revisions${qs}`,
      {
        signal,
        scope: callerScopeFilter,
      },
    );
  },

  getCatalogOverview(
    callerScopeFilter: string,
    signal?: AbortSignal,
  ): Promise<ApiResult<CatalogOverviewResponse>> {
    const qs = buildQueryString({ caller_scope_filter: callerScopeFilter });
    return apiRequest<CatalogOverviewResponse>(`/api/v1/catalog/overview${qs}`, {
      signal,
      scope: callerScopeFilter,
    });
  },

  getCatalogDocuments(
    params: {
      caller_scope_filter: string;
      polymer_family?: string | null;
      doc_type?: string | null;
      q?: string | null;
      latest_only?: boolean;
      limit?: number;
      offset?: number;
    },
    signal?: AbortSignal,
  ): Promise<ApiResult<CatalogDocumentsResponse>> {
    const qs = buildQueryString(params);
    return apiRequest<CatalogDocumentsResponse>(`/api/v1/catalog/documents${qs}`, {
      signal,
      scope: params.caller_scope_filter,
    });
  },

  getCatalogGrades(
    params: {
      caller_scope_filter: string;
      polymer_family?: string | null;
      manufacturer?: string | null;
      has_manufacturer?: boolean | null;
      q?: string | null;
      limit?: number;
      offset?: number;
    },
    signal?: AbortSignal,
  ): Promise<ApiResult<CatalogGradesResponse>> {
    const qs = buildQueryString(params);
    return apiRequest<CatalogGradesResponse>(`/api/v1/catalog/grades${qs}`, {
      signal,
      scope: params.caller_scope_filter,
    });
  },

  async getEvidencePageImageBlob(
    blockId: string,
    params?: {
      page_no?: number | null;
      caller_scope_filter?: string;
      scale?: number;
    },
    signal?: AbortSignal,
  ): Promise<PdfPageImageResult> {
    const scope = params?.caller_scope_filter ?? getStoredScope();
    const qs = buildQueryString({
      page_no: params?.page_no,
      caller_scope_filter: scope,
      scale: params?.scale,
    });
    const reqAuthGen = authGeneration;
    const headers: Record<string, string> = {
      Accept: "image/png",
    };
    applyAuthHeader(headers);

    let res: Response;
    try {
      res = await fetch(`/api/v1/evidence/${encodeURIComponent(blockId)}/page-image${qs}`, {
        method: "GET",
        headers,
        cache: "no-store",
        signal,
      });
    } catch (err) {
      if (
        (err instanceof DOMException && err.name === "AbortError") ||
        (err instanceof Error && err.name === "AbortError") ||
        signal?.aborted
      ) {
        throw new ApiClientError(makeCancelledWaitError());
      }
      throw new ApiClientError({
        kind: "network",
        step: "原 PDF 页面加载失败",
        reason: "与知识库网关连接中断或超时，未能获取 PDF 渲染图像",
        impact: "文本溯源与表格网格视图仍可正常使用",
        nextStep: "请检查网络状态后重试，或切回文本溯源视图。",
        retryable: true,
        rawDetail: err instanceof Error ? err.message : undefined,
      });
    }

    const requestId = res.headers.get("X-Request-ID");
    const contentType = res.headers.get("Content-Type") ?? "";
    if (!res.ok) {
      let payload: unknown = null;
      if (contentType.includes("application/json")) {
        try {
          payload = await res.json();
        } catch {
          payload = null;
        }
      } else {
        const text = await res.text().catch(() => "");
        try {
          payload = text ? JSON.parse(text) : null;
        } catch {
          payload = text ? { detail: text.slice(0, 300) } : null;
        }
      }
      throw new ApiClientError(
        emitIfUnauthorized(
          buildHttpStructuredError({
            status: res.status,
            payload,
            scope,
            requestId,
            context: "pdf",
            blockId,
            retryAfter: res.headers.get("Retry-After"),
            path: `/api/v1/evidence/${blockId}/page-image`,
          }),
          reqAuthGen,
        ),
      );
    }

    if (!contentType.trim().toLowerCase().startsWith("image/")) {
      void res.body?.cancel().catch(() => {});
      throw new ApiClientError({
        kind: "server",
        status: res.status,
        requestId,
        step: "原 PDF 页面加载失败",
        reason: `服务端返回了非图像内容类型（${contentType || "未知"}，请求编号 ${requestId ?? "未知"}）`,
        impact: "文本溯源与表格网格视图仍可正常使用",
        nextStep: "请切回「文本溯源」查看解析内容，或凭请求编号联系管理员排查日志。",
        retryable: false,
        rawDetail: contentType || "missing Content-Type",
      });
    }

    let blob: Blob;
    try {
      blob = await res.blob();
    } catch (err) {
      if (
        (err instanceof DOMException && err.name === "AbortError") ||
        (err instanceof Error && err.name === "AbortError") ||
        signal?.aborted
      ) {
        throw new ApiClientError(makeCancelledWaitError());
      }
      throw new ApiClientError({
        kind: "network",
        requestId,
        step: "原 PDF 页面加载失败",
        reason: "读取 PDF 页面图像数据流时连接中断，未能完成图像下载",
        impact: "文本溯源与表格网格视图仍可正常使用",
        nextStep: "请检查网络状态后重试，或切回文本溯源视图。",
        retryable: true,
        rawDetail: err instanceof Error ? err.message : undefined,
      });
    }
    const blobUrl = URL.createObjectURL(blob);
    const parsedPageNo = Number.parseInt(res.headers.get("X-PDF-Page-No") ?? "", 10);
    const pageNo = Number.isFinite(parsedPageNo) && parsedPageNo > 0
      ? parsedPageNo
      : (params?.page_no ?? 1);
    const parsedPageCount = Number.parseInt(res.headers.get("X-PDF-Page-Count") ?? "", 10);
    const pageCount = Number.isFinite(parsedPageCount) && parsedPageCount > 0
      ? parsedPageCount
      : pageNo;
    const parsedWidth = Number.parseFloat(res.headers.get("X-PDF-Page-Width") ?? "");
    const width = Number.isFinite(parsedWidth) && parsedWidth > 0 ? parsedWidth : 0;
    const parsedHeight = Number.parseFloat(res.headers.get("X-PDF-Page-Height") ?? "");
    const height = Number.isFinite(parsedHeight) && parsedHeight > 0 ? parsedHeight : 0;
    const bboxSpace = res.headers.get("X-PDF-BBox-Space") ?? "normalized_1000";

    return { blobUrl, pageNo, pageCount, width, height, bboxSpace };
  },

  postFeedback(
    body: AnswerFeedbackRequest,
    signal?: AbortSignal,
  ): Promise<ApiResult<AnswerFeedbackCreateResponse>> {
    return apiRequest<AnswerFeedbackCreateResponse>("/api/v1/feedback", {
      method: "POST",
      body,
      signal,
      scope: body.caller_scope_filter ?? getStoredScope(),
    });
  },

  getFeedbackList(
    params?: {
      caller_scope_filter?: string;
      rating?: FeedbackRating;
      limit?: number;
      offset?: number;
    },
    signal?: AbortSignal,
  ): Promise<ApiResult<AnswerFeedbackListResponse>> {
    const scope = params?.caller_scope_filter ?? getStoredScope();
    const qs = buildQueryString({
      caller_scope_filter: scope,
      rating: params?.rating,
      limit: params?.limit,
      offset: params?.offset,
    });
    return apiRequest<AnswerFeedbackListResponse>(`/api/v1/feedback${qs}`, {
      signal,
      scope,
    });
  },

  /* ------------------------------------------------------------------------
   * Workbench Endpoints (Mode D, DoE, Clone Run, Import, Report Drafts, Review)
   * ------------------------------------------------------------------------ */

  listProjects(
    params?: {
      caller_scope_filter?: string;
      discover?: boolean;
    },
    signal?: AbortSignal,
  ): Promise<ApiResult<ProjectListResponse>> {
    const qs = buildQueryString({
      caller_scope_filter: params?.caller_scope_filter,
      discover: params?.discover,
    });
    return apiRequest<ProjectListResponse>(`/api/v1/projects${qs}`, {
      signal,
      scope: params?.caller_scope_filter ?? getStoredScope(),
    });
  },

  getProjectSnapshot(
    projectCode: string,
    callerScopeFilter?: string,
    signal?: AbortSignal,
  ): Promise<ApiResult<ProjectAnalysisSnapshot>> {
    const scope = callerScopeFilter ?? getStoredScope();
    const qs = buildQueryString({ caller_scope_filter: scope });
    return apiRequest<ProjectAnalysisSnapshot>(
      `/api/v1/projects/${encodeURIComponent(projectCode)}/snapshot${qs}`,
      {
        signal,
        scope,
      },
    );
  },

  getProjectDoe(
    projectCode: string,
    params?: {
      caller_scope_filter?: string;
      method?: string;
      max_candidates?: number;
    },
    signal?: AbortSignal,
  ): Promise<ApiResult<DoeRecommendation>> {
    const scope = params?.caller_scope_filter ?? getStoredScope();
    const qs = buildQueryString({
      caller_scope_filter: scope,
      method: params?.method,
      max_candidates: params?.max_candidates,
    });
    return apiRequest<DoeRecommendation>(
      `/api/v1/projects/${encodeURIComponent(projectCode)}/doe${qs}`,
      {
        signal,
        scope,
      },
    );
  },

  postProjectAdvise(
    projectCode: string,
    body: ExperimentAdviseRequest,
    signal?: AbortSignal,
  ): Promise<ApiResult<ExperimentAdviseResult>> {
    const scope = body.caller_scope_filter ?? getStoredScope();
    return apiRequest<ExperimentAdviseResult>(
      `/api/v1/projects/${encodeURIComponent(projectCode)}/advise`,
      {
        method: "POST",
        body,
        signal,
        scope,
      },
    );
  },

  async postProjectAdviseStream(
    projectCode: string,
    body: ExperimentAdviseRequest,
    opts?: {
      signal?: AbortSignal;
      onStage?: (evt: AdviseStageEvent) => void;
      onSnapshot?: (evt: AdviseSnapshotEvent) => void;
      onLiterature?: (evt: AdviseLiteratureEvent) => void;
      onToken?: (evt: AdviseTokenEvent) => void;
      onProposalRevised?: (evt: ProposalRevisedEvent) => void;
    },
  ): Promise<ApiResult<ExperimentAdviseResult>> {
    const scope = body.caller_scope_filter ?? getStoredScope();
    const reqAuthGen = authGeneration;
    const headers: Record<string, string> = {
      Accept: "text/event-stream",
      "Content-Type": "application/json",
    };
    applyAuthHeader(headers);

    const url = `/api/v1/projects/${encodeURIComponent(projectCode)}/advise/stream`;
    const startedAt = performance.now();
    let res: Response;
    try {
      res = await fetch(url, {
        method: "POST",
        headers,
        body: JSON.stringify(body),
        signal: opts?.signal,
      });
    } catch (err) {
      if (
        (err instanceof DOMException && err.name === "AbortError") ||
        (err instanceof Error && err.name === "AbortError") ||
        opts?.signal?.aborted
      ) {
        throw new ApiClientError(makeCancelledWaitError());
      }
      throw new ApiClientError({
        kind: "network",
        step: "实验建议生成结果未知",
        reason: "与知识库网关的连接中断或超时，无法确认服务端是否已完成建议合成",
        impact: "你的课题上下文与输入已保留，未修改课题实验数据",
        nextStep: "请检查服务连通性后重试。",
        retryable: true,
        rawDetail: err instanceof Error ? err.message : undefined,
      });
    }

    if (res.status === 405 || res.status === 501) {
      void res.body?.cancel().catch(() => {});
      return apiClient.postProjectAdvise(projectCode, body, opts?.signal);
    }

    const requestId = res.headers.get("X-Request-ID");
    const contentType = res.headers.get("Content-Type") ?? "";

    if (!res.ok) {
      let payload: unknown = null;
      if (contentType.includes("application/json")) {
        try {
          payload = await res.json();
        } catch {
          payload = null;
        }
      } else {
        const text = await res.text().catch(() => "");
        try {
          payload = text ? JSON.parse(text) : null;
        } catch {
          payload = text ? { detail: text.slice(0, 300) } : null;
        }
      }
      throw new ApiClientError(
        emitIfUnauthorized(
          buildHttpStructuredError({
            status: res.status,
            payload,
            scope,
            requestId,
            retryAfter: res.headers.get("Retry-After"),
            path: url,
          }),
          reqAuthGen,
        ),
      );
    }

    if (contentType.includes("application/json")) {
      let jsonPayload: unknown = null;
      try {
        jsonPayload = await res.json();
      } catch {
        jsonPayload = null;
      }
      if (
        jsonPayload &&
        typeof jsonPayload === "object" &&
        !Array.isArray(jsonPayload) &&
        "proposal_text" in jsonPayload
      ) {
        return {
          data: jsonPayload as ExperimentAdviseResult,
          requestId,
          status: res.status,
          elapsedMs: Math.round(performance.now() - startedAt),
        };
      }
      throw new ApiClientError({
        kind: "server",
        status: res.status,
        requestId,
        step: "实验建议执行失败",
        reason: `服务端返回了结构不完整的建议载荷（请求编号 ${requestId ?? "未知"}）`,
        impact: "课题实验数据未受影响",
        nextStep: "请稍后重试，或凭请求编号排查服务端日志。",
        retryable: true,
      });
    }

    if (!contentType.includes("text/event-stream") || !res.body) {
      void res.body?.cancel().catch(() => {});
      return apiClient.postProjectAdvise(projectCode, body, opts?.signal);
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let doneResult: ExperimentAdviseResult | null = null;
    const onAbort = () => {
      void reader.cancel().catch(() => {});
    };
    if (opts?.signal) {
      if (opts.signal.aborted) {
        onAbort();
      } else {
        opts.signal.addEventListener("abort", onAbort, { once: true });
      }
    }

    const processFrame = (rawFrame: string): void => {
      const lines = rawFrame.split("\n");
      let eventName = "message";
      const dataLines: string[] = [];

      for (const line of lines) {
        if (!line || line.startsWith(":")) continue;
        if (line.startsWith("event:")) {
          eventName = line.slice(6).trim();
        } else if (line.startsWith("data:")) {
          dataLines.push(line.slice(5).trimStart());
        }
      }

      if (dataLines.length === 0) return;
      const rawData = dataLines.join("\n");

      let parsed: unknown;
      try {
        parsed = JSON.parse(rawData);
      } catch (err) {
        if (eventName === "done") {
          throw new ApiClientError({
            kind: "server",
            status: res.status,
            requestId,
            step: "实验建议流式解析失败",
            reason: `服务端返回的完成事件 JSON 解析失败（请求编号 ${requestId ?? "未知"}）`,
            impact: "课题实验数据未受影响",
            nextStep: "请稍后重试。",
            retryable: true,
            rawDetail: err instanceof Error ? err.message : undefined,
          });
        }
        return;
      }

      if (eventName === "stage") {
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
          try {
            opts?.onStage?.(parsed as AdviseStageEvent);
          } catch {
            // Keep SSE parser resilient
          }
        }
      } else if (eventName === "snapshot") {
        if (
          parsed &&
          typeof parsed === "object" &&
          !Array.isArray(parsed) &&
          "snapshot" in parsed
        ) {
          try {
            opts?.onSnapshot?.(parsed as AdviseSnapshotEvent);
          } catch {
            // Keep SSE parser resilient
          }
        }
      } else if (eventName === "literature") {
        if (
          parsed &&
          typeof parsed === "object" &&
          !Array.isArray(parsed) &&
          "literature_refs" in parsed
        ) {
          try {
            opts?.onLiterature?.(parsed as AdviseLiteratureEvent);
          } catch {
            // Keep SSE parser resilient
          }
        }
      } else if (eventName === "token") {
        if (
          parsed &&
          typeof parsed === "object" &&
          !Array.isArray(parsed) &&
          typeof (parsed as { delta?: unknown }).delta === "string"
        ) {
          try {
            opts?.onToken?.(parsed as AdviseTokenEvent);
          } catch {
            // Keep SSE parser resilient
          }
        }
      } else if (eventName === "proposal_revised") {
        if (
          parsed &&
          typeof parsed === "object" &&
          !Array.isArray(parsed) &&
          typeof (parsed as { proposal_text?: unknown }).proposal_text === "string"
        ) {
          try {
            opts?.onProposalRevised?.(parsed as ProposalRevisedEvent);
          } catch {
            // Keep SSE parser resilient
          }
        }
      } else if (eventName === "done") {
        if (
          parsed &&
          typeof parsed === "object" &&
          !Array.isArray(parsed) &&
          "proposal_text" in parsed
        ) {
          doneResult = parsed as ExperimentAdviseResult;
        } else {
          throw new ApiClientError({
            kind: "server",
            status: res.status,
            requestId,
            step: "实验建议执行失败",
            reason: `服务端返回的完成载荷结构异常（请求编号 ${requestId ?? "未知"}）`,
            impact: "课题实验数据未受影响",
            nextStep: "请稍后重试。",
            retryable: true,
          });
        }
      } else if (eventName === "error") {
        const env = extractErrorEnvelope(parsed);
        const rec = parsed && typeof parsed === "object" ? (parsed as Record<string, unknown>) : null;
        const msg =
          (typeof rec?.message === "string" && rec.message) ||
          env.message ||
          env.detailText ||
          "实验建议流式执行中断";
        const errReqId =
          (typeof rec?.request_id === "string" && rec.request_id) ||
          env.requestId ||
          requestId ||
          null;
        throw new ApiClientError({
          kind: "server",
          status: res.status,
          code: (typeof rec?.code === "string" && rec.code) || env.code,
          requestId: errReqId,
          step: "实验建议流式执行失败",
          reason: `${msg}（请求编号 ${errReqId ?? "未知"}）`,
          impact: "课题实验数据未受影响",
          nextStep: "请稍后重试。",
          retryable: true,
          rawDetail: msg,
        });
      }
    };

    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) {
          buffer += decoder.decode();
          break;
        }
        buffer += decoder.decode(value, { stream: true });
        buffer = buffer.replace(/\r\n/g, "\n");

        let boundaryIdx = buffer.indexOf("\n\n");
        while (boundaryIdx !== -1) {
          const frame = buffer.slice(0, boundaryIdx);
          buffer = buffer.slice(boundaryIdx + 2);
          processFrame(frame);
          if (doneResult !== null) {
            let timerId: number | undefined;
            try {
              await Promise.race([
                reader.read(),
                new Promise<void>((resolve) => {
                  timerId = window.setTimeout(() => {
                    void reader.cancel().catch(() => {});
                    resolve();
                  }, 150);
                }),
              ]);
            } catch {
              // Ignore trailing drain errors
            } finally {
              if (timerId !== undefined) window.clearTimeout(timerId);
            }
            return {
              data: doneResult,
              requestId,
              status: res.status,
              elapsedMs: Math.round(performance.now() - startedAt),
            };
          }
          boundaryIdx = buffer.indexOf("\n\n");
        }
      }

      if (buffer.trim()) {
        processFrame(buffer.replace(/\r\n/g, "\n"));
      }
    } catch (err) {
      if (err instanceof ApiClientError) {
        throw err;
      }
      if (
        (err instanceof DOMException && err.name === "AbortError") ||
        (err instanceof Error && err.name === "AbortError") ||
        opts?.signal?.aborted
      ) {
        throw new ApiClientError(makeCancelledWaitError());
      }
      throw new ApiClientError({
        kind: "network",
        step: "实验建议结果未知",
        reason: "流式事件连接意外中断，未能获得完整实验建议",
        impact: "课题实验数据未受影响",
        nextStep: "请检查网络连通性后重试。",
        retryable: true,
        rawDetail: err instanceof Error ? err.message : undefined,
      });
    } finally {
      opts?.signal?.removeEventListener("abort", onAbort);
      try {
        reader.releaseLock();
      } catch {
        // Ignore release errors
      }
    }

    if (doneResult !== null) {
      return {
        data: doneResult,
        requestId,
        status: res.status,
        elapsedMs: Math.round(performance.now() - startedAt),
      };
    }

    if (opts?.signal?.aborted) {
      throw new ApiClientError(makeCancelledWaitError());
    }

    throw new ApiClientError({
      kind: "network",
      step: "实验建议结果未知",
      reason: "流式连接在收到完成事件前已关闭，未获得完整实验建议",
      impact: "课题实验数据未受影响",
      nextStep: "请重新发起实验建议。",
      retryable: true,
    });
  },

  postCloneRun(
    projectCode: string,
    body: CloneRunRequest,
    signal?: AbortSignal,
  ): Promise<ApiResult<CloneRunResponse>> {
    return apiRequest<CloneRunResponse>(
      `/api/v1/projects/${encodeURIComponent(projectCode)}/runs/clone`,
      {
        method: "POST",
        body,
        signal,
        scope: `project:${projectCode}`,
      },
    );
  },

  async downloadTemplateXlsx(signal?: AbortSignal, sample = true): Promise<Blob> {
    const reqAuthGen = authGeneration;
    const headers: Record<string, string> = {};
    applyAuthHeader(headers);
    const qs = sample ? "" : "?sample=false";
    let res: Response;
    try {
      res = await fetch(`/api/v1/projects/template.xlsx${qs}`, {
        method: "GET",
        headers,
        signal,
      });
    } catch (err) {
      if (
        (err instanceof DOMException && err.name === "AbortError") ||
        (err instanceof Error && err.name === "AbortError") ||
        signal?.aborted
      ) {
        throw new ApiClientError(makeCancelledWaitError());
      }
      throw new ApiClientError({
        kind: "network",
        step: "模板下载失败",
        reason: "与知识库网关连接中断，未能下载实验录入模板",
        impact: "本地数据未受影响",
        nextStep: "请检查服务状态后重试下载。",
        retryable: true,
        rawDetail: err instanceof Error ? err.message : undefined,
      });
    }

    const requestId = res.headers.get("X-Request-ID");
    if (!res.ok) {
      let payload: unknown = null;
      const text = await res.text().catch(() => "");
      try {
        payload = text ? JSON.parse(text) : null;
      } catch {
        payload = text ? { detail: text.slice(0, 300) } : null;
      }
      throw new ApiClientError(
        emitIfUnauthorized(
          buildHttpStructuredError({
            status: res.status,
            payload,
            scope: getStoredScope(),
            requestId,
            retryAfter: res.headers.get("Retry-After"),
            path: "/api/v1/projects/template.xlsx",
          }),
          reqAuthGen,
        ),
      );
    }

    return res.blob();
  },

  postImportProject(
    file: File,
    opts?: {
      dry_run?: boolean;
      enqueue_outbox?: boolean;
      sync?: boolean;
      allow_v1_write?: boolean;
    },
    signal?: AbortSignal,
  ): Promise<ApiResult<ProjectImportResponse>> {
    const formData = new FormData();
    formData.append("file", file);
    formData.append("dry_run", String(opts?.dry_run ?? true));
    if (opts?.enqueue_outbox !== undefined) {
      formData.append("enqueue_outbox", String(opts.enqueue_outbox));
    }
    formData.append("sync", String(opts?.sync ?? false));
    formData.append("allow_v1_write", String(opts?.allow_v1_write ?? false));
    return apiRequest<ProjectImportResponse>("/api/v1/projects/import", {
      method: "POST",
      formData,
      signal,
      scope: getStoredScope(),
    });
  },

  postExtractReportDraft(
    projectCode: string,
    file: File,
    opts?: {
      use_llm?: boolean;
      allow_v1_write?: boolean;
    },
    signal?: AbortSignal,
  ): Promise<ApiResult<ReportDraftExtractResponse>> {
    const formData = new FormData();
    formData.append("file", file);
    formData.append("use_llm", String(opts?.use_llm ?? true));
    formData.append("allow_v1_write", String(opts?.allow_v1_write ?? false));
    return apiRequest<ReportDraftExtractResponse>(
      `/api/v1/projects/${encodeURIComponent(projectCode)}/report-drafts/extract`,
      {
        method: "POST",
        formData,
        signal,
        scope: `project:${projectCode}`,
      },
    );
  },

  postConfirmReportDraft(
    projectCode: string,
    reviewId: number,
    body: ConfirmDraftRequest,
    signal?: AbortSignal,
  ): Promise<ApiResult<CloneRunResponse>> {
    return apiRequest<CloneRunResponse>(
      `/api/v1/projects/${encodeURIComponent(projectCode)}/report-drafts/${encodeURIComponent(String(reviewId))}/confirm`,
      {
        method: "POST",
        body,
        signal,
        scope: `project:${projectCode}`,
      },
    );
  },

  getReviewQueue(
    params?: {
      caller_scope_filter?: string;
      status?: "open" | "resolved" | "dismissed";
      doc_id?: string;
      reason_code?: string;
      safe_deferral_only?: boolean;
      limit?: number;
      offset?: number;
    },
    signal?: AbortSignal,
  ): Promise<ApiResult<ReviewQueueResponse>> {
    const scope = params?.caller_scope_filter ?? getStoredScope();
    const qs = buildQueryString({
      caller_scope_filter: scope,
      status: params?.status,
      doc_id: params?.doc_id,
      reason_code: params?.reason_code,
      safe_deferral_only: params?.safe_deferral_only,
      limit: params?.limit,
      offset: params?.offset,
    });
    return apiRequest<ReviewQueueResponse>(`/api/v1/review/queue${qs}`, {
      signal,
      scope,
    });
  },

  postReviewDecision(
    reviewId: number,
    body: ReviewDecisionRequest,
    signalOrOpts?: AbortSignal | { signal?: AbortSignal; allow_v1_write?: boolean },
  ): Promise<ApiResult<ReviewDecisionResponse>> {
    let signal: AbortSignal | undefined;
    let allowV1Write: boolean | undefined;
    if (signalOrOpts && "aborted" in signalOrOpts) {
      signal = signalOrOpts;
    } else if (signalOrOpts) {
      signal = signalOrOpts.signal;
      allowV1Write = signalOrOpts.allow_v1_write;
    }
    const qs = allowV1Write ? buildQueryString({ allow_v1_write: true }) : "";
    return apiRequest<ReviewDecisionResponse>(
      `/api/v1/review/${encodeURIComponent(String(reviewId))}/decision${qs}`,
      {
        method: "POST",
        body,
        signal,
        scope: body.caller_scope_filter ?? getStoredScope(),
      },
    );
  },

  batchDecideReviews(
    body: ReviewBatchDecideRequest,
    signal?: AbortSignal,
  ): Promise<ApiResult<ReviewBatchDecideResponse>> {
    return apiRequest<ReviewBatchDecideResponse>("/api/v1/review-queue/batch-decide", {
      method: "POST",
      body,
      signal,
      scope: getStoredScope(),
    });
  },

  /* ------------------------------------------------------------------------
   * Wave 12.2 Endpoints: Online PDF Upload & Wet-Lab Run PATCH
   * ------------------------------------------------------------------------ */

  uploadDocumentPdf(
    file: File,
    opts: {
      doc_type: DocumentUploadDocType | string;
      polymer_family: string;
      caller_scope_filter?: string;
      title?: string | null;
      manufacturer?: string | null;
      sync?: boolean;
      allow_v1_write?: boolean;
    },
    signal?: AbortSignal,
  ): Promise<ApiResult<DocumentUploadJobStatus>> {
    const scope = opts.caller_scope_filter ?? getStoredScope();
    const formData = new FormData();
    formData.append("file", file);
    formData.append("doc_type", opts.doc_type);
    formData.append("polymer_family", opts.polymer_family);
    formData.append("caller_scope_filter", scope);
    if (opts.title?.trim()) {
      formData.append("title", opts.title.trim());
    }
    if (opts.manufacturer?.trim()) {
      formData.append("manufacturer", opts.manufacturer.trim());
    }
    formData.append("sync", String(opts.sync ?? false));
    formData.append("allow_v1_write", String(opts.allow_v1_write ?? false));
    return apiRequest<DocumentUploadJobStatus>("/api/v1/documents/upload", {
      method: "POST",
      formData,
      signal,
      scope,
    });
  },

  getDocumentUploadJob(
    jobId: string,
    callerScopeFilter?: string,
    signal?: AbortSignal,
  ): Promise<ApiResult<DocumentUploadJobStatus>> {
    const scope = callerScopeFilter ?? getStoredScope();
    const qs = buildQueryString({ caller_scope_filter: scope });
    return apiRequest<DocumentUploadJobStatus>(
      `/api/v1/documents/jobs/${encodeURIComponent(jobId)}${qs}`,
      {
        signal,
        scope,
      },
    );
  },

  listDocumentUploadJobs(
    params?: {
      caller_scope_filter?: string;
      limit?: number;
    },
    signal?: AbortSignal,
  ): Promise<ApiResult<DocumentUploadJobListResponse>> {
    const scope = params?.caller_scope_filter ?? getStoredScope();
    const qs = buildQueryString({
      caller_scope_filter: scope,
      limit: params?.limit ?? 20,
    });
    return apiRequest<DocumentUploadJobListResponse>(`/api/v1/documents/jobs${qs}`, {
      signal,
      scope,
    });
  },

  patchRunResults(
    projectCode: string,
    runCode: string,
    body: PatchRunResultsRequest,
    signal?: AbortSignal,
  ): Promise<ApiResult<PatchRunResultsResponse>> {
    return apiRequest<PatchRunResultsResponse>(
      `/api/v1/projects/${encodeURIComponent(projectCode)}/runs/${encodeURIComponent(runCode)}`,
      {
        method: "PATCH",
        body,
        signal,
        scope: `project:${projectCode}`,
      },
    );
  },

  /* ------------------------------------------------------------------------
   * Wave 15-B Endpoints: Auth Introspection, Project Lifecycle, Doc Retire
   * ------------------------------------------------------------------------ */

  getAuthMe(signal?: AbortSignal): Promise<ApiResult<AuthMeResponse>> {
    return apiRequest<AuthMeResponse>("/api/v1/auth/me", {
      signal,
      scope: getStoredScope(),
    });
  },

  async getOidcBrowserConfig(signal?: AbortSignal): Promise<OidcBrowserConfigResponse> {
    const disabled: OidcBrowserConfigResponse = {
      enabled: false,
      authorization_endpoint: null,
      token_endpoint: null,
      client_id: null,
      scopes: [],
      redirect_path: "/",
      pkce_method: "S256",
    };
    try {
      const res = await fetch("/api/v1/auth/oidc-config", {
        method: "GET",
        headers: { Accept: "application/json" },
        signal,
      });
      if (!res.ok) return disabled;
      const payload = (await res.json()) as Partial<OidcBrowserConfigResponse> | null;
      if (
        !payload ||
        payload.enabled !== true ||
        typeof payload.authorization_endpoint !== "string" ||
        typeof payload.token_endpoint !== "string" ||
        typeof payload.client_id !== "string"
      ) {
        return disabled;
      }
      return {
        enabled: true,
        authorization_endpoint: payload.authorization_endpoint,
        token_endpoint: payload.token_endpoint,
        client_id: payload.client_id,
        scopes: Array.isArray(payload.scopes)
          ? payload.scopes.filter((s): s is string => typeof s === "string" && s.trim().length > 0)
          : ["openid", "profile", "email"],
        redirect_path: isSafeRedirectPath(payload.redirect_path)
          ? payload.redirect_path!.trim()
          : "/",
        pkce_method: "S256",
      };
    } catch {
      return disabled;
    }
  },

  createProject(
    body: ProjectCreateRequest,
    signal?: AbortSignal,
  ): Promise<ApiResult<ProjectLifecycleResponse>> {
    return apiRequest<ProjectLifecycleResponse>("/api/v1/projects", {
      method: "POST",
      body,
      signal,
      scope: `project:${body.project_code}`,
    });
  },

  updateProject(
    projectCode: string,
    body: ProjectUpdateRequest,
    signal?: AbortSignal,
  ): Promise<ApiResult<ProjectLifecycleResponse>> {
    return apiRequest<ProjectLifecycleResponse>(
      `/api/v1/projects/${encodeURIComponent(projectCode)}`,
      {
        method: "PATCH",
        body,
        signal,
        scope: `project:${projectCode}`,
      },
    );
  },

  retireDocument(
    docId: string,
    callerScopeFilter: string,
    sync = false,
    opts?: { allowV1Write?: boolean; signal?: AbortSignal },
  ): Promise<ApiResult<DocumentRetireResponse>> {
    const qs = buildQueryString({
      caller_scope_filter: callerScopeFilter,
      sync,
      allow_v1_write: opts?.allowV1Write ? true : undefined,
    });
    return apiRequest<DocumentRetireResponse>(
      `/api/v1/documents/${encodeURIComponent(docId)}${qs}`,
      {
        method: "DELETE",
        signal: opts?.signal,
        scope: callerScopeFilter,
      },
    );
  },
};
