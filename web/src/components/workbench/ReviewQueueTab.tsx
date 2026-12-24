import React, { useCallback, useEffect, useRef, useState } from "react";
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
import { formatDateTime, formatPropertyLabel, formatReviewStatus } from "../../utils/format";
import { FourElementCallout } from "../FourElementCallout";
import { IconCheck, IconRefresh } from "../Icons";

const PAGE_LIMIT = 20;

type ReviewStatusFilter = "open" | "resolved" | "dismissed";
type DecisionAction = ReviewDecisionRequest["action"];

interface ItemDecisionDraft {
  action: DecisionAction;
  raw_value_str: string;
  raw_unit: string;
  value_role: "typical" | "nominal" | "min" | "max" | "unspecified";
  condition_state: ConditionState;
  reviewer_note: string;
  supersede_existing: string;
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
  return {
    action: item.prop_id ? "approve" : "dismiss",
    raw_value_str: item.raw_value_str ?? "",
    raw_unit: item.raw_unit ?? "",
    value_role: validRoles.includes(role) ? role : "typical",
    condition_state: validConds.includes(cond) ? cond : "dry",
    reviewer_note: "",
    supersede_existing: "",
  };
}

export const ReviewQueueTab: React.FC = () => {
  const { scope, credVersion, openEvidence, openCredentialModal, refreshCatalogOverview } =
    usePortal();

  const [statusFilter, setStatusFilter] = useState<ReviewStatusFilter>("open");
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<StructuredError | null>(null);
  const [items, setItems] = useState<ReviewQueueItemPayload[]>([]);
  const [total, setTotal] = useState(0);

  const [drafts, setDrafts] = useState<Record<number, ItemDecisionDraft>>({});
  const [submittingId, setSubmittingId] = useState<number | null>(null);
  const [itemErrors, setItemErrors] = useState<Record<number, StructuredError>>({});
  const [lastOutcome, setLastOutcome] = useState<ReviewDecisionResponse | null>(null);

  const abortRef = useRef<AbortController | null>(null);
  const seqRef = useRef(0);

  const loadQueue = useCallback(async () => {
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    const seq = ++seqRef.current;

    setLoading(true);
    setError(null);
    void credVersion;
    try {
      const res = await apiClient.getReviewQueue(
        {
          caller_scope_filter: scope,
          status: statusFilter,
          limit: PAGE_LIMIT,
          offset,
        },
        ctrl.signal,
      );
      if (seq !== seqRef.current || ctrl.signal.aborted) return;
      setItems(res.data.items);
      setTotal(res.data.total);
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
      if (seq !== seqRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      setItems([]);
      setTotal(0);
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
      if (seq === seqRef.current && !ctrl.signal.aborted) {
        setLoading(false);
      }
    }
  }, [scope, credVersion, statusFilter, offset]);

  useEffect(() => {
    abortRef.current?.abort();
    setOffset(0);
    setItems([]);
    setTotal(0);
    setDrafts({});
    setError(null);
    setLastOutcome(null);
    setItemErrors({});
  }, [scope, credVersion]);

  useEffect(() => {
    void loadQueue();
    return () => {
      abortRef.current?.abort();
    };
  }, [loadQueue]);

  const updateDraft = (reviewId: number, item: ReviewQueueItemPayload, patch: Partial<ItemDecisionDraft>) => {
    setDrafts((prev) => ({
      ...prev,
      [reviewId]: { ...(prev[reviewId] ?? makeDefaultDraft(item)), ...patch },
    }));
  };

  const handleSubmitDecision = async (item: ReviewQueueItemPayload) => {
    if (submittingId !== null) return;
    const draft = drafts[item.review_id] ?? makeDefaultDraft(item);
    const supersedeIds = draft.supersede_existing
      .split(/[,，\s]+/)
      .map((s) => s.trim())
      .filter(Boolean);

    const body: ReviewDecisionRequest = {
      action: draft.action,
      caller_scope_filter: scope,
      reviewer_note: draft.reviewer_note.trim() || undefined,
      supersede_existing: supersedeIds.length > 0 ? supersedeIds : undefined,
      ...(draft.action === "edit_approve"
        ? {
            raw_value_str: draft.raw_value_str.trim() || null,
            raw_unit: draft.raw_unit.trim() || null,
            value_role: draft.value_role,
            condition_state: draft.condition_state,
          }
        : {}),
    };

    setSubmittingId(item.review_id);
    setItemErrors((prev) => {
      const next = { ...prev };
      delete next[item.review_id];
      return next;
    });

    try {
      const res = await apiClient.postReviewDecision(item.review_id, body);
      setLastOutcome(res.data);
      await loadQueue();
      void refreshCatalogOverview();
    } catch (err) {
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
      setSubmittingId(null);
    }
  };

  const startRange = total === 0 ? 0 : offset + 1;
  const endRange = Math.min(total, offset + PAGE_LIMIT);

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
              disabled={loading}
              onClick={() => void loadQueue()}
            >
              <IconRefresh size={12} />
              <span>刷新队列</span>
            </button>
          </div>
        </div>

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
          </div>
        ) : null}

        {!loading && !error && items.length > 0 ? (
          <div className="wb-review-list" style={{ marginTop: 14 }}>
            {items.map((item) => {
              const draft = drafts[item.review_id] ?? makeDefaultDraft(item);
              const itemErr = itemErrors[item.review_id];
              const isOpen = item.status === "open";
              const isBusy = submittingId === item.review_id;
              const roleLabel =
                (item.value_role && ownLookup(VALUE_ROLE_LABELS, item.value_role)) ||
                item.value_role ||
                "—";

              return (
                <article
                  key={item.review_id}
                  className="wb-review-card"
                  aria-label={`审核条目 #${item.review_id}`}
                >
                  <div className="wb-review-head">
                    <div className="wb-review-meta">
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
                      <span className="cond-tag mono">{item.reason_code}</span>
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
                        条件状态：{item.condition_state ?? "unspecified"}
                      </span>
                      <span className="cond-tag" title={item.doc_id}>
                        来源文档：{item.file_name ?? item.doc_id}
                      </span>
                      {item.created_at ? (
                        <span className="section-note mono">{formatDateTime(item.created_at)}</span>
                      ) : null}
                    </div>
                  </div>

                  {isOpen ? (
                    <div className="wb-review-decision">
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
                            <option value="approve">批准放行 (approve)</option>
                            <option value="edit_approve">修改并批准 (edit_approve)</option>
                            <option value="reject">驳回 (reject)</option>
                            <option value="dismiss">忽略关闭 (dismiss)</option>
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

                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          disabled={isBusy}
                          onClick={() => void handleSubmitDecision(item)}
                        >
                          {isBusy ? "提交中…" : "提交审核裁决"}
                        </button>
                      </div>

                      {draft.action === "edit_approve" ? (
                        <div className="wb-review-edit-grid">
                          <div className="form-inline-field">
                            <label htmlFor={`rv-val-${item.review_id}`}>修正数值 (raw_value_str)</label>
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
            <div style={{ display: "flex", gap: 6 }}>
              <button
                type="button"
                className="btn btn-sm"
                disabled={offset <= 0}
                onClick={() => setOffset((prev) => Math.max(0, prev - PAGE_LIMIT))}
              >
                上一页
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={offset + PAGE_LIMIT >= total}
                onClick={() => setOffset((prev) => prev + PAGE_LIMIT)}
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
