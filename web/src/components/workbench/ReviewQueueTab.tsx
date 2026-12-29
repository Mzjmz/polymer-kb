import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiClientError, apiClient } from "../../api/client";
import type {
  ConditionState,
  ReviewDecisionRequest,
  ReviewDecisionResponse,
  ReviewQueueItemPayload,
  StructuredError,
} from "../../api/types";
import { usePortal } from "../../state/PortalContext";
import { ownLookup } from "../../utils/conditions";
import { CONDITION_STATES, VALUE_ROLE_LABELS } from "../../utils/constants";
import { formatConditionState, formatDateTime, formatPropertyLabel, formatReviewStatus } from "../../utils/format";
import { CONDITION_DIRECTION_LABELS } from "../../utils/ontology";
import { FourElementCallout } from "../FourElementCallout";
import { IconAlert, IconCheck, IconRefresh } from "../Icons";

const DEFAULT_PAGE_LIMIT = 20;
const PAGE_SIZE_OPTIONS = [20, 50, 100, 200] as const;
const BATCH_DECIDE_CHUNK_SIZE = 200;
const ABS_ZERO_C = -273.15;

export const COMMON_REASON_CODES = [
  "grade_header_mismatch",
  "grade_header_contradiction",
  "unresolved_grade",
  "unnotched_impact_mismatch",
  "notched_impact_mismatch",
  "reverse_notched_impact_mismatch",
  "no_break_qualitative",
  "loi_out_of_bounds",
  "processing_temp_as_melting_temp",
  "amorphous_polymer_melting_temp",
  "saturated_water_absorption_as_24h",
  "invalid_interval",
  "out_of_physical_bounds",
  "unsupported_unit",
  "unknown_property",
  "unit_mismatch_with_source",
  "cell_value_mismatch",
  "value_role_header_contradiction",
  "property_value_conflict",
  "condition_state_header_mismatch",
  "condition_direction_mismatch",
  "unrelated_footnote_leak",
  "cte_scale_missing",
  "missing_mandatory_condition",
  "unsupported_enum",
  "invalid_condition_state",
  "plus_minus_unsupported",
  "headerless_table_unmerged",
  "ungrounded_condition",
  "condition_direction_unverified",
  "conflict_detected",
  "report_draft_pending",
] as const;

export const HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS: ReadonlySet<string> = new Set([
  "grade_header_mismatch",
  "grade_header_contradiction",
  "unresolved_grade",
  "unnotched_impact_mismatch",
  "notched_impact_mismatch",
  "reverse_notched_impact_mismatch",
  "no_break_qualitative",
  "loi_out_of_bounds",
  "processing_temp_as_melting_temp",
  "amorphous_polymer_melting_temp",
  "saturated_water_absorption_as_24h",
  "invalid_interval",
  "out_of_physical_bounds",
  "unsupported_unit",
  "unknown_property",
  "unit_mismatch_with_source",
  "cell_value_mismatch",
  "value_role_header_contradiction",
  "property_value_conflict",
  "condition_state_header_mismatch",
  "condition_direction_mismatch",
  "unrelated_footnote_leak",
  "cte_scale_missing",
  "missing_mandatory_condition",
  "unsupported_enum",
  "invalid_condition_state",
  "plus_minus_unsupported",
]);

export const REASON_CODE_LABELS: Record<string, string> = {
  grade_header_mismatch: "牌号与表头不匹配",
  grade_header_contradiction: "牌号与表头矛盾",
  unresolved_grade: "牌号未消歧",
  unnotched_impact_mismatch: "无缺口冲击误映射为缺口冲击",
  notched_impact_mismatch: "缺口冲击不可混入无缺口冲击体系",
  reverse_notched_impact_mismatch: "反向缺口冲击不可混入缺口/无缺口体系",
  no_break_qualitative: "无断裂 (NB/No Break) 属定性结果，须人工确认或标定",
  loi_out_of_bounds: "极限氧指数 (LOI) 越界",
  processing_temp_as_melting_temp: "加工温度误标为熔点",
  amorphous_polymer_melting_temp: "非晶聚合物异常出现熔点",
  saturated_water_absorption_as_24h: "饱和吸水率误标为 24h 吸水率",
  invalid_interval: "数值区间上下限非法",
  out_of_physical_bounds: "超出物理合理边界",
  unsupported_unit: "不支持的单位",
  unknown_property: "未知物性字段",
  unit_mismatch_with_source: "提取单位与原文不一致",
  cell_value_mismatch: "提取数值与原表单元格不一致",
  value_role_header_contradiction: "数值角色与表头矛盾",
  property_value_conflict: "同条件物性数值冲突",
  condition_state_header_mismatch: "干湿态与表头不匹配",
  condition_direction_mismatch: "测试方向与表头不匹配",
  unrelated_footnote_leak: "无关脚注串入当前单元格",
  cte_scale_missing: "CTE 数量级/系数缺失",
  missing_mandatory_condition: "缺少必填测试条件",
  unsupported_enum: "不支持的枚举取值",
  invalid_condition_state: "非法干湿条件状态",
  plus_minus_unsupported: "暂不支持 ± 公差格式自动放行",
  headerless_table_unmerged: "无表头续表未合并，已安全暂缓",
  ungrounded_condition: "测试条件缺少原文依据",
  condition_direction_unverified: "测试方向未核验",
  conflict_detected: "检测到数据冲突",
  report_draft_pending: "周报草稿待确认",
};

const REASON_CODE_SPLIT_RE = /[,;|\s]+/;

function collectReasonTokens(raw: string | null | undefined, out: string[]): void {
  if (typeof raw !== "string") return;
  const trimmed = raw.trim();
  if (!trimmed) return;
  if (trimmed.startsWith("[")) {
    try {
      const parsed = JSON.parse(trimmed);
      if (Array.isArray(parsed)) {
        for (const item of parsed) {
          if (typeof item === "string") collectReasonTokens(item, out);
        }
        return;
      }
    } catch {
      // Fall through to plain token split
    }
  }
  for (const part of trimmed.split(REASON_CODE_SPLIT_RE)) {
    const token = part.trim().toLowerCase();
    if (token) out.push(token);
  }
}

export function getBlockedHighRiskReason(reasonCode: string | null | undefined): string | null {
  const tokens: string[] = [];
  collectReasonTokens(reasonCode, tokens);
  for (const token of tokens) {
    if (HIGH_RISK_BATCH_APPROVE_BLOCKED_REASONS.has(token)) {
      return token;
    }
  }
  return null;
}

export function getItemBlockedHighRiskReason(
  item: Pick<ReviewQueueItemPayload, "reason_code" | "blocked_high_risk_reason">,
): string | null {
  const fromServer =
    typeof item.blocked_high_risk_reason === "string"
      ? item.blocked_high_risk_reason.trim().toLowerCase()
      : "";
  if (fromServer) {
    return getBlockedHighRiskReason(fromServer) ?? fromServer;
  }
  return getBlockedHighRiskReason(item.reason_code);
}

export function formatBatchFailureMessage(code?: string, detail?: string): string {
  if (code === "high_risk_requires_manual_edit") {
    return "高风险数据禁止批量直批，请点开手工修订审批";
  }
  return detail || code || "请求失败";
}

