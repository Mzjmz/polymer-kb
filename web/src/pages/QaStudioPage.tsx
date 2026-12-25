import React, { useEffect, useMemo, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { ApiClientError, apiClient } from "../api/client";
import type {
  AnswerCitationPayload,
  EvidenceHighlightItem,
  EvidenceTarget,
  FeedbackRating,
  NearMissCandidate,
  VerificationStatus,
} from "../api/types";
import { FourElementCallout } from "../components/FourElementCallout";
import { IconAlert, IconCheck, IconCompose, IconCopy, IconX } from "../components/Icons";
import { PropertyFactTable } from "../components/PropertyFactTable";
import { usePortal } from "../state/PortalContext";
import {
  analyzeMultiConditionDiffs,
  dedupeGatedFacts,
  formatMultiConditionWarning,
  ownLookup,
} from "../utils/conditions";
import { EXPERIMENT_IDS, QA_EXAMPLES, TRIGGER_REASON_LABELS, WARNING_LABELS } from "../utils/constants";
import { downloadComparisonCsv, downloadComparisonExcelXml } from "../utils/exportCompare";
import {
  copyToClipboard,
  formatPropertyLabel,
  formatRouteMode,
  normalizeRouteMode,
  shortenFileName,
} from "../utils/format";
import { renderSafeLatex } from "../utils/safeLatex";
import { extractCitationKeys, makeCitationKey, renderSafeMarkdown } from "../utils/safeMarkdown";

const SSE_STAGES: Array<{ key: string; label: string }> = [
  { key: "routing", label: "路由判断" },
  { key: "retrieving", label: "检索证据" },
  { key: "reranking", label: "精排筛选" },
  { key: "synthesizing", label: "生成回答" },
  { key: "verifying", label: "事实核验" },
];

interface DedupedCitation extends AnswerCitationPayload {
  count: number;
  index: number;
}

function isGatedCitationRole(role: string): boolean {
  return role === "gated_structured_fact" || role === "verified_property_card";
}

function buildOrderedCitations(
  citations: AnswerCitationPayload[],
  scanTexts: Array<string | null | undefined>,
): { ordered: DedupedCitation[]; indexMap: Map<string, number> } {
  const merged = new Map<string, Omit<DedupedCitation, "index">>();
  for (const c of citations) {
    const key = makeCitationKey(c.doc_id, c.block_id, c.page_no);
    const existing = merged.get(key);
    if (existing) {
      existing.count += 1;
      const incomingPreferred =
        (c.verified && !existing.verified) ||
        (c.verified === existing.verified &&
          isGatedCitationRole(c.evidence_role) &&
          !isGatedCitationRole(existing.evidence_role));
      if (incomingPreferred) {
        existing.verified = c.verified;
        existing.evidence_role = c.evidence_role;
      }
      if (!existing.file_name && c.file_name) {
        existing.file_name = c.file_name;
      }
    } else {
      merged.set(key, { ...c, count: 1 });
    }
  }

  const ordered: DedupedCitation[] = [];
  const indexMap = new Map<string, number>();
  const added = new Set<string>();

  for (const raw of scanTexts) {
    if (!raw) continue;
    for (const key of extractCitationKeys(raw)) {
      if (added.has(key)) continue;
      const entry = merged.get(key);
      if (!entry) continue;
      const nextIdx = ordered.length + 1;
      added.add(key);
      indexMap.set(key, nextIdx);
      ordered.push({ ...entry, index: nextIdx });
    }
  }

  for (const [key, entry] of merged.entries()) {
    if (added.has(key)) continue;
    const nextIdx = ordered.length + 1;
    added.add(key);
    indexMap.set(key, nextIdx);
    ordered.push({ ...entry, index: nextIdx });
  }

  return { ordered, indexMap };
}

function cleanStructuredRawEchoLines(raw: string): string[] {
  return raw
    .replace(/\r\n/g, "\n")
    .split("\n")
    .map((line) => {
      // Remove key=null noise while preserving [doc|blk|p.N] citation tokens
      const tokens: string[] = [];
      const protectedLine = line.replace(/\[[^|\]]+\|[^|\]]+\|p\.\d+\]/g, (m) => {
        const placeholder = `__CITE_SLOT_${tokens.length}__`;
        tokens.push(m);
        return placeholder;
      });
      const cleaned = protectedLine
        .replace(/(?:^|[,;|\s])([A-Za-z_][A-Za-z0-9_.-]*)\s*=\s*null\b(?=\s*[,;|)]|\s|$)/gi, "")
        .replace(/\(\s*\)/g, "")
        .replace(/\s*\|\s*\|\s*/g, " | ")
        .replace(/\s*,\s*,\s*/g, ", ")
        .replace(/\s*;\s*;\s*/g, "; ")
        .replace(/^[\s,;|]+|[\s,;|]+$/g, "")
        .replace(/\s{2,}/g, " ")
        .trim();
      return cleaned.replace(/__CITE_SLOT_(\d+)__/g, (_, idx) => tokens[Number(idx)] ?? "");
    })
    .filter((line) => line.length > 0);
}

interface EvidenceHighlightsStripProps {
  highlights: EvidenceHighlightItem[];
  onInspect: (target: EvidenceTarget) => void;
}

const EvidenceHighlightsStrip: React.FC<EvidenceHighlightsStripProps> = ({
  highlights,
  onInspect,
}) => {
  if (highlights.length === 0) return null;
  return (
    <details className="evidence-highlights-details">
      <summary className="evidence-highlights-summary">
        <span>原文直摘速览（零改写对照 · {highlights.length} 条）</span>
        <span className="section-note">点击任意条目溯源原文段落</span>
      </summary>
      <div className="evidence-highlights-list">
        {highlights.map((item, idx) => (
          <button
            key={`${item.doc_id}::${item.block_id}::${item.page_no}::${idx}`}
            type="button"
            className="evidence-highlight-card"
            onClick={() =>
              onInspect({
                blockId: item.block_id,
                titleHint: item.file_name || item.doc_id,
              })
            }
          >
            <div className="evidence-highlight-head">
              <span className="dot dot-ref" aria-hidden="true" />
              <span>
                {item.file_name
                  ? shortenFileName(item.file_name, 34)
                  : shortenFileName(item.doc_id, 20)}
              </span>
              <span className="pill pill-subtle mono">p.{item.page_no}</span>
              <span className="section-note">点击查看原文</span>
            </div>
            <div className="evidence-highlight-excerpt">
              {renderSafeLatex(item.excerpt, `hl-${idx}`)}
            </div>
          </button>
        ))}
      </div>
    </details>
  );
};

