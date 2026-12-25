import React, { useCallback, useEffect, useRef, useState } from "react";
import { ApiClientError, apiClient } from "../../api/client";
import type {
  AnswerFeedbackItem,
  FeedbackRating,
  StructuredError,
} from "../../api/types";
import { usePortal } from "../../state/PortalContext";
import { formatDateTime } from "../../utils/format";
import { FourElementCallout } from "../FourElementCallout";
import { IconRefresh } from "../Icons";

const PAGE_LIMIT = 20;

type RatingFilter = "all" | FeedbackRating;

function formatRatingMeta(rating: FeedbackRating): {
  label: string;
  pillClass: string;
  dotClass: string;
} {
  switch (rating) {
    case "up":
      return { label: "赞", pillClass: "pill-ok", dotClass: "dot-ok" };
    case "down":
      return { label: "踩", pillClass: "pill-err", dotClass: "dot-err" };
    case "flag":
      return { label: "纠错", pillClass: "pill-warn", dotClass: "dot-warn" };
    default:
      return { label: rating, pillClass: "pill-subtle", dotClass: "dot-ref" };
  }
}

export const FeedbackAuditTab: React.FC = () => {
  const { scope, credVersion, openEvidence, openCredentialModal } = usePortal();

  const [ratingFilter, setRatingFilter] = useState<RatingFilter>("all");
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<StructuredError | null>(null);
  const [items, setItems] = useState<AnswerFeedbackItem[]>([]);
  const [total, setTotal] = useState(0);

  const abortRef = useRef<AbortController | null>(null);
  const seqRef = useRef(0);
  const prevScopeSigRef = useRef(`${scope}|${credVersion}`);

  const loadFeedback = useCallback(
    async (overrideOffset?: number) => {
      abortRef.current?.abort();
      const ctrl = new AbortController();
      abortRef.current = ctrl;
      const seq = ++seqRef.current;
      const targetOffset = overrideOffset ?? offset;

      setLoading(true);
      setError(null);
      void credVersion;
      try {
        const res = await apiClient.getFeedbackList(
          {
            caller_scope_filter: scope,
            rating: ratingFilter === "all" ? undefined : ratingFilter,
            limit: PAGE_LIMIT,
            offset: targetOffset,
          },
          ctrl.signal,
        );
        if (seq !== seqRef.current || ctrl.signal.aborted) return;
        setItems(res.data.items ?? []);
        setTotal(res.data.total ?? 0);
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
            step: "反馈审计列表加载失败",
            reason: "无法连接网关读取问答反馈记录",
            impact: "知识库底层数据未受影响",
            nextStep: "请检查服务状态后点击刷新。",
            retryable: true,
          });
        }
      } finally {
        if (seq === seqRef.current && !ctrl.signal.aborted) {
          setLoading(false);
        }
      }
    },
    [scope, credVersion, ratingFilter, offset],
  );

  useEffect(() => {
    const nextSig = `${scope}|${credVersion}`;
    const scopeChanged = prevScopeSigRef.current !== nextSig;
    if (scopeChanged) {
      prevScopeSigRef.current = nextSig;
      abortRef.current?.abort();
      setItems([]);
      setTotal(0);
      setError(null);
      if (offset !== 0) {
        setOffset(0);
        return () => {
          abortRef.current?.abort();
        };
      }
    }
    void loadFeedback(scopeChanged ? 0 : offset);
    return () => {
      abortRef.current?.abort();
    };
  }, [scope, credVersion, ratingFilter, offset, loadFeedback]);

  const startRange = total === 0 ? 0 : offset + 1;
  const endRange = Math.min(total, offset + PAGE_LIMIT);

  return (
    <section className="surface-panel" aria-label="问答反馈审计">
      <div className="section-head">
        <div className="section-title">
          <span className="dot dot-ref" aria-hidden="true" />
          <span>问答反馈审计</span>
          <span className="section-note mono">GET /api/v1/feedback</span>
        </div>
        <button
          type="button"
          className="btn btn-sm"
          disabled={loading}
          onClick={() => void loadFeedback()}
        >
          <IconRefresh size={13} />
          <span>刷新</span>
        </button>
      </div>

      <div className="wb-toolbar" style={{ marginBottom: 14 }}>
        <div className="filter-pill-group" role="group" aria-label="按反馈评价筛选">
          {(
            [
              { value: "all", label: "全部" },
              { value: "up", label: "赞" },
              { value: "down", label: "踩" },
              { value: "flag", label: "纠错" },
            ] as Array<{ value: RatingFilter; label: string }>
          ).map((opt) => (
            <button
              key={opt.value}
              type="button"
              className={`filter-pill${ratingFilter === opt.value ? " is-active" : ""}`}
              aria-pressed={ratingFilter === opt.value}
              onClick={() => {
                setRatingFilter(opt.value);
                setOffset(0);
              }}
            >
              {opt.label}
            </button>
          ))}
        </div>

        <div className="wb-telemetry-pills">
          <span className="cond-tag mono">scope: {scope}</span>
          <span className="pill pill-subtle mono">共 {total} 条反馈</span>
        </div>
      </div>

      {loading ? (
        <div className="loading-box" role="status">
          <span className="pulse-ring" aria-hidden="true" />
          <span>正在加载问答反馈审计记录…</span>
        </div>
      ) : null}

      {!loading && error ? (
        <FourElementCallout
          error={error}
          onRetry={() => void loadFeedback()}
          onOpenCredentials={openCredentialModal}
        />
      ) : null}

      {!loading && !error && items.length === 0 ? (
        <div className="empty-state" role="status">
          <div className="empty-state-title">当前筛选条件下暂无问答反馈</div>
          <div className="empty-state-desc">
            用户在首页问答流提交赞 / 踩 / 纠错反馈后，将实时汇总至此供专家审计与闭环改进。
          </div>
          {ratingFilter !== "all" ? (
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => {
                setRatingFilter("all");
                setOffset(0);
              }}
            >
              查看全部反馈
            </button>
          ) : null}
        </div>
      ) : null}

      {!loading && !error && items.length > 0 ? (
        <div className="wb-review-list">
          {items.map((item) => {
            const meta = formatRatingMeta(item.rating);
            const citations = Array.isArray(item.citations) ? item.citations : [];
            const showResolved =
              item.resolved_query &&
              item.resolved_query.trim() &&
              item.resolved_query.trim() !== item.query.trim();

            return (
              <article key={item.feedback_id} className="wb-review-card">
                <div className="wb-review-head">
                  <div className="wb-review-meta">
                    <span className={`pill ${meta.pillClass}`}>
                      <span className={`dot ${meta.dotClass}`} aria-hidden="true" />
                      <span>{meta.label}</span>
                    </span>
                    <span className="cond-tag mono">#{item.feedback_id}</span>
                    {item.route_mode ? (
                      <span className="cond-tag mono">Mode {item.route_mode}</span>
                    ) : null}
                    {item.category ? (
                      <span className="pill pill-subtle">{item.category}</span>
                    ) : null}
                    {item.request_id ? (
                      <span className="section-note mono">{item.request_id}</span>
                    ) : null}
                  </div>
                  <span className="section-note mono">{formatDateTime(item.created_at)}</span>
                </div>

                <div className="wb-review-body">
                  <div style={{ fontWeight: 600, fontSize: 14, color: "var(--ink-1)" }}>
                    {item.query}
                  </div>

                  {showResolved ? (
                    <div className="section-note" style={{ marginTop: 4 }}>
                      改写问句：<span className="mono">{item.resolved_query}</span>
                    </div>
                  ) : null}

                  {item.note ? (
                    <div
                      className="fb-note-box"
                      style={{ marginTop: 8 }}
                    >
                      <strong>反馈备注：</strong>
                      <span>{item.note}</span>
                    </div>
                  ) : null}

                  {citations.length > 0 ? (
                    <div className="cond-line" style={{ marginTop: 8 }}>
                      <span className="section-note">关联引用：</span>
                      {citations.map((cit, idx) => {
                        const blockId = typeof cit.block_id === "string" ? cit.block_id : "";
                        const fileName = typeof cit.file_name === "string" ? cit.file_name : "";
                        const docId = typeof cit.doc_id === "string" ? cit.doc_id : "";
                        const pageNo =
                          typeof cit.page_no === "number" ? ` p.${cit.page_no}` : "";
                        const label = `${fileName || docId || blockId || `引用 ${idx + 1}`}${pageNo}`;
                        if (blockId) {
                          return (
                            <button
                              key={`${blockId}-${idx}`}
                              type="button"
                              className="link-action cond-tag mono"
                              onClick={() => openEvidence({ blockId, titleHint: label })}
                            >
                              {label} ↗
                            </button>
                          );
                        }
                        return (
                          <span key={`cit-${idx}`} className="cond-tag mono">
                            {label}
                          </span>
                        );
                      })}
                    </div>
                  ) : null}

                  {item.answer_excerpt ? (
                    <details className="raw-echo-details" style={{ marginTop: 8 }}>
                      <summary className="raw-echo-summary">查看回答摘要 (answer_excerpt)</summary>
                      <div className="raw-echo-body">
                        <pre className="wb-excerpt-pre">{item.answer_excerpt}</pre>
                      </div>
                    </details>
                  ) : null}
                </div>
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
  );
};