type ReviewStatusFilter = "open" | "resolved" | "dismissed";
type DecisionAction = ReviewDecisionRequest["action"];
type DirectionOption = "" | "MD" | "TD" | "ISO" | "IN_PLANE" | "THROUGH_PLANE";

interface ItemDecisionDraft {
  action: DecisionAction;
  raw_value_str: string;
  raw_unit: string;
  value_role: "typical" | "nominal" | "min" | "max" | "unspecified";
  condition_state: ConditionState;
  test_standard_raw: string;
  condition_temp_c: string;
  condition_thickness_mm: string;
  condition_frequency_hz: string;
  condition_load_mpa: string;
  condition_load_kg: string;
  condition_direction: DirectionOption;
  reviewer_note: string;
  supersede_existing: string;
}

interface BatchSummary {
  action: "approve" | "reject" | "dismiss";
  total: number;
  done: number;
  succeeded: number;
  skipped: number;
  failed: Array<{ reviewId: number; code?: string; message: string }>;
  warnings?: string[];
}

function numToInput(value: number | null | undefined): string {
  return typeof value === "number" && Number.isFinite(value) ? String(value) : "";
}

function normalizeDirection(value: string | null | undefined): DirectionOption {
  if (
    value === "MD" ||
    value === "TD" ||
    value === "ISO" ||
    value === "IN_PLANE" ||
    value === "THROUGH_PLANE"
  ) {
    return value;
  }
  return "";
}

function makeDefaultDraft(item: ReviewQueueItemPayload): ItemDecisionDraft {
  const role = (item.value_role ?? "typical") as ItemDecisionDraft["value_role"];
  const validRoles: ItemDecisionDraft["value_role"][] = [
    "typical",
    "nominal",
    "min",
    "max",
    "unspecified",
  ];
  const cond = (item.condition_state ?? "dry") as ConditionState;
  const validConds: ConditionState[] = ["dry", "conditioned", "unspecified"];
  const blockedReason = getItemBlockedHighRiskReason(item);
  return {
    action: item.prop_id ? (blockedReason ? "edit_approve" : "approve") : "dismiss",
    raw_value_str: item.raw_value_str ?? "",
    raw_unit: item.raw_unit ?? "",
    value_role: validRoles.includes(role) ? role : "typical",
    condition_state: validConds.includes(cond) ? cond : "dry",
    test_standard_raw: item.test_standard_raw ?? "",
    condition_temp_c: numToInput(item.condition_temp_c),
    condition_thickness_mm: numToInput(item.condition_thickness_mm),
    condition_frequency_hz: numToInput(item.condition_frequency_hz),
    condition_load_mpa: numToInput(item.condition_load_mpa),
    condition_load_kg: numToInput(item.condition_load_kg),
    condition_direction: normalizeDirection(item.condition_direction),
    reviewer_note: "",
    supersede_existing: "",
  };
}

function parseOptionalConditionNumber(
  raw: string,
  label: string,
  opts: { positive?: boolean; minTemp?: number },
): { ok: true; value: number | undefined } | { ok: false; message: string } {
  const trimmed = raw.trim();
  if (!trimmed) return { ok: true, value: undefined };
  const parsed = Number(trimmed);
  if (!Number.isFinite(parsed)) {
    return { ok: false, message: `${label} 必须是有限数字（当前值：${trimmed}）` };
  }
  if (opts.positive && parsed <= 0) {
    return { ok: false, message: `${label} 必须为正数（当前值：${trimmed}）` };
  }
  if (opts.minTemp !== undefined && parsed < opts.minTemp) {
    return { ok: false, message: `${label} 不能低于 ${opts.minTemp} °C（当前值：${trimmed}）` };
  }
  return { ok: true, value: parsed };
}

function summarizePayload(payload: unknown): string {
  if (payload == null) return "";
  if (typeof payload === "string") return payload.slice(0, 120);
  if (typeof payload !== "object") return String(payload);
  if (Array.isArray(payload)) return `数组（${payload.length} 项）`;
  const rec = payload as Record<string, unknown>;
  const keys = Object.keys(rec);
  if (keys.length === 0) return "空对象 {}";
  const previewParts: string[] = [];
  for (const key of keys.slice(0, 3)) {
    const val = rec[key];
    if (val === null || val === undefined || val === "") continue;
    const text =
      typeof val === "object" ? "[对象]" : String(val).replace(/\s+/g, " ").slice(0, 36);
    previewParts.push(`${key}: ${text}`);
  }
  const base = previewParts.join(" · ");
  return keys.length > 3 ? `${base}${base ? " · " : ""}等 ${keys.length} 字段` : base || `${keys.length} 字段`;
}

function formatPayloadJson(payload: unknown): string {
  if (typeof payload === "string") return payload;
  try {
    return JSON.stringify(payload, null, 2);
  } catch {
    return String(payload);
  }
}

const NULLABLE_CLEARABLE_FIELDS = [
  "test_standard_raw",
  "condition_temp_c",
  "condition_thickness_mm",
  "condition_frequency_hz",
  "condition_load_mpa",
  "condition_load_kg",
  "condition_direction",
] as const;

type NullableClearableField = (typeof NULLABLE_CLEARABLE_FIELDS)[number];