function resolveVerificationBadge(
  status: VerificationStatus | null | undefined,
  patchCount: number | undefined,
  verifyAnswerEnabled: boolean | null,
): { pillClass: string; dotClass: string; label: string } | null {
  if (status === "verified_pass") {
    return {
      pillClass: "pill-ok",
      dotClass: "dot-ok",
      label: "已通过二阶段事实核验",
    };
  }
  if (status === "verified_patched") {
    const label =
      typeof patchCount === "number" && patchCount > 0
        ? `已完成二阶段核验 · 已自动纠偏 ${patchCount} 处`
        : "已完成二阶段核验 · 已自动纠偏";
    return {
      pillClass: "pill-hybrid",
      dotClass: "dot-hybrid",
      label,
    };
  }
  if (status === "fallback") {
    return {
      pillClass: "pill-warn",
      dotClass: "dot-warn",
      label: "二阶段核验回退 · 请核对原文引用",
    };
  }
  if (status === "skipped" || verifyAnswerEnabled === false) {
    return {
      pillClass: "pill-subtle",
      dotClass: "dot-muted",
      label: "快速模式 · 未执行二阶段核验",
    };
  }
  return null;
}

const FEEDBACK_CATEGORIES: Array<{ value: string; label: string }> = [
  { value: "numeric_error", label: "数值/单位偏差" },
  { value: "citation_mismatch", label: "引用来源不符" },
  { value: "condition_missed", label: "测试条件遗漏" },
  { value: "incomplete_answer", label: "回答不完整" },
  { value: "other", label: "其他问题" },
];

interface NearMissSectionProps {
  candidates: NearMissCandidate[];
  onInspect: (target: EvidenceTarget) => void;
}

const NearMissSection: React.FC<NearMissSectionProps> = ({ candidates, onInspect }) => {
  if (!candidates || candidates.length === 0) return null;
  return (
    <div className="near-miss-card" style={{ marginTop: 14 }} aria-label="相近候选牌号诊断">
      <div className="section-head" style={{ marginBottom: 8 }}>
        <div className="section-title">
          <span className="dot dot-warn" aria-hidden="true" />
          <span>相近候选诊断（Near-Miss · 放宽参考）</span>
        </div>
        <span className="section-note">
          未满足全部硬门控条件，以下为最接近目标的库内牌号与逐项差距
        </span>
      </div>
      <div className="table-frame">
        <table>
          <thead>
            <tr>
              <th>候选牌号 / 家族</th>
              <th className="num">条件命中率</th>
              <th>逐项差距明细</th>
              <th className="num">溯源 / 探索</th>
            </tr>
          </thead>
          <tbody>
            {candidates.map((cand, idx) => {
              const gradeName = cand.canonical_grade || cand.grade_id || `候选 #${idx + 1}`;
              const matched = cand.satisfied_count ?? cand.matched_count ?? 0;
              const total = cand.total_predicates ?? (cand.gaps?.length ?? cand.predicate_gaps?.length ?? 0);
              const structuredGaps = Array.isArray(cand.gaps) ? cand.gaps : [];
              const textGaps = Array.isArray(cand.predicate_gaps) ? cand.predicate_gaps : [];
              return (
                <tr key={cand.grade_id || `${gradeName}-${idx}`}>
                  <td>
                    <div style={{ fontWeight: 600 }}>{gradeName}</div>
                    <div className="section-note">
                      {cand.polymer_family || "—"}
                      {cand.manufacturer ? ` · ${cand.manufacturer}` : ""}
                    </div>
                  </td>
                  <td className="num mono" style={{ whiteSpace: "nowrap" }}>
                    <span className="pill pill-warn">
                      {matched} / {total || "?"}
                    </span>
                  </td>
                  <td>
                    <div className="cond-line">
                      {matched > 0 && structuredGaps.length === 0 ? (
                        <span className="pill pill-ok">
                          <span className="dot dot-ok" aria-hidden="true" />
                          <span>已满足 {matched} 项条件</span>
                        </span>
                      ) : null}
                      {structuredGaps.map((g, gIdx) => (
                        <span
                          key={`${g.property_name_std}-${gIdx}`}
                          className={`pill ${g.met ? "pill-ok" : "pill-warn"}`}
                          title={g.note}
                        >
                          <span
                            className={`dot ${g.met ? "dot-ok" : "dot-warn"}`}
                            aria-hidden="true"
                          />
                          <span>
                            {formatPropertyLabel(g.property_name_std)}
                            {g.actual_display ? `: ${g.actual_display}` : ""}
                            {g.target_display ? ` vs ${g.target_display}` : ""}
                            {typeof g.delta_pct === "number"
                              ? ` (${g.delta_pct > 0 ? "+" : ""}${g.delta_pct.toFixed(1)}%)`
                              : ""}
                          </span>
                        </span>
                      ))}
                      {textGaps.map((gapText, gIdx) => (
                        <span
                          key={`gap-${gIdx}`}
                          className="pill pill-warn"
                          title={gapText}
                        >
                          <span className="dot dot-warn" aria-hidden="true" />
                          <span>{gapText}</span>
                        </span>
                      ))}
                    </div>
                  </td>
                  <td className="num" style={{ whiteSpace: "nowrap" }}>
                    {cand.block_id ? (
                      <button
                        type="button"
                        className="link-action"
                        onClick={() =>
                          onInspect({
                            blockId: cand.block_id!,
                            titleHint: gradeName,
                          })
                        }
                      >
                        溯源 ↗
                      </button>
                    ) : cand.canonical_grade ? (
                      <Link
                        to={`/explorer?grade=${encodeURIComponent(cand.canonical_grade)}`}
                        className="link-action"
                      >
                        去筛选 →
                      </Link>
                    ) : (
                      <span className="section-note">—</span>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
};

export const QaStudioPage: React.FC = () => {
  const {
    scope,
    qaDraft,
    updateQaDraft,
    qaRunning,
    qaRunningVerifyAnswer,
    qaElapsedSec,
    qaStage,
    qaStagesSeen,
    qaStreamStructured,
    qaStreamHighlights,
    qaStreamText,
    qaStreamNotice,
    qaConversationTurns,
    qaHighlights,
    qaError,
    qaResult,
    qaResultVerifyAnswer,
    qaRequestId,
    qaElapsedMs,
    activeHistoryId,
    qaViewingHistory,
    qaFocusNonce,
    submitQa,
    cancelQa,
    startNewQa,
    consumeQaFocus,
    clearQaError,
    openEvidence,
    openCredentialModal,
  } = usePortal();

  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const [advOpen, setAdvOpen] = useState(false);
  const [reqCopied, setReqCopied] = useState(false);
  const [copyFallback, setCopyFallback] = useState(false);
  const [topKInput, setTopKInput] = useState<string>(String(qaDraft.topK));
  const [fbSelected, setFbSelected] = useState<FeedbackRating | null>(null);
  const [fbCategory, setFbCategory] = useState<string>("numeric_error");
  const [fbNote, setFbNote] = useState<string>("");
  const [fbSubmitting, setFbSubmitting] = useState(false);
  const [fbSubmittedRating, setFbSubmittedRating] = useState<FeedbackRating | null>(null);
  const [fbStatusMsg, setFbStatusMsg] = useState<{ tone: "ok" | "warn"; text: string } | null>(null);
  const fbAbortRef = useRef<AbortController | null>(null);
  const fbEpochRef = useRef(0);

  useEffect(() => {
    setTopKInput(String(qaDraft.topK));
  }, [qaDraft.topK]);

  useEffect(() => {
    fbEpochRef.current += 1;
    fbAbortRef.current?.abort();
    fbAbortRef.current = null;
    setFbSelected(null);
    setFbCategory("numeric_error");
    setFbNote("");
    setFbSubmitting(false);
    setFbSubmittedRating(null);
    setFbStatusMsg(null);
  }, [qaResult, qaRequestId, scope]);

  useEffect(() => {
    return () => {
      fbEpochRef.current += 1;
      fbAbortRef.current?.abort();
      fbAbortRef.current = null;
    };
  }, []);

  const submitAnswerFeedback = async (rating: FeedbackRating, withDetails: boolean) => {
    if (!qaResult || fbSubmitting) return;
    fbAbortRef.current?.abort();
    const ctrl = new AbortController();
    fbAbortRef.current = ctrl;
    const epoch = ++fbEpochRef.current;

    setFbSubmitting(true);
    setFbStatusMsg(null);
    const excerpt = (
      qaResult.answer_text ||
      qaResult.mechanism_answer_text ||
      qaResult.structured_answer_text ||
      ""
    ).slice(0, 400);
    try {
      await apiClient.postFeedback(
        {
          query: qaResult.query,
          rating,
          caller_scope_filter: scope,
          request_id: qaRequestId,
          resolved_query: qaResult.resolved_query ?? null,
          route_mode: qaResult.route.mode,
          category: withDetails ? fbCategory : null,
          note: withDetails && fbNote.trim() ? fbNote.trim() : null,
          answer_excerpt: excerpt || null,
          citations: qaResult.citations.slice(0, 10),
        },
        ctrl.signal,
      );
      if (epoch !== fbEpochRef.current || ctrl.signal.aborted) return;
      setFbSubmittedRating(rating);
      setFbSelected(rating);
      setFbStatusMsg({ tone: "ok", text: "感谢反馈，已记录至当前作用域反馈日志。" });
    } catch (err) {
      if (epoch !== fbEpochRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      if (err instanceof ApiClientError && err.structured.status === 409) {
        setFbStatusMsg({
          tone: "warn",
          text: "当前处于冻结的 v1 只读基线环境，反馈未写入数据库（只读保护已生效）。",
        });
      } else if (err instanceof ApiClientError) {
        setFbStatusMsg({
          tone: "warn",
          text: `反馈暂未提交：${err.structured.reason}`,
        });
      } else {
        setFbStatusMsg({
          tone: "warn",
          text: "反馈提交失败，请检查网络连接后重试。",
        });
      }
    } finally {
      if (epoch === fbEpochRef.current && !ctrl.signal.aborted) {
        setFbSubmitting(false);
      }
    }
  };

  useEffect(() => {
    if (qaFocusNonce > 0) {
      textareaRef.current?.focus();
      consumeQaFocus();
    }
  }, [qaFocusNonce, consumeQaFocus]);

  const commitTopK = (): number => {
    const val = Number.parseInt(topKInput, 10);
    const clamped = Number.isNaN(val) ? 5 : Math.max(1, Math.min(50, Math.round(val)));
    setTopKInput(String(clamped));
    if (clamped !== qaDraft.topK) {
      updateQaDraft({ topK: clamped });
    }
    return clamped;
  };

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
      e.preventDefault();
      void submitQa(undefined, commitTopK());
    }
  };

  const handleCopyReqId = async () => {
    if (!qaRequestId) return;
    const ok = await copyToClipboard(qaRequestId);
    if (ok) {
      setReqCopied(true);
      setCopyFallback(false);
      window.setTimeout(() => setReqCopied(false), 1800);
    } else {
      setCopyFallback(true);
    }
  };

  const { ordered: dedupedCitations, indexMap: citationIndexMap } = useMemo(() => {
    if (!qaResult?.citations || qaResult.citations.length === 0) {
      return { ordered: [] as DedupedCitation[], indexMap: new Map<string, number>() };
    }
    const isModeCFallbackStructured =
      normalizeRouteMode(qaResult.route.mode) === "C" &&
      (qaResult.query_response?.gated_structured_facts?.rows?.length ?? 0) === 0 &&
      Boolean(qaResult.structured_answer_text?.trim());
    const scanOrder = isModeCFallbackStructured
      ? [
          qaResult.structured_answer_text,
          qaResult.mechanism_answer_text,
          qaResult.answer_text,
        ]
      : [
          qaResult.mechanism_answer_text,
          qaResult.answer_text,
          qaResult.structured_answer_text,
        ];
    return buildOrderedCitations(qaResult.citations, scanOrder);
  }, [qaResult]);

  const cleanedRawEchoLines = useMemo(() => {
    if (!qaResult?.structured_answer_text?.trim()) return [];
    return cleanStructuredRawEchoLines(qaResult.structured_answer_text);
  }, [qaResult]);

  const normalizedMode = qaResult ? normalizeRouteMode(qaResult.route.mode) : null;
  const routeInfo = qaResult ? formatRouteMode(qaResult.route.mode) : null;
  const gated = qaResult?.query_response?.gated_structured_facts ?? null;
  const gatedRows = useMemo(() => dedupeGatedFacts(gated?.rows ?? []), [gated]);
  const multiConditionDiffs = useMemo(
    () => analyzeMultiConditionDiffs({ buckets: gated?.buckets, facts: gatedRows }),
    [gated, gatedRows],
  );
  const hasStructuredText = Boolean(qaResult?.structured_answer_text?.trim());
  const hasMechanismText = Boolean(qaResult?.mechanism_answer_text?.trim());
  const unverifiedCitations = dedupedCitations.filter((c) => !c.verified);
  const isModeC = normalizedMode === "C";
  const isModeCSingleSide =
    Boolean(qaResult && !qaResult.abstained && isModeC) &&
    ((gatedRows.length > 0 || hasStructuredText) !== hasMechanismText);
  const hasPartialResult = Boolean(
    qaResult && !qaResult.abstained && (isModeCSingleSide || unverifiedCitations.length > 0),
  );

  const hasSingleSideWarning = Boolean(
    qaResult?.warnings.some((w) => w === "no_grounded_literature_mechanism"),
  );

  const warningList = (() => {
    if (!qaResult) return [];
    const list = qaResult.warnings
      .filter((w) => w !== "multi_condition_bucket_warning")
      .map((w) => ownLookup(WARNING_LABELS, w) ?? w);
    const hasMultiCondFlag =
      Boolean(gated?.multi_condition_bucket_warning) ||
      qaResult.warnings.includes("multi_condition_bucket_warning") ||
      multiConditionDiffs.length > 0;
    if (isModeCSingleSide && !hasSingleSideWarning) {
      list.push("部分结果提示：Mode C 混合路由仅命中单侧证据，另一侧未返回有效内容。");
    }
    if (gated?.cross_document_synthesis_warning) {
      list.push("跨文档拼接提示：当前多指标交集来自同一牌号的不同文档，请结合测试条件核对。");
    }
    if (hasMultiCondFlag) {
      list.push(formatMultiConditionWarning(multiConditionDiffs));
    }
    if (gated?.multi_source_values) {
      list.push("同桶多源值提示：同一条件桶内存在多个来源记录，请点击“溯源”逐一核对。");
    }
    if (qaResultVerifyAnswer === false && !qaResult.abstained && normalizedMode !== "A") {
      list.push("快速模式提示：本次提问关闭了二阶段事实核验，文献引用建议人工点开原文确认。");
    }
    return Array.from(new Set(list));
  })();

  const shellModifier = qaResult
    ? qaResult.abstained
      ? "answer-shell-abstain"
      : routeInfo?.tone === "ok"
        ? "answer-shell-a"
        : routeInfo?.tone === "ref"
          ? "answer-shell-b"
          : "answer-shell-c"
    : "";

  const liveStreamStructuredRows = useMemo(
    () => dedupeGatedFacts(qaStreamStructured?.gated_structured_facts?.rows ?? []),
    [qaStreamStructured],
  );
  const liveMultiConditionDiffs = useMemo(
    () =>
      analyzeMultiConditionDiffs({
        buckets: qaStreamStructured?.gated_structured_facts?.buckets,
        facts: liveStreamStructuredRows,
      }),
    [qaStreamStructured, liveStreamStructuredRows],
  );
  const liveHasMultiCondWarning = Boolean(
    qaStreamStructured?.gated_structured_facts?.multi_condition_bucket_warning ||
      liveMultiConditionDiffs.length > 0,
  );
  const liveStreamStructuredText = qaStreamStructured?.structured_answer_text?.trim() ?? "";
  const liveStreamRouteInfo = qaStreamStructured
    ? formatRouteMode(qaStreamStructured.route.mode)
    : null;
  const liveStreamCitations = useMemo<AnswerCitationPayload[]>(() => {
    const merged: AnswerCitationPayload[] = [...(qaStreamStructured?.citations ?? [])];
    const seen = new Set(
      merged.map((c) => makeCitationKey(c.doc_id, c.block_id, c.page_no)),
    );
    for (const h of qaStreamHighlights) {
      const key = makeCitationKey(h.doc_id, h.block_id, h.page_no);
      if (seen.has(key)) continue;
      seen.add(key);
      merged.push({
        doc_id: h.doc_id,
        block_id: h.block_id,
        page_no: h.page_no,
        evidence_role: h.evidence_role,
        verified: false,
        file_name: h.file_name || null,
      });
    }
    return merged;
  }, [qaStreamStructured, qaStreamHighlights]);
  const liveStreamCitationIndexMap = useMemo(() => {
    return buildOrderedCitations(liveStreamCitations, [
      qaStreamText,
      liveStreamStructuredText,
    ]).indexMap;
  }, [liveStreamCitations, qaStreamText, liveStreamStructuredText]);
  const liveVerifyBadgeText = qaRunningVerifyAnswer
    ? qaStage?.stage === "verifying"
      ? "正在执行二阶段逐句事实核验…"
      : "机理草稿生成中 · 待二阶段事实核验"
    : "快速模式生成中 · 未启用二阶段核验";
  const finalVerificationBadge =
    qaResult && !qaResult.abstained && normalizedMode !== "A"
      ? resolveVerificationBadge(
          qaResult.verification_status,
          qaResult.verification_patch_count,
          qaResultVerifyAnswer,
        )
      : null;

  return (
    <main className="canvas-editorial" aria-label="智能问答">
      <div className="page-lead page-lead-split">
        <div className="page-lead-copy">
          <div className="lead-kicker mono">
            <span className="dot dot-hybrid" aria-hidden="true" />
            <span>POLYMER INTELLIGENCE WORKBENCH // MODE A·B·C</span>
          </div>
          <h2 className="page-h1">高分子材料知识库问答</h2>
          <p className="page-desc">
            结构化物性由 PostgreSQL 硬门控严格放行；机理与文献综合标注可信边界并支持单元格级溯源。
          </p>
        </div>
        {!qaRunning &&
        (qaResult !== null ||
          qaError !== null ||
          activeHistoryId !== null ||
          qaConversationTurns.length > 0) ? (
          <div className="page-lead-actions">
            <button
              type="button"
              className="qa-new-btn"
              title="开启新的空白检索窗口"
              onClick={startNewQa}
              aria-label="新建检索窗口"
            >
              <span className="qa-new-btn-icon" aria-hidden="true">
                <IconCompose size={12} />
              </span>
              <span>新建检索</span>
            </button>
          </div>
        ) : null}
      </div>

      {qaConversationTurns.length > 0 ? (
        <div
          style={{
            display: "flex",
            alignItems: "center",
            justifyContent: "space-between",
            gap: 8,
            flexWrap: "wrap",
            marginBottom: 10,
          }}
          role="status"
        >
          <span className="pill pill-subtle">
            <span className="dot dot-hybrid" aria-hidden="true" />
            <span>
              连续对话 · 第 {qaConversationTurns.length} 轮（点「新建检索」清空上下文）
            </span>
          </span>
        </div>
      ) : null}

      <form
        className="composer"
        onSubmit={(e) => {
          e.preventDefault();
          void submitQa(undefined, commitTopK());
        }}
      >
        <textarea
          ref={textareaRef}
          id="qa-query-input"
          className="composer-textarea"
          aria-label="输入材料问题"
          placeholder="输入牌号、多物性筛选条件或加工/增强机理问题（Ctrl/Cmd + Enter 发送）…"
          value={qaDraft.query}
          onChange={(e) => updateQaDraft({ query: e.target.value })}
          onKeyDown={handleKeyDown}
        />
        <div className="composer-bar">
          <div className="composer-controls">
            <label className="switch-inline">
              <input
                type="checkbox"
                checked={qaDraft.verifyAnswer}
                onChange={(e) => updateQaDraft({ verifyAnswer: e.target.checked })}
              />
              <span>二阶段事实核验</span>
            </label>
            {!qaDraft.verifyAnswer ? (
              <span className="pill pill-warn">
                <span className="dot dot-warn" aria-hidden="true" />
                <span>快速模式</span>
              </span>
            ) : null}
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              aria-expanded={advOpen}
              onClick={() => setAdvOpen((v) => !v)}
            >
              高级参数 {advOpen ? "▴" : "▾"}
            </button>
          </div>

          <div className="composer-submit-group">
            {!qaRunning && qaDraft.query.length > 0 ? (
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => updateQaDraft({ query: "" })}
              >
                清空
              </button>
            ) : null}
            <span className="kbd-hint mono">Ctrl+Enter</span>
            <button type="submit" className="btn btn-primary btn-sm" disabled={qaRunning}>
              {qaRunning ? "检索中…" : "发送检索 ↵"}
            </button>
          </div>
        </div>

        {advOpen ? (
          <div className="composer-adv">
            <label className="switch-inline">
              实验配置
              <select
                className="select select-sm mono"
                value={qaDraft.experimentId}
                onChange={(e) =>
                  updateQaDraft({ experimentId: e.target.value as typeof qaDraft.experimentId })
                }
              >
                {EXPERIMENT_IDS.map((exp) => (
                  <option key={exp.value} value={exp.value}>
                    {exp.label}
                  </option>
                ))}
              </select>
            </label>

            <label className="switch-inline">
              Top-K
              <input
                type="number"
                className="input input-sm mono"
                style={{ width: 64 }}
                min={1}
                max={50}
                value={topKInput}
                onChange={(e) => {
                  const raw = e.target.value;
                  setTopKInput(raw);
                  const val = Number.parseInt(raw, 10);
                  if (!Number.isNaN(val) && val >= 1 && val <= 50) {
                    updateQaDraft({ topK: val });
                  }
                }}
                onBlur={() => {
                  commitTopK();
                }}
              />
            </label>

            <label className="switch-inline">
              <input
                type="checkbox"
                checked={qaDraft.allowCrossDocJoin}
                onChange={(e) => updateQaDraft({ allowCrossDocJoin: e.target.checked })}
              />
              <span>允许跨文档拼接</span>
            </label>
          </div>
        ) : null}
      </form>

      <div className="prompt-chips" aria-label="示例问题">
        {QA_EXAMPLES.map((ex) => (
          <button
            key={ex.label}
            type="button"
            className="prompt-chip"
            title={ex.query}
            onClick={() => updateQaDraft({ query: ex.query })}
          >
            {ex.label}
          </button>
        ))}
      </div>

      {qaRunning ? (
        <>
          <div className="callout callout-accent" role="status" aria-live="polite">
            <div className="callout-head">
              <div className="callout-title">
                <span className="pulse-ring" aria-hidden="true" />
                <span>{qaStage ? qaStage.label : "知识库正在检索与生成回答"}</span>
                <span className="pill pill-subtle mono">已等待 {qaElapsedSec} s</span>
              </div>
              <button type="button" className="btn btn-sm btn-danger" onClick={cancelQa}>
                <IconX size={13} />
                <span>停止等待</span>
              </button>
            </div>
            {qaStage ? (
              <div className="stage-rail" aria-label="实时处理阶段">
                {SSE_STAGES.filter((s) => qaRunningVerifyAnswer || s.key !== "verifying").map((s) => {
                  const isActive = qaStage.stage === s.key;
                  const isDone = !isActive && qaStagesSeen.includes(s.key);
                  return (
                    <div
                      key={s.key}
                      className={`stage-step${isActive ? " is-active" : ""}${isDone ? " is-done" : ""}`}
                      aria-current={isActive ? "step" : undefined}
                    >
                      <span
                        className={`dot ${isActive ? "dot-hybrid" : isDone ? "dot-ok" : "dot-muted"}`}
                        aria-hidden="true"
                      />
                      <span>{s.label}</span>
                    </div>
                  );
                })}
              </div>
            ) : (
              <div className="callout-body">
                正在执行检索与合成，等待服务端阶段流更新；点击“停止等待”将立即向网关发送中断信号并释放并发槽位。
              </div>
            )}
          </div>

          {qaStreamNotice ? (
            <div
              className={`callout ${qaStreamNotice.kind === "abstained" ? "callout-warn" : "callout-accent"}`}
              role="status"
              aria-live="polite"
            >
              <div className="callout-title">
                <span
                  className={`dot ${qaStreamNotice.kind === "abstained" ? "dot-warn" : "dot-hybrid"}`}
                  aria-hidden="true"
                />
                <span>{qaStreamNotice.message}</span>
              </div>
            </div>
          ) : null}

          {qaStreamStructured ? (
            <section
              className="answer-shell answer-shell-a stream-preview-shell"
              aria-label="硬门控先出结果"
            >
              <div className="stream-preview-head">
                <div className="section-title">
                  <span className="dot dot-ok" aria-hidden="true" />
                  <span>
                    硬门控已放行数值（Mode A）
                    {Number.isFinite(qaStreamStructured.elapsed_ms) ? (
                      <>
                        {" "}
                        · 已先出{" "}
                        <span className="mono">{Math.round(qaStreamStructured.elapsed_ms)} ms</span>
                      </>
                    ) : null}
                  </span>
                </div>
                <div className="stream-preview-badges">
                  {liveStreamRouteInfo ? (
                    <span className={`pill pill-${liveStreamRouteInfo.tone}`}>
                      <span className={`dot dot-${liveStreamRouteInfo.tone}`} aria-hidden="true" />
                      <span>{liveStreamRouteInfo.label}</span>
                    </span>
                  ) : null}
                  <span className="section-note">来自 PostgreSQL 硬门控放行视图</span>
                </div>
              </div>

              {liveHasMultiCondWarning ? (
                <div className="warnings-strip" role="status" style={{ marginBottom: 12 }}>
                  <div className="warning-item">
                    <IconAlert size={14} />
                    <span>{formatMultiConditionWarning(liveMultiConditionDiffs)}</span>
                  </div>
                </div>
              ) : null}

              {liveStreamStructuredRows.length > 0 ? (
                <PropertyFactTable
                  facts={liveStreamStructuredRows}
                  buckets={qaStreamStructured?.gated_structured_facts?.buckets}
                  paretoGradeIds={qaStreamStructured?.gated_structured_facts?.pareto_grade_ids}
                  onInspect={openEvidence}
                  sortable
                />
              ) : liveStreamStructuredText ? (
                renderSafeMarkdown(liveStreamStructuredText, {
                  citations: qaStreamStructured.citations,
                  citationIndexMap: liveStreamCitationIndexMap,
                  onOpenEvidence: openEvidence,
                })
              ) : (
                <div className="section-note">当前未命中可放行的结构化数值行，等待文献检索返回。</div>
              )}
            </section>
          ) : null}

          {qaStreamHighlights.length > 0 ? (
            <EvidenceHighlightsStrip highlights={qaStreamHighlights} onInspect={openEvidence} />
          ) : null}

          {qaStreamText ? (
            <section
              className="answer-shell answer-shell-b stream-preview-shell"
              aria-label="机理草稿实时生成"
            >
              <div
                className={`stream-verify-banner${qaRunningVerifyAnswer ? "" : " is-fast"}`}
                role="status"
                aria-live="polite"
              >
                <div className="stream-preview-badges">
                  <span
                    className={`pill ${qaRunningVerifyAnswer ? "pill-warn" : "pill-subtle"}`}
                  >
                    <span
                      className={`dot ${qaRunningVerifyAnswer ? "dot-warn" : "dot-muted"}`}
                      aria-hidden="true"
                    />
                    <span>{liveVerifyBadgeText}</span>
                  </span>
                </div>
                <span className="stream-live-indicator">
                  {qaStage?.stage === "verifying" ? (
                    <span>逐句核验中…</span>
                  ) : (
                    <>
                      <span>实时输出中</span>
                      <span className="stream-live-cursor" aria-hidden="true" />
                    </>
                  )}
                </span>
              </div>
              <div className="stream-prose-wrap">
                {renderSafeMarkdown(qaStreamText, {
                  citations: liveStreamCitations,
                  citationIndexMap: liveStreamCitationIndexMap,
                  onOpenEvidence: openEvidence,
                })}
              </div>
            </section>
          ) : null}
        </>
      ) : null}

      {!qaRunning && qaError ? (
        <FourElementCallout
          error={qaError}
          compact={qaError.kind === "validation"}
          onRetry={() => void submitQa()}
          onOpenCredentials={openCredentialModal}
          onDismiss={clearQaError}
          retryLabel="重新提交本次查询"
        />
      ) : null}

      {!qaRunning && qaResult ? (
        <section className={`answer-shell ${shellModifier}`} aria-label="问答结果">
          <div className="answer-meta">
            <div className="answer-meta-left">
              {qaResult.abstained ? (
                <span className="pill pill-warn">
                  <span className="dot dot-warn" aria-hidden="true" />
                  <span>已完成 · 诚实拒答</span>
                </span>
              ) : (
                <span className={`pill pill-${routeInfo?.tone ?? "hybrid"}`}>
                  <span className={`dot dot-${routeInfo?.tone ?? "hybrid"}`} aria-hidden="true" />
                  <span>{routeInfo?.label}</span>
                </span>
              )}
              {hasPartialResult ? (
                <span className="pill pill-warn">
                  <span className="dot dot-warn" aria-hidden="true" />
                  <span>部分结果 · 需人工核对</span>
                </span>
              ) : null}
              {qaViewingHistory ? (
                <span className="pill pill-subtle">历史记录</span>
              ) : null}
              {qaElapsedMs !== null ? (
                <span className="section-note mono">{(qaElapsedMs / 1000).toFixed(2)} s</span>
              ) : null}
            </div>

            <div className="answer-meta-right">
              {qaRequestId ? (
                <button
                  type="button"
                  className="btn btn-sm btn-ghost mono"
                  onClick={() => void handleCopyReqId()}
                  title="复制请求编号"
                >
                  {reqCopied ? <IconCheck size={12} /> : <IconCopy size={12} />}
                  <span>{reqCopied ? "已复制 ID" : `ID: ${qaRequestId}`}</span>
                </button>
              ) : null}
            </div>
          </div>

          {copyFallback && qaRequestId ? (
            <div className="copy-fallback-hint">
              浏览器禁止自动复制，请手动选中请求编号：<span className="mono">{qaRequestId}</span>
            </div>
          ) : null}

          {qaResult.resolved_query && qaResult.resolved_query.trim() !== qaResult.query.trim() ? (
            <div className="callout callout-accent" style={{ marginTop: 10, marginBottom: 10 }} role="status">
              <div className="callout-title">
                <span className="dot dot-hybrid" aria-hidden="true" />
                <span>系统已结合上文补全为：{qaResult.resolved_query}</span>
              </div>
            </div>
          ) : null}

          {qaStreamNotice ? (
            <div
              className={`callout ${qaStreamNotice.kind === "abstained" ? "callout-warn" : "callout-accent"}`}
              style={{ marginTop: 10, marginBottom: 10 }}
              role="status"
            >
              <div className="callout-title">
                <span
                  className={`dot ${qaStreamNotice.kind === "abstained" ? "dot-warn" : "dot-hybrid"}`}
                  aria-hidden="true"
                />
                <span>{qaStreamNotice.message}</span>
              </div>
            </div>
          ) : null}

          {qaResult.route.trigger_reasons.length > 0 ? (
            <div className="trigger-reasons" aria-label="路由触发原因">
              <span className="section-note">触发原因：</span>
              {qaResult.route.trigger_reasons.map((r) => (
                <span className="cond-tag" key={r} title={r}>
                  {TRIGGER_REASON_LABELS[r] ?? r}
                </span>
              ))}
            </div>
          ) : null}

          {warningList.length > 0 ? (
            <div className="warnings-strip" role="status">
              {warningList.map((w, idx) => (
                <div className="warning-item" key={idx}>
                  <IconAlert size={14} />
                  <span>{w}</span>
                </div>
              ))}
            </div>
          ) : null}

          {qaResult.abstained ? (
            <div className="answer-section">
              <div className="callout callout-warn" style={{ marginTop: 0 }}>
                <div className="callout-title">
                  <span className="dot dot-warn" aria-hidden="true" />
                  <span>当前证据边界内诚实拒答</span>
                </div>
                <div className="callout-body">
                  {qaResult.abstention_reason ? (
                    <div style={{ marginBottom: 8 }}>
                      原因：
                      <span className="cond-tag" title={qaResult.abstention_reason}>
                        {TRIGGER_REASON_LABELS[qaResult.abstention_reason] ?? qaResult.abstention_reason}
                      </span>
                    </div>
                  ) : null}
                  {qaResult.answer_text.trim().startsWith("ABSTAIN") ? (
                    <p>
                      当前知识库已收录资料中未找到满足该条件的充分证据，为避免无依据推断，系统未生成猜测性结论。
                      你可以放宽筛选条件、核对树脂族/牌号拼写，或前往「牌号与物性筛选」直接浏览已收录范围。
                    </p>
                  ) : (
                    renderSafeMarkdown(qaResult.answer_text, {
                      citations: qaResult.citations,
                      citationIndexMap,
                      onOpenEvidence: openEvidence,
                    })
                  )}
                </div>
                <div className="callout-actions" style={{ marginTop: 14 }}>
                  <Link to="/catalog" className="btn btn-sm">
                    查看已覆盖材料目录
                  </Link>
                  <Link to="/explorer" className="btn btn-sm btn-primary">
                    前往牌号与物性筛选
                  </Link>
                </div>
              </div>
              {gated?.near_miss_candidates && gated.near_miss_candidates.length > 0 ? (
                <NearMissSection
                  candidates={gated.near_miss_candidates}
                  onInspect={openEvidence}
                />
              ) : null}
            </div>
          ) : (
            <>
              {(normalizedMode === "A" || normalizedMode === "C") &&
              (gatedRows.length > 0 || hasStructuredText) ? (
                <div className="answer-section">
                  <div className="section-head">
                    <div className="section-title">
                      <span className="dot dot-ok" aria-hidden="true" />
                      <span>硬门控已放行数值（Mode A）</span>
                    </div>
                    <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                      {gatedRows.length > 0 ? (
                        <>
                          <button
                            type="button"
                            className="btn btn-sm btn-ghost"
                            onClick={() => downloadComparisonCsv(gatedRows, gated?.pareto_grade_ids)}
                          >
                            导出对比表 (CSV)
                          </button>
                          <button
                            type="button"
                            className="btn btn-sm btn-ghost"
                            onClick={() =>
                              downloadComparisonExcelXml(gatedRows, gated?.pareto_grade_ids)
                            }
                          >
                            导出 Excel
                          </button>
                        </>
                      ) : null}
                      <span className="section-note" title="v_searchable_properties">
                        来自 PostgreSQL 硬门控放行视图
                      </span>
                    </div>
                  </div>

                  {gatedRows.length > 0 ? (
                    <PropertyFactTable
                      facts={gatedRows}
                      buckets={gated?.buckets}
                      paretoGradeIds={gated?.pareto_grade_ids}
                      onInspect={openEvidence}
                      sortable
                    />
                  ) : null}

                  {gated?.near_miss_candidates && gated.near_miss_candidates.length > 0 ? (
                    <NearMissSection
                      candidates={gated.near_miss_candidates}
                      onInspect={openEvidence}
                    />
                  ) : null}

                  {gatedRows.length > 0 && hasStructuredText ? (
                    <details className="raw-echo-details">
                      <summary className="raw-echo-summary">
                        查看原始门控键值回显（调试/审计对照）
                      </summary>
                      <div className="raw-echo-body">
                        <div className="raw-echo-pre mono">
                          {cleanedRawEchoLines.map((line, idx) => (
                            <div className="raw-echo-line" key={idx}>
                              {renderSafeMarkdown(line, {
                                citations: qaResult.citations,
                                citationIndexMap,
                                onOpenEvidence: openEvidence,
                              })}
                            </div>
                          ))}
                        </div>
                      </div>
                    </details>
                  ) : null}

                  {gatedRows.length === 0 && hasStructuredText
                    ? renderSafeMarkdown(qaResult.structured_answer_text!, {
                        citations: qaResult.citations,
                        citationIndexMap,
                        onOpenEvidence: openEvidence,
                      })
                    : null}
                </div>
              ) : null}

              {(normalizedMode === "B" || normalizedMode === "C") &&
              hasMechanismText ? (
                <div className="answer-section">
                  <div className="section-head">
                    <div className="section-title">
                      <span className="dot dot-ref" aria-hidden="true" />
                      <span>文献检索参考 · 段落数字未放行（Mode B）</span>
                      {finalVerificationBadge ? (
                        <span className={`pill ${finalVerificationBadge.pillClass}`}>
                          <span
                            className={`dot ${finalVerificationBadge.dotClass}`}
                            aria-hidden="true"
                          />
                          <span>{finalVerificationBadge.label}</span>
                        </span>
                      ) : null}
                    </div>
                    <span
                      className="section-note"
                      title="can_promote_numbers_as_verified_fact = false"
                    >
                      段落中的数字未经硬门控放行，仅作文献机理参考
                    </span>
                  </div>
                  {renderSafeMarkdown(qaResult.mechanism_answer_text!, {
                    citations: qaResult.citations,
                    citationIndexMap,
                    onOpenEvidence: openEvidence,
                  })}
                  {qaHighlights.length > 0 ? (
                    <EvidenceHighlightsStrip
                      highlights={qaHighlights}
                      onInspect={openEvidence}
                    />
                  ) : null}
                </div>
              ) : null}

              {!hasStructuredText && !hasMechanismText && qaResult.answer_text ? (
                <div className="answer-section">
                  <div className="section-head">
                    <div className="section-title">
                      <span className={`dot dot-${routeInfo?.tone ?? "ref"}`} aria-hidden="true" />
                      <span>
                        {normalizedMode === "A"
                          ? "硬门控回答正文"
                          : "文献检索参考 · 段落数字未放行"}
                      </span>
                      {finalVerificationBadge ? (
                        <span className={`pill ${finalVerificationBadge.pillClass}`}>
                          <span
                            className={`dot ${finalVerificationBadge.dotClass}`}
                            aria-hidden="true"
                          />
                          <span>{finalVerificationBadge.label}</span>
                        </span>
                      ) : null}
                    </div>
                  </div>
                  {renderSafeMarkdown(qaResult.answer_text, {
                    citations: qaResult.citations,
                    citationIndexMap,
                    onOpenEvidence: openEvidence,
                  })}
                  {normalizedMode !== "A" && qaHighlights.length > 0 ? (
                    <EvidenceHighlightsStrip
                      highlights={qaHighlights}
                      onInspect={openEvidence}
                    />
                  ) : null}
                </div>
              ) : null}

              {dedupedCitations.length > 0 ? (
                <div className="citations-tray">
                  <div className="section-micro">
                    参考文献与引用溯源（{dedupedCitations.length} 条
                    {unverifiedCitations.length > 0
                      ? ` · 其中 ${unverifiedCitations.length} 条未通过核验`
                      : ""}
                    ）
                  </div>
                  <ol className="ref-list">
                    {dedupedCitations.map((c) => {
                      const isVerifiedFact =
                        c.verified && isGatedCitationRole(c.evidence_role);
                      const toneClass = !c.verified
                        ? "is-unverified"
                        : isVerifiedFact
                          ? "is-gated"
                          : "is-lit";
                      const statusPillClass = !c.verified
                        ? "pill-warn"
                        : isVerifiedFact
                          ? "pill-ok"
                          : "pill-ref";
                      const dotClass = !c.verified
                        ? "dot-warn"
                        : isVerifiedFact
                          ? "dot-ok"
                          : "dot-ref";
                      const statusLabel = !c.verified
                        ? "未通过核验"
                        : isVerifiedFact
                          ? "硬门控放行"
                          : "原文出处已核对";
                      const fullTitle = c.file_name ?? c.doc_id;
                      return (
                        <li
                          key={makeCitationKey(c.doc_id, c.block_id, c.page_no)}
                          className="ref-item"
                        >
                          <button
                            type="button"
                            className={`ref-item-btn ${toneClass}`}
                            onClick={() =>
                              openEvidence({
                                blockId: c.block_id,
                                titleHint: fullTitle,
                              })
                            }
                          >
                            <span className={`ref-idx mono ${toneClass}`}>[{c.index}]</span>
                            <div className="ref-main">
                              <span className="ref-title" title={fullTitle}>
                                {fullTitle}
                              </span>
                              <span className="cond-tag mono">p.{c.page_no}</span>
                              {c.count > 1 ? (
                                <span className="cite-count mono">×{c.count}</span>
                              ) : null}
                            </div>
                            <div className="ref-meta">
                              <span className={`pill ${statusPillClass}`}>
                                <span className={`dot ${dotClass}`} aria-hidden="true" />
                                <span>{statusLabel}</span>
                              </span>
                              <span className="ref-action">溯源 ↗</span>
                            </div>
                          </button>
                        </li>
                      );
                    })}
                  </ol>
                </div>
              ) : null}
            </>
          )}

          <div
            className="feedback-bar"
            aria-label="回答质量反馈"
            style={{
              marginTop: 16,
              paddingTop: 12,
              borderTop: "1px solid var(--border-subtle)",
            }}
          >
            <div
              style={{
                display: "flex",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 8,
                flexWrap: "wrap",
              }}
            >
              <span className="section-note">本条回答是否有帮助？</span>
              <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                <button
                  type="button"
                  className={`btn btn-sm${fbSubmittedRating === "up" ? " btn-primary" : " btn-ghost"}`}
                  disabled={fbSubmitting}
                  aria-pressed={fbSelected === "up"}
                  onClick={() => void submitAnswerFeedback("up", false)}
                >
                  👍 有帮助
                </button>
                <button
                  type="button"
                  className={`btn btn-sm${fbSelected === "down" ? " btn-primary" : " btn-ghost"}`}
                  disabled={fbSubmitting}
                  aria-pressed={fbSelected === "down"}
                  onClick={() => {
                    setFbSelected("down");
                    setFbStatusMsg(null);
                  }}
                >
                  👎 不准确
                </button>
                <button
                  type="button"
                  className={`btn btn-sm${fbSelected === "flag" ? " btn-primary" : " btn-ghost"}`}
                  disabled={fbSubmitting}
                  aria-pressed={fbSelected === "flag"}
                  onClick={() => {
                    setFbSelected("flag");
                    setFbStatusMsg(null);
                  }}
                >
                  🚩 标注问题
                </button>
              </div>
            </div>

            {(fbSelected === "down" || fbSelected === "flag") && fbSubmittedRating !== fbSelected ? (
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: 8,
                  flexWrap: "wrap",
                  marginTop: 10,
                }}
              >
                <select
                  className="select select-sm"
                  aria-label="问题分类"
                  value={fbCategory}
                  onChange={(e) => setFbCategory(e.target.value)}
                >
                  {FEEDBACK_CATEGORIES.map((cat) => (
                    <option key={cat.value} value={cat.value}>
                      {cat.label}
                    </option>
                  ))}
                </select>
                <input
                  className="input input-sm"
                  style={{ flex: "1 1 200px" }}
                  aria-label="补充说明（可选）"
                  placeholder="可选：补充错误数值、缺失条件或期望来源…"
                  value={fbNote}
                  onChange={(e) => setFbNote(e.target.value)}
                />
                <button
                  type="button"
                  className="btn btn-sm btn-primary"
                  disabled={fbSubmitting}
                  onClick={() => void submitAnswerFeedback(fbSelected, true)}
                >
                  {fbSubmitting ? "提交中…" : "提交反馈"}
                </button>
              </div>
            ) : null}

            {fbStatusMsg ? (
              <div
                role="status"
                style={{ marginTop: 8, display: "flex", alignItems: "center", gap: 6 }}
              >
                <span className={`pill ${fbStatusMsg.tone === "ok" ? "pill-ok" : "pill-warn"}`}>
                  <span
                    className={`dot ${fbStatusMsg.tone === "ok" ? "dot-ok" : "dot-warn"}`}
                    aria-hidden="true"
                  />
                  <span>{fbStatusMsg.text}</span>
                </span>
              </div>
            ) : null}
          </div>
        </section>
      ) : null}
    </main>
  );
};