export const ReviewQueueTab: React.FC<{ batchChunkSize?: number }> = ({
  batchChunkSize = BATCH_DECIDE_CHUNK_SIZE,
}) => {
  const {
    scope,
    credVersion,
    canWrite,
    authMeLoading,
    openEvidence,
    openCredentialModal,
    refreshCatalogOverview,
  } = usePortal();

  const [statusFilter, setStatusFilter] = useState<ReviewStatusFilter>("open");
  const [reasonCodeInput, setReasonCodeInput] = useState("");
  const [appliedReasonCode, setAppliedReasonCode] = useState("");
  const [docIdInput, setDocIdInput] = useState("");
  const [appliedDocId, setAppliedDocId] = useState("");
  const [safeDeferralOnly, setSafeDeferralOnly] = useState(false);

  const [pageSize, setPageSize] = useState<number>(DEFAULT_PAGE_LIMIT);
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<StructuredError | null>(null);
  const [items, setItems] = useState<ReviewQueueItemPayload[]>([]);
  const [total, setTotal] = useState(0);

  const [drafts, setDrafts] = useState<Record<number, ItemDecisionDraft>>({});
  const [submittingId, setSubmittingId] = useState<number | null>(null);
  const [itemErrors, setItemErrors] = useState<Record<number, StructuredError>>({});
  const [lastOutcome, setLastOutcome] = useState<ReviewDecisionResponse | null>(null);

  const [selectedIds, setSelectedIds] = useState<Set<number>>(() => new Set());
  const [batchNote, setBatchNote] = useState("");
  const [batchSync, setBatchSync] = useState(false);
  const [batchRunning, setBatchRunning] = useState(false);
  const [batchSummary, setBatchSummary] = useState<BatchSummary | null>(null);

  const abortRef = useRef<AbortController | null>(null);
  const submitAbortRef = useRef<AbortController | null>(null);
  const batchAbortRef = useRef<AbortController | null>(null);
  const batchCancelRef = useRef(false);
  const seqRef = useRef(0);
  const scopeEpochRef = useRef(0);

  const abortAllRequests = useCallback(() => {
    batchCancelRef.current = true;
    abortRef.current?.abort();
    abortRef.current = null;
    submitAbortRef.current?.abort();
    submitAbortRef.current = null;
    batchAbortRef.current?.abort();
    batchAbortRef.current = null;
  }, []);

  const loadQueue = useCallback(async () => {
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    const seq = ++seqRef.current;
    const epoch = scopeEpochRef.current;

    setLoading(true);
    setError(null);
    void credVersion;
    try {
      const res = await apiClient.getReviewQueue(
        {
          caller_scope_filter: scope,
          status: statusFilter,
          reason_code: appliedReasonCode || undefined,
          doc_id: appliedDocId || undefined,
          safe_deferral_only: safeDeferralOnly || undefined,
          limit: pageSize,
          offset,
        },
        ctrl.signal,
      );
      if (seq !== seqRef.current || epoch !== scopeEpochRef.current || ctrl.signal.aborted) {
        return;
      }
      setItems(res.data.items);
      setTotal(res.data.total);
      setSelectedIds(new Set());
      setDrafts((prev) => {
        const next = { ...prev };
        for (const item of res.data.items) {
          if (!next[item.review_id]) {
            next[item.review_id] = makeDefaultDraft(item);
          }
        }
        return next;
      });
    } catch (err) {
      if (seq !== seqRef.current || epoch !== scopeEpochRef.current || ctrl.signal.aborted) {
        return;
      }
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      setItems([]);
      setTotal(0);
      setSelectedIds(new Set());
      if (err instanceof ApiClientError) {
        setError(err.structured);
      } else {
        setError({
          kind: "network",
          step: "审核队列加载失败",
          reason: "无法连接网关读取待人工复核列表",
          impact: "底层物性数据未受影响",
          nextStep: "请检查服务状态后点击刷新。",
          retryable: true,
        });
      }
    } finally {
      if (seq === seqRef.current && epoch === scopeEpochRef.current && !ctrl.signal.aborted) {
        setLoading(false);
      }
    }
  }, [scope, credVersion, statusFilter, appliedReasonCode, appliedDocId, safeDeferralOnly, pageSize, offset]);

  useEffect(() => {
    scopeEpochRef.current += 1;
    abortAllRequests();
    setOffset(0);
    setItems([]);
    setTotal(0);
    setDrafts({});
    setSelectedIds(new Set());
    setError(null);
    setLastOutcome(null);
    setItemErrors({});
    setSubmittingId(null);
    setBatchRunning(false);
    setBatchSummary(null);
  }, [scope, credVersion, abortAllRequests]);

  useEffect(() => {
    void loadQueue();
    return () => {
      abortAllRequests();
    };
  }, [loadQueue, abortAllRequests]);

  const updateDraft = (
    reviewId: number,
    item: ReviewQueueItemPayload,
    patch: Partial<ItemDecisionDraft>,
  ) => {
    setDrafts((prev) => ({
      ...prev,
      [reviewId]: { ...(prev[reviewId] ?? makeDefaultDraft(item)), ...patch },
    }));
  };

  const handleApplyFilters = (e?: React.FormEvent) => {
    e?.preventDefault();
    setAppliedReasonCode(reasonCodeInput.trim());
    setAppliedDocId(docIdInput.trim());
    setOffset(0);
    setSelectedIds(new Set());
  };

  const handleResetFilters = () => {
    setReasonCodeInput("");
    setAppliedReasonCode("");
    setDocIdInput("");
    setAppliedDocId("");
    setSafeDeferralOnly(false);
    setOffset(0);
    setSelectedIds(new Set());
  };

  const hasActiveFilters = Boolean(
    reasonCodeInput.trim() || appliedReasonCode || docIdInput.trim() || appliedDocId || safeDeferralOnly,
  );

  const openItems = useMemo(() => items.filter((item) => item.status === "open"), [items]);

  const selectionStats = useMemo(() => {
    let withProp = 0;
    let approvableWithProp = 0;
    let blockedHighRiskCount = 0;
    let withoutProp = 0;
    for (const item of openItems) {
      if (!selectedIds.has(item.review_id)) continue;
      if (item.prop_id) {
        withProp += 1;
        if (getItemBlockedHighRiskReason(item)) {
          blockedHighRiskCount += 1;
        } else {
          approvableWithProp += 1;
        }
      } else {
        withoutProp += 1;
      }
    }
    return {
      total: withProp + withoutProp,
      withProp,
      approvableWithProp,
      blockedHighRiskCount,
      withoutProp,
    };
  }, [openItems, selectedIds]);

  const allOpenSelected =
    openItems.length > 0 && openItems.every((item) => selectedIds.has(item.review_id));

  const toggleSelectAll = () => {
    if (allOpenSelected) {
      setSelectedIds(new Set());
    } else {
      setSelectedIds(new Set(openItems.map((item) => item.review_id)));
    }
  };

  const toggleSelectItem = (reviewId: number) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(reviewId)) next.delete(reviewId);
      else next.add(reviewId);
      return next;
    });
  };

  const handleSubmitDecision = async (item: ReviewQueueItemPayload) => {
    if (!canWrite || submittingId !== null || batchRunning) return;
    const draft = drafts[item.review_id] ?? makeDefaultDraft(item);
    const blockedReason = getItemBlockedHighRiskReason(item);

    // Client-side prop_id gating safeguard
    const effectiveAction: DecisionAction = item.prop_id
      ? draft.action === "dismiss"
        ? blockedReason
          ? "edit_approve"
          : "approve"
        : draft.action
      : "dismiss";

    // Defensive guard against accidental bare approve submission on high-risk rows
    if (item.prop_id && blockedReason && effectiveAction === "approve") {
      setItemErrors((prev) => ({
        ...prev,
        [item.review_id]: {
          kind: "validation",
          step: "高风险单条直接通过已拦截",
          reason: `该条目命中高风险阻断码 ${blockedReason}，禁止直接批准放行 (approve)`,
          impact: "该审核条目保持原状态未修改",
          nextStep: "请改用“修改并批准 (edit_approve)”人工修订确认，或选择“驳回 (reject)”。",
          retryable: false,
        },
      }));
      return;
    }

    const supersedeIds = draft.supersede_existing
      .split(/[,，\s]+/)
      .map((s) => s.trim())
      .filter(Boolean);

    const body: ReviewDecisionRequest = {
      action: effectiveAction,
      caller_scope_filter: scope,
      reviewer_note: draft.reviewer_note.trim() || undefined,
      supersede_existing: supersedeIds.length > 0 ? supersedeIds : undefined,
    };

    if (effectiveAction === "edit_approve") {
      const tempCheck = parseOptionalConditionNumber(draft.condition_temp_c, "温度 (°C)", {
        minTemp: ABS_ZERO_C,
      });
      const thickCheck = parseOptionalConditionNumber(draft.condition_thickness_mm, "厚度 (mm)", {
        positive: true,
      });
      const freqCheck = parseOptionalConditionNumber(draft.condition_frequency_hz, "频率 (Hz)", {
        positive: true,
      });
      const loadMpaCheck = parseOptionalConditionNumber(draft.condition_load_mpa, "载荷 (MPa)", {
        positive: true,
      });
      const loadKgCheck = parseOptionalConditionNumber(draft.condition_load_kg, "MFR 载荷 (kg)", {
        positive: true,
      });

      const firstErr = [tempCheck, thickCheck, freqCheck, loadMpaCheck, loadKgCheck].find(
        (c) => !c.ok,
      );
      if (firstErr && !firstErr.ok) {
        setItemErrors((prev) => ({
          ...prev,
          [item.review_id]: {
            kind: "validation",
            step: "修改并批准未提交",
            reason: firstErr.message,
            impact: "该审核条目保持原状态未修改",
            nextStep: "请修正无效的条件数值后重新提交。",
            retryable: false,
          },
        }));
        return;
      }

      body.raw_value_str = draft.raw_value_str.trim() || undefined;
      body.raw_unit = draft.raw_unit.trim() || undefined;
      body.value_role = draft.value_role;
      body.condition_state = draft.condition_state;

      const clearFields: NullableClearableField[] = [];
      const hadOriginalString = (val: string | null | undefined) =>
        typeof val === "string" && val.trim() !== "";
      const hadOriginalNumber = (val: number | null | undefined) =>
        typeof val === "number" && Number.isFinite(val);

      if (draft.test_standard_raw.trim()) {
        body.test_standard_raw = draft.test_standard_raw.trim();
      } else if (hadOriginalString(item.test_standard_raw)) {
        clearFields.push("test_standard_raw");
      }

      if (tempCheck.ok && tempCheck.value !== undefined) {
        body.condition_temp_c = tempCheck.value;
      } else if (hadOriginalNumber(item.condition_temp_c)) {
        clearFields.push("condition_temp_c");
      }

      if (thickCheck.ok && thickCheck.value !== undefined) {
        body.condition_thickness_mm = thickCheck.value;
      } else if (hadOriginalNumber(item.condition_thickness_mm)) {
        clearFields.push("condition_thickness_mm");
      }

      if (freqCheck.ok && freqCheck.value !== undefined) {
        body.condition_frequency_hz = freqCheck.value;
      } else if (hadOriginalNumber(item.condition_frequency_hz)) {
        clearFields.push("condition_frequency_hz");
      }

      if (loadMpaCheck.ok && loadMpaCheck.value !== undefined) {
        body.condition_load_mpa = loadMpaCheck.value;
      } else if (hadOriginalNumber(item.condition_load_mpa)) {
        clearFields.push("condition_load_mpa");
      }

      if (loadKgCheck.ok && loadKgCheck.value !== undefined) {
        body.condition_load_kg = loadKgCheck.value;
      } else if (hadOriginalNumber(item.condition_load_kg)) {
        clearFields.push("condition_load_kg");
      }

      if (draft.condition_direction) {
        body.condition_direction = draft.condition_direction;
      } else if (hadOriginalString(item.condition_direction)) {
        clearFields.push("condition_direction");
      }

      if (clearFields.length > 0) {
        body.clear_fields = clearFields;
      }
    }

    submitAbortRef.current?.abort();
    const ctrl = new AbortController();
    submitAbortRef.current = ctrl;
    const epoch = scopeEpochRef.current;

    setSubmittingId(item.review_id);
    setItemErrors((prev) => {
      const next = { ...prev };
      delete next[item.review_id];
      return next;
    });

    try {
      const res = await apiClient.postReviewDecision(item.review_id, body, ctrl.signal);
      if (epoch !== scopeEpochRef.current || ctrl.signal.aborted) return;
      setLastOutcome(res.data);
      await loadQueue();
      void refreshCatalogOverview();
    } catch (err) {
      if (epoch !== scopeEpochRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      const structured: StructuredError =
        err instanceof ApiClientError
          ? err.structured
          : {
              kind: "network",
              step: "审核裁决提交失败",
              reason: "无法连接网关写入审核结果",
              impact: "该条目保持原状态未修改",
              nextStep: "请检查服务状态后重试。",
              retryable: true,
            };
      setItemErrors((prev) => ({ ...prev, [item.review_id]: structured }));
    } finally {
      if (epoch === scopeEpochRef.current && !ctrl.signal.aborted) {
        setSubmittingId(null);
      }
    }
  };

  const handleCancelBatch = () => {
    if (!batchRunning) return;
    batchCancelRef.current = true;
    batchAbortRef.current?.abort();
  };

  const handleBatchDecision = async (action: "approve" | "reject" | "dismiss") => {
    if (batchRunning || submittingId !== null || !canWrite) return;
    const targets = openItems.filter((item) => {
      if (!selectedIds.has(item.review_id)) return false;
      if (action === "dismiss") return item.prop_id == null;
      if (action === "approve") {
        return item.prop_id != null && !getItemBlockedHighRiskReason(item);
      }
      return item.prop_id != null;
    });
    if (targets.length === 0) return;

    batchCancelRef.current = false;
    batchAbortRef.current?.abort();
    const ctrl = new AbortController();
    batchAbortRef.current = ctrl;
    const epoch = scopeEpochRef.current;

    setBatchRunning(true);
    setBatchSummary({
      action,
      total: targets.length,
      done: 0,
      succeeded: 0,
      skipped: 0,
      failed: [],
      warnings: [],
    });

    const note = batchNote.trim() || undefined;
    let succeeded = 0;
    let skipped = 0;
    const succeededIds = new Set<number>();
    const failed: Array<{ reviewId: number; code?: string; message: string }> = [];
    const warnings: string[] = [];
    let done = 0;
    let cancelled = false;

    try {
      const targetIds = targets.map((t) => t.review_id);
      const effectiveChunkSize = Math.max(1, Math.min(BATCH_DECIDE_CHUNK_SIZE, batchChunkSize));
      for (let start = 0; start < targetIds.length; start += effectiveChunkSize) {
        if (epoch !== scopeEpochRef.current || ctrl.signal.aborted || batchCancelRef.current) {
          cancelled = true;
          break;
        }
        const chunkIds = targetIds.slice(start, start + effectiveChunkSize);
        try {
          const res = await apiClient.batchDecideReviews(
            {
              review_ids: chunkIds,
              action,
              note,
              allow_v1_write: false,
              sync: batchSync,
            },
            ctrl.signal,
          );
          if (epoch !== scopeEpochRef.current) return;
          for (const sid of res.data.succeeded_ids) {
            succeeded += 1;
            succeededIds.add(sid);
          }
          skipped += res.data.skipped_ids.length;
          for (const f of res.data.failed) {
            failed.push({
              reviewId: f.review_id,
              code: f.code,
              message: formatBatchFailureMessage(f.code, f.detail),
            });
          }
          if (res.data.warnings && res.data.warnings.length > 0) {
            warnings.push(...res.data.warnings);
          }
          done += chunkIds.length;
        } catch (err) {
          if (epoch !== scopeEpochRef.current) return;
          if (
            (err instanceof ApiClientError && err.structured.kind === "cancelled") ||
            batchCancelRef.current ||
            ctrl.signal.aborted
          ) {
            cancelled = true;
            break;
          }
          const isUnauth =
            err instanceof ApiClientError &&
            (err.structured.status === 401 || err.structured.kind === "unauthorized");
          const msg =
            err instanceof ApiClientError
              ? err.structured.reason
              : err instanceof Error
                ? err.message
                : "请求失败";
          for (const cid of chunkIds) {
            failed.push({ reviewId: cid, code: isUnauth ? "unauthorized" : undefined, message: msg });
          }
          done += chunkIds.length;
          if (isUnauth) {
            // Stop immediately on 401 so subsequent chunks are not sent with invalid credentials,
            // and preserve selection of all un-succeeded items.
            cancelled = true;
            setBatchSummary({
              action,
              total: targets.length,
              done,
              succeeded,
              skipped,
              failed: [...failed],
              warnings: [...warnings],
            });
            break;
          }
        }

        if (epoch !== scopeEpochRef.current) return;
        setBatchSummary({
          action,
          total: targets.length,
          done,
          succeeded,
          skipped,
          failed: [...failed],
          warnings: [...warnings],
        });
      }

      if (epoch === scopeEpochRef.current) {
        if (cancelled) {
          // Keep un-succeeded items checked so user can resume or inspect
          setSelectedIds((prev) => {
            const next = new Set(prev);
            for (const sid of succeededIds) next.delete(sid);
            return next;
          });
          setBatchSummary({
            action,
            total: targets.length,
            done: succeeded + skipped + failed.length,
            succeeded,
            skipped,
            failed: [...failed],
            warnings: [...warnings],
          });
          if (succeeded > 0) {
            void refreshCatalogOverview();
          }
        } else {
          setSelectedIds((prev) => {
            const next = new Set(prev);
            for (const sid of succeededIds) next.delete(sid);
            return next;
          });
          await loadQueue();
          void refreshCatalogOverview();
        }
      }
    } finally {
      if (epoch === scopeEpochRef.current) {
        setBatchRunning(false);
        batchCancelRef.current = false;
      }
    }
  };

  const startRange = total === 0 ? 0 : offset + 1;
  const endRange = Math.min(total, offset + pageSize);

  return (
    <div className="wb-stack">
      <section className="surface-panel" aria-label="人工审核工作台">
        <div className="wb-toolbar">
          <div className="wb-toolbar-left">
            <div className="filter-pill-group" role="group" aria-label="按审核状态筛选">
              {(
                [
                  { value: "open", label: "待复核 (open)" },
                  { value: "resolved", label: "已处理 (resolved)" },
                  { value: "dismissed", label: "已忽略 (dismissed)" },
                ] as Array<{ value: ReviewStatusFilter; label: string }>
              ).map((opt) => (
                <button
                  key={opt.value}
                  type="button"
                  className={`filter-pill${statusFilter === opt.value ? " is-active" : ""}`}
                  aria-pressed={statusFilter === opt.value}
                  onClick={() => {
                    setStatusFilter(opt.value);
                    setOffset(0);
                    setSelectedIds(new Set());
                  }}
                >
                  {opt.label}
                </button>
              ))}
            </div>
            <span className="section-note mono">
              作用域：{scope} · 共 {total} 条
            </span>
          </div>

          <div className="wb-toolbar-right">
            <button
              type="button"
              className="btn btn-sm"
              disabled={loading || batchRunning}
              onClick={() => void loadQueue()}
            >
              <IconRefresh size={12} />
              <span>刷新队列</span>
            </button>
          </div>
        </div>

        {!authMeLoading && !canWrite ? (
          <div className="callout callout-warn" role="status" style={{ marginTop: 12 }}>
            <div className="callout-title">
              <IconAlert size={14} />
              <span>当前账号为只读权限（reader），仅可查看审核队列，已禁用裁决提交。</span>
            </div>
          </div>
        ) : null}

        {/* Filter bar for backlog triage */}
        <form className="wb-review-filter-bar" onSubmit={handleApplyFilters} aria-label="审核队列筛选条件">
          <div className="form-inline-field" style={{ flex: "1 1 200px" }}>
            <label htmlFor="rv-filter-reason">原因码 (reason_code)</label>
            <input
              id="rv-filter-reason"
              list="rv-reason-code-list"
              className="input input-sm mono"
              placeholder="选择或输入原因码…"
              value={reasonCodeInput}
              onChange={(e) => {
                setReasonCodeInput(e.target.value);
              }}
            />
            <datalist id="rv-reason-code-list">
              {COMMON_REASON_CODES.map((code) => (
                <option key={code} value={code} />
              ))}
            </datalist>
          </div>

          <div className="form-inline-field" style={{ flex: "1 1 180px" }}>
            <label htmlFor="rv-filter-doc">来源文档 (doc_id)</label>
            <input
              id="rv-filter-doc"
              className="input input-sm mono"
              placeholder="输入精确 doc_id…"
              value={docIdInput}
              onChange={(e) => {
                setDocIdInput(e.target.value);
              }}
            />
          </div>

          <label className="switch-inline" style={{ paddingBottom: 6 }}>
            <input
              type="checkbox"
              checked={safeDeferralOnly}
              onChange={(e) => {
                setSafeDeferralOnly(e.target.checked);
                setOffset(0);
                setSelectedIds(new Set());
              }}
            />
            <span>仅看安全暂缓 (safe_deferral_only)</span>
          </label>

          <button type="submit" className="btn btn-sm btn-primary">
            应用筛选
          </button>

          {hasActiveFilters ? (
            <button type="button" className="btn btn-sm btn-ghost" onClick={handleResetFilters}>
              重置筛选
            </button>
          ) : null}
        </form>

        {/* Batch decision bar (open status only) */}
        {statusFilter === "open" && openItems.length > 0 ? (
          <div className="wb-review-batch-bar" role="region" aria-label="批量裁决操作条">
            <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 10 }}>
              <label className="wb-review-check">
                <input
                  type="checkbox"
                  checked={allOpenSelected}
                  onChange={toggleSelectAll}
                  aria-label="全选或反选当前页"
                />
                <span>全选当前页 ({openItems.length})</span>
              </label>
              <span className="section-note mono">
                已选 {selectionStats.total} 条（含关联物性 {selectionStats.withProp} · 无关联物性{" "}
                {selectionStats.withoutProp}
                {selectionStats.blockedHighRiskCount > 0
                  ? ` · 高风险 ${selectionStats.blockedHighRiskCount}`
                  : ""}
                ）
              </span>
            </div>

            {selectionStats.blockedHighRiskCount > 0 ? (
              <div className="section-note" role="alert" style={{ color: "var(--err-text, #9f2d20)", fontWeight: 500 }}>
                {selectionStats.approvableWithProp === 0
                  ? "高风险项禁止一键批审，请逐条手工修订（edit_approve）"
                  : `已选 ${selectionStats.blockedHighRiskCount} 条高风险项将自动跳过，仅批量批准 ${selectionStats.approvableWithProp} 条安全项（高风险项请逐条手工修订 edit_approve）`}
              </div>
            ) : null}

            <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 8 }}>
              <input
                className="input input-sm"
                style={{ minWidth: 180 }}
                aria-label="批量审核备注"
                placeholder="统一批量备注（可选）…"
                value={batchNote}
                onChange={(e) => setBatchNote(e.target.value)}
                disabled={batchRunning}
              />
              <label className="switch-inline" style={{ marginRight: 4 }}>
                <input
                  type="checkbox"
                  checked={batchSync}
                  disabled={batchRunning}
                  onChange={(e) => setBatchSync(e.target.checked)}
                />
                <span>裁决后立即同步向量库（sync=true）</span>
              </label>
              <button
                type="button"
                className="btn btn-sm btn-primary"
                disabled={
                  !canWrite ||
                  batchRunning ||
                  submittingId !== null ||
                  selectionStats.approvableWithProp === 0
                }
                title={
                  selectionStats.blockedHighRiskCount > 0 &&
                  selectionStats.approvableWithProp === 0
                    ? "高风险项禁止一键批审，请逐条手工修订（edit_approve）"
                    : undefined
                }
                onClick={() => void handleBatchDecision("approve")}
              >
                批量批准 ({selectionStats.approvableWithProp})
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={!canWrite || batchRunning || submittingId !== null || selectionStats.withProp === 0}
                onClick={() => void handleBatchDecision("reject")}
              >
                批量驳回 ({selectionStats.withProp})
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={!canWrite || batchRunning || submittingId !== null || selectionStats.withoutProp === 0}
                onClick={() => void handleBatchDecision("dismiss")}
              >
                批量忽略 ({selectionStats.withoutProp})
              </button>
              {batchRunning ? (
                <button
                  type="button"
                  className="btn btn-sm btn-danger"
                  onClick={handleCancelBatch}
                >
                  取消批量
                </button>
              ) : null}
            </div>
          </div>
        ) : null}

        {batchSummary ? (
          <div
            className={`callout ${
              batchRunning
                ? "callout-accent"
                : batchSummary.failed.length > 0
                  ? "callout-warn"
                  : "callout-ok"
            }`}
            style={{ marginTop: 12 }}
            role="status"
            aria-live="polite"
          >
            <div className="callout-title">
              {batchRunning ? (
                <span className="pulse-ring" aria-hidden="true" />
              ) : batchSummary.failed.length > 0 ? (
                <IconAlert size={14} />
              ) : (
                <IconCheck size={14} />
              )}
              <span>
                批量裁决（{batchSummary.action}）进度：
                <strong className="mono">
                  {batchSummary.done}/{batchSummary.total}
                </strong>
                {" · "}成功 {batchSummary.succeeded} 条 · 跳过 {batchSummary.skipped} 条 · 失败{" "}
                {batchSummary.failed.length} 条
              </span>
            </div>
            {batchSummary.failed.length > 0 ? (
              <div className="section-note" style={{ marginTop: 6 }}>
                失败明细：
                {batchSummary.failed
                  .slice(0, 5)
                  .map((f) => `#${f.reviewId}(${f.code ? `${f.code}: ` : ""}${f.message})`)
                  .join("；")}
                {batchSummary.failed.length > 5 ? ` 等 ${batchSummary.failed.length} 项` : ""}
              </div>
            ) : null}
            {batchSummary.warnings && batchSummary.warnings.length > 0 ? (
              <div className="section-note" style={{ marginTop: 4 }}>
                提示：{batchSummary.warnings.join("；")}
              </div>
            ) : null}
          </div>
        ) : null}

        {lastOutcome ? (
          <div className="callout callout-ok" style={{ marginTop: 12 }} role="status">
            <div className="callout-title">
              <IconCheck size={14} />
              <span>
                审核单 <strong className="mono">#{lastOutcome.review_id}</strong> 已完成裁决（动作：
                <span className="mono">{lastOutcome.action}</span> · 状态：
                {formatReviewStatus(lastOutcome.review_status)}
                {lastOutcome.trust_level ? ` · 可信度：${lastOutcome.trust_level}` : ""}
                {lastOutcome.outbox_seq_ids.length > 0
                  ? ` · Outbox [${lastOutcome.outbox_seq_ids.join(", ")}]`
                  : ""}
                ）
              </span>
            </div>
          </div>
        ) : null}

        {loading ? (
          <div className="loading-box" role="status">
            <span className="pulse-ring" aria-hidden="true" />
            <span>正在加载人工审核队列…</span>
          </div>
        ) : null}

        {!loading && error ? (
          <FourElementCallout
            error={error}
            onRetry={() => void loadQueue()}
            onOpenCredentials={openCredentialModal}
          />
        ) : null}

        {!loading && !error && items.length === 0 ? (
          <div className="empty-state" role="status" style={{ marginTop: 14 }}>
            <div className="empty-state-title">当前状态下暂无待审核记录</div>
            <div className="empty-state-desc">
              作用域 <span className="mono">{scope}</span> 下（状态：{statusFilter}）无匹配条目。
            </div>
            {hasActiveFilters ? (
              <button type="button" className="btn btn-sm" onClick={handleResetFilters}>
                重置筛选条件
              </button>
            ) : null}
          </div>
        ) : null}

        {!loading && !error && items.length > 0 ? (
          <div className="wb-review-list" style={{ marginTop: 14 }}>
            {items.map((item) => {
              const draft = drafts[item.review_id] ?? makeDefaultDraft(item);
              const itemErr = itemErrors[item.review_id];
              const isOpen = item.status === "open";
              const isBusy = submittingId === item.review_id || batchRunning;
              const hasProp = item.prop_id != null;
              const blockedReason = getItemBlockedHighRiskReason(item);
              const reasonLabel =
                ownLookup(REASON_CODE_LABELS, (blockedReason ?? item.reason_code).toLowerCase()) ??
                null;
              const roleLabel =
                (item.value_role && ownLookup(VALUE_ROLE_LABELS, item.value_role)) ||
                item.value_role ||
                "—";
              const hasPayload = item.payload_json !== null && item.payload_json !== undefined;

              return (
                <article
                  key={item.review_id}
                  className="wb-review-card"
                  aria-label={`审核条目 #${item.review_id}`}
                >
                  <div className="wb-review-head">
                    <div className="wb-review-meta">
                      {isOpen ? (
                        <input
                          type="checkbox"
                          checked={selectedIds.has(item.review_id)}
                          disabled={batchRunning}
                          onChange={() => toggleSelectItem(item.review_id)}
                          aria-label={`选择审核条目 #${item.review_id}`}
                        />
                      ) : null}
                      <span className="pill pill-subtle mono">#{item.review_id}</span>
                      <span
                        className={`pill ${
                          isOpen
                            ? "pill-warn"
                            : item.status === "dismissed"
                              ? "pill-subtle"
                              : "pill-ok"
                        }`}
                      >
                        <span
                          className={`dot ${
                            isOpen
                              ? "dot-warn"
                              : item.status === "dismissed"
                                ? "dot-muted"
                                : "dot-ok"
                          }`}
                          aria-hidden="true"
                        />
                        <span>
                          {isOpen ? "待复核" : item.status === "dismissed" ? "已忽略" : "已处理"}
                        </span>
                      </span>
                      <span className="cond-tag mono" title={reasonLabel ?? undefined}>
                        {item.reason_code}
                      </span>
                      {blockedReason ? (
                        <span
                          className="pill pill-err"
                          title={
                            reasonLabel
                              ? `${reasonLabel}（${blockedReason}）：高风险项禁止一键批审，请逐条手工修订（edit_approve）`
                              : `高风险阻断码 ${blockedReason}：禁止一键批审，请逐条手工修订（edit_approve）`
                          }
                        >
                          高风险 · 需手工修订审批
                        </span>
                      ) : null}
                      {item.is_safe_deferral ? (
                        <span className="pill pill-ref">安全暂缓 (safe_deferral)</span>
                      ) : null}
                      {item.conflict_group_id ? (
                        <span className="pill pill-err mono">
                          冲突组: {item.conflict_group_id}
                        </span>
                      ) : null}
                    </div>

                    <div className="wb-review-actions-top">
                      {item.block_id ? (
                        <button
                          type="button"
                          className="link-action mono"
                          onClick={() =>
                            openEvidence({
                              blockId: item.block_id!,
                              propId: item.prop_id,
                              titleHint: item.file_name || item.canonical_grade || item.doc_id,
                            })
                          }
                        >
                          溯源原文 {item.block_id} ↗
                        </button>
                      ) : null}
                    </div>
                  </div>

                  <div className="wb-review-body">
                    <div className="wb-review-fact">
                      <strong>{item.canonical_grade ?? "未识别牌号"}</strong>
                      <span className="topbar-sep">·</span>
                      <span>
                        {item.property_name_std
                          ? formatPropertyLabel(item.property_name_std)
                          : "未知物性"}
                      </span>
                      <span className="val-num mono" style={{ marginLeft: 8 }}>
                        {item.raw_value_str ?? "—"}
                      </span>
                      {item.raw_unit ? (
                        <span className="val-unit mono">{item.raw_unit}</span>
                      ) : null}
                    </div>

                    <div className="cond-line" style={{ marginTop: 6 }}>
                      <span className="cond-tag">数值角色：{roleLabel}</span>
                      <span className="cond-tag">
                        条件状态：{formatConditionState(item.condition_state)}
                      </span>
                      {item.test_standard_raw ? (
                        <span className="cond-tag mono">标准：{item.test_standard_raw}</span>
                      ) : null}
                      {item.condition_temp_c !== null && item.condition_temp_c !== undefined ? (
                        <span className="cond-tag mono">温度：{item.condition_temp_c} °C</span>
                      ) : null}
                      {item.condition_thickness_mm !== null &&
                      item.condition_thickness_mm !== undefined ? (
                        <span className="cond-tag mono">
                          厚度：{item.condition_thickness_mm} mm
                        </span>
                      ) : null}
                      {item.condition_frequency_hz !== null &&
                      item.condition_frequency_hz !== undefined ? (
                        <span className="cond-tag mono">
                          频率：{item.condition_frequency_hz} Hz
                        </span>
                      ) : null}
                      {item.condition_load_mpa !== null && item.condition_load_mpa !== undefined ? (
                        <span className="cond-tag mono">载荷：{item.condition_load_mpa} MPa</span>
                      ) : null}
                      {item.condition_load_kg !== null && item.condition_load_kg !== undefined ? (
                        <span className="cond-tag mono">MFR：{item.condition_load_kg} kg</span>
                      ) : null}
                      {item.condition_direction ? (
                        <span className="cond-tag mono">
                          方向：
                          {ownLookup(CONDITION_DIRECTION_LABELS, item.condition_direction) ??
                            item.condition_direction}
                        </span>
                      ) : null}
                      <span className="cond-tag" title={item.doc_id}>
                        来源文档：{item.file_name ?? item.doc_id}
                      </span>
                      {item.created_at ? (
                        <span className="section-note mono">{formatDateTime(item.created_at)}</span>
                      ) : null}
                    </div>

                    {hasPayload ? (
                      <details className="raw-echo-details wb-review-payload-details">
                        <summary className="raw-echo-summary">
                          查看触发上下文 (payload_json)：{summarizePayload(item.payload_json)}
                        </summary>
                        <pre className="code-pre mono wb-review-payload-pre">
                          {formatPayloadJson(item.payload_json)}
                        </pre>
                      </details>
                    ) : null}
                  </div>

                  {isOpen ? (
                    <div className="wb-review-decision">
                      <div className="wb-review-gate-hint" role="note">
                        {!hasProp
                          ? "该条目未关联结构化物性，仅支持忽略关闭 (dismiss)"
                          : blockedReason
                            ? `高风险条目（${blockedReason}）已禁用单条直接通过 (approve)，请改用修改并批准 (edit_approve) 或驳回 (reject)`
                            : "已关联物性请使用批准/修改批准/驳回"}
                      </div>

                      <div className="wb-review-controls">
                        <div className="form-inline-field">
                          <label htmlFor={`rv-action-${item.review_id}`}>裁决动作</label>
                          <select
                            id={`rv-action-${item.review_id}`}
                            className="select select-sm"
                            value={draft.action}
                            onChange={(e) =>
                              updateDraft(item.review_id, item, {
                                action: e.target.value as DecisionAction,
                              })
                            }
                          >
                            <option
                              value="approve"
                              disabled={!hasProp || Boolean(blockedReason)}
                            >
                              {blockedReason
                                ? "直接通过（高风险已禁用，请改用修正通过或驳回）"
                                : "批准放行 (approve)"}
                            </option>
                            <option value="edit_approve" disabled={!hasProp}>
                              修改并批准 (edit_approve)
                            </option>
                            <option value="reject" disabled={!hasProp}>
                              驳回 (reject)
                            </option>
                            <option value="dismiss" disabled={hasProp}>
                              忽略关闭 (dismiss)
                            </option>
                          </select>
                        </div>

                        <div className="form-inline-field" style={{ flex: "1 1 200px" }}>
                          <label htmlFor={`rv-note-${item.review_id}`}>审核备注</label>
                          <input
                            id={`rv-note-${item.review_id}`}
                            className="input input-sm"
                            placeholder="填写复核说明（可选）…"
                            value={draft.reviewer_note}
                            onChange={(e) =>
                              updateDraft(item.review_id, item, { reviewer_note: e.target.value })
                            }
                          />
                        </div>

                        {hasProp ? (
                          <div className="form-inline-field" style={{ flex: "1 1 180px" }}>
                            <label htmlFor={`rv-sup-${item.review_id}`}>
                              替代冲突 prop_id（逗号分隔，可选）
                            </label>
                            <input
                              id={`rv-sup-${item.review_id}`}
                              className="input input-sm mono"
                              placeholder="如 prop_001, prop_002"
                              value={draft.supersede_existing}
                              onChange={(e) =>
                                updateDraft(item.review_id, item, {
                                  supersede_existing: e.target.value,
                                })
                              }
                            />
                          </div>
                        ) : null}

                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          disabled={!canWrite || isBusy}
                          title={!canWrite ? "只读角色 (reader) 无法提交审核裁决" : undefined}
                          onClick={() => void handleSubmitDecision(item)}
                        >
                          {submittingId === item.review_id ? "提交中…" : "提交审核裁决"}
                        </button>
                      </div>

                      {hasProp && draft.action === "edit_approve" ? (
                        <div className="wb-review-edit-grid wb-review-edit-grid-wide">
                          <div className="form-inline-field">
                            <label htmlFor={`rv-val-${item.review_id}`}>
                              修正数值 (raw_value_str)
                            </label>
                            <input
                              id={`rv-val-${item.review_id}`}
                              className="input input-sm mono"
                              value={draft.raw_value_str}
                              onChange={(e) =>
                                updateDraft(item.review_id, item, { raw_value_str: e.target.value })
                              }
                            />
                          </div>
                          <div className="form-inline-field">
                            <label htmlFor={`rv-unit-${item.review_id}`}>修正单位 (raw_unit)</label>
                            <input
                              id={`rv-unit-${item.review_id}`}
                              className="input input-sm mono"
                              value={draft.raw_unit}
                              onChange={(e) =>
                                updateDraft(item.review_id, item, { raw_unit: e.target.value })
                              }
                            />
                          </div>
                          <div className="form-inline-field">
                            <label htmlFor={`rv-role-${item.review_id}`}>数值角色</label>
                            <select
                              id={`rv-role-${item.review_id}`}
                              className="select select-sm"
                              value={draft.value_role}
                              onChange={(e) =>
                                updateDraft(item.review_id, item, {
                                  value_role: e.target.value as ItemDecisionDraft["value_role"],
                                })
                              }
                            >
                              <option value="typical">典型值 (typical)</option>
                              <option value="nominal">标称值 (nominal)</option>
                              <option value="min">最小值 (min)</option>
                              <option value="max">最大值 (max)</option>
                              <option value="unspecified">未注明 (unspecified)</option>
                            </select>
                          </div>
                          <div className="form-inline-field">
                            <label htmlFor={`rv-cond-${item.review_id}`}>干湿态</label>
                            <select
                              id={`rv-cond-${item.review_id}`}
                              className="select select-sm"
                              value={draft.condition_state}
                              onChange={(e) =>
                                updateDraft(item.review_id, item, {
                                  condition_state: e.target.value as ConditionState,
                                })
                              }
                            >
                              {CONDITION_STATES.map((c) => (
                                <option key={c.value} value={c.value}>
                                  {c.label}
                                </option>
                              ))}
                            </select>
                          </div>

                          <div className="form-inline-field">
                            <label htmlFor={`rv-std-${item.review_id}`}>
                              测试标准 (test_standard_raw)
                            </label>
                            <input
                              id={`rv-std-${item.review_id}`}
                              className="input input-sm mono"
                              placeholder="如 ISO 527-2"
                              value={draft.test_standard_raw}
                              onChange={(e) =>
                                updateDraft(item.review_id, item, {
                                  test_standard_raw: e.target.value,
                                })
                              }
                            />
                          </div>
                          <div className="form-inline-field">
                            <label htmlFor={`rv-temp-${item.review_id}`}>
                              温度 (°C)
                            </label>
                            <input
                              id={`rv-temp-${item.review_id}`}
                              type="number"
                              step="any"
                              className="input input-sm mono"
                              placeholder="如 23"
                              value={draft.condition_temp_c}
                              onChange={(e) =>
                                updateDraft(item.review_id, item, {
                                  condition_temp_c: e.target.value,
                                })
                              }
                            />
                          </div>
                          <div className="form-inline-field">
                            <label htmlFor={`rv-thick-${item.review_id}`}>
                              厚度 (mm)
                            </label>
                            <input
                              id={`rv-thick-${item.review_id}`}
                              type="number"
                              step="any"
                              className="input input-sm mono"
                              placeholder="如 1.6"
                              value={draft.condition_thickness_mm}
                              onChange={(e) =>
                                updateDraft(item.review_id, item, {
                                  condition_thickness_mm: e.target.value,
                                })
                              }
                            />
                          </div>
                          <div className="form-inline-field">
                            <label htmlFor={`rv-freq-${item.review_id}`}>
                              频率 (Hz)
                            </label>
                            <input
                              id={`rv-freq-${item.review_id}`}
                              type="number"
                              step="any"
                              className="input input-sm mono"
                              placeholder="如 1000"
                              value={draft.condition_frequency_hz}
                              onChange={(e) =>
                                updateDraft(item.review_id, item, {
                                  condition_frequency_hz: e.target.value,
                                })
                              }
                            />
                          </div>
                          <div className="form-inline-field">
                            <label htmlFor={`rv-load-mpa-${item.review_id}`}>
                              载荷 (MPa)
                            </label>
                            <input
                              id={`rv-load-mpa-${item.review_id}`}
                              type="number"
                              step="any"
                              className="input input-sm mono"
                              placeholder="如 1.8"
                              value={draft.condition_load_mpa}
                              onChange={(e) =>
                                updateDraft(item.review_id, item, {
                                  condition_load_mpa: e.target.value,
                                })
                              }
                            />
                          </div>
                          <div className="form-inline-field">
                            <label htmlFor={`rv-load-kg-${item.review_id}`}>
                              MFR 载荷 (kg)
                            </label>
                            <input
                              id={`rv-load-kg-${item.review_id}`}
                              type="number"
                              step="any"
                              className="input input-sm mono"
                              placeholder="如 2.16"
                              value={draft.condition_load_kg}
                              onChange={(e) =>
                                updateDraft(item.review_id, item, {
                                  condition_load_kg: e.target.value,
                                })
                              }
                            />
                          </div>
                          <div className="form-inline-field">
                            <label htmlFor={`rv-dir-${item.review_id}`}>测试方向</label>
                            <select
                              id={`rv-dir-${item.review_id}`}
                              className="select select-sm"
                              value={draft.condition_direction}
                              onChange={(e) =>
                                updateDraft(item.review_id, item, {
                                  condition_direction: e.target.value as DirectionOption,
                                })
                              }
                            >
                              <option value="">未指定</option>
                              <option value="MD">MD（纵向）</option>
                              <option value="TD">TD（横向）</option>
                              <option value="ISO">ISO（各向同性）</option>
                              <option value="IN_PLANE">面内 (In-Plane)</option>
                              <option value="THROUGH_PLANE">穿透/法向 (Through-Plane)</option>
                            </select>
                          </div>
                        </div>
                      ) : null}

                      {itemErr ? (
                        <FourElementCallout
                          error={itemErr}
                          compact
                          onRetry={() => void handleSubmitDecision(item)}
                          onOpenCredentials={openCredentialModal}
                        />
                      ) : null}
                    </div>
                  ) : item.reviewer_note ? (
                    <div className="section-note" style={{ marginTop: 8 }}>
                      已处理备注：{item.reviewer_note}
                    </div>
                  ) : null}
                </article>
              );
            })}
          </div>
        ) : null}

        {!loading && !error && total > 0 ? (
          <div className="pagination-bar">
            <span className="mono">
              显示第 {startRange}–{endRange} 条，共 {total} 条
            </span>
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
              <label
                htmlFor="rv-page-size"
                className="section-note"
                style={{ display: "inline-flex", alignItems: "center", gap: 6 }}
              >
                <span>每页</span>
                <select
                  id="rv-page-size"
                  aria-label="每页显示条数"
                  className="select select-sm mono"
                  value={pageSize}
                  disabled={batchRunning}
                  onChange={(e) => {
                    const nextSize = Number(e.target.value);
                    if (Number.isFinite(nextSize) && nextSize > 0) {
                      setPageSize(nextSize);
                      setOffset(0);
                      setSelectedIds(new Set());
                    }
                  }}
                >
                  {PAGE_SIZE_OPTIONS.map((opt) => (
                    <option key={opt} value={opt}>
                      {opt} 条
                    </option>
                  ))}
                </select>
              </label>
              <button
                type="button"
                className="btn btn-sm"
                disabled={offset <= 0 || batchRunning}
                onClick={() => setOffset((prev) => Math.max(0, prev - pageSize))}
              >
                上一页
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={offset + pageSize >= total || batchRunning}
                onClick={() => setOffset((prev) => prev + pageSize)}
              >
                下一页
              </button>
            </div>
          </div>
        ) : null}
      </section>
    </div>
  );
};
