import React, { useCallback, useEffect, useRef, useState } from "react";
import { ApiClientError, apiClient } from "../api/client";
import type { DocumentRevisionsResponse, StructuredError } from "../api/types";
import { usePortal } from "../state/PortalContext";
import { formatDateTime, formatParseStatus, formatReviewStatus } from "../utils/format";
import { FourElementCallout } from "./FourElementCallout";
import { IconX } from "./Icons";

export const RevisionModal: React.FC = () => {
  const { revisionDocId, closeRevisionModal, scope, openCredentialModal, credentialModalOpen } =
    usePortal();
  const [loading, setLoading] = useState(false);
  const [data, setData] = useState<DocumentRevisionsResponse | null>(null);
  const [error, setError] = useState<StructuredError | null>(null);
  const closeRef = useRef<HTMLButtonElement | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const reqSeqRef = useRef(0);

  const load = useCallback(async () => {
    if (!revisionDocId) return;
    abortRef.current?.abort();
    const ctrl = new AbortController();
    abortRef.current = ctrl;
    const seq = ++reqSeqRef.current;

    setLoading(true);
    setError(null);
    try {
      const res = await apiClient.getDocumentRevisions(revisionDocId, scope, ctrl.signal);
      if (seq !== reqSeqRef.current || ctrl.signal.aborted) return;
      setData(res.data);
    } catch (err) {
      if (seq !== reqSeqRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      setData(null);
      if (err instanceof ApiClientError) {
        setError(err.structured);
      } else {
        setError({
          kind: "network",
          step: "版次链加载失败",
          reason: "无法连接网关读取文档版次记录",
          impact: "资产目录页面当前列表未受影响",
          nextStep: "请检查服务状态后重试。",
          retryable: true,
        });
      }
    } finally {
      if (seq === reqSeqRef.current && !ctrl.signal.aborted) {
        setLoading(false);
      }
    }
  }, [revisionDocId, scope]);

  useEffect(() => {
    if (!revisionDocId) {
      abortRef.current?.abort();
      abortRef.current = null;
      reqSeqRef.current += 1;
      setLoading(false);
      setData(null);
      setError(null);
      return;
    }
    void load();
    window.setTimeout(() => closeRef.current?.focus(), 0);
    return () => {
      abortRef.current?.abort();
      abortRef.current = null;
    };
  }, [revisionDocId, load]);

  useEffect(() => {
    if (!revisionDocId) return;
    const root = document.documentElement;
    const prevCount = Number.parseInt(root.dataset.modalLockCount || "0", 10) || 0;
    if (prevCount === 0) {
      root.dataset.modalPrevOverflow = document.body.style.overflow;
      document.body.style.overflow = "hidden";
    }
    root.dataset.modalLockCount = String(prevCount + 1);
    return () => {
      const current = Number.parseInt(root.dataset.modalLockCount || "0", 10) || 0;
      const next = Math.max(0, current - 1);
      if (next === 0) {
        document.body.style.overflow = root.dataset.modalPrevOverflow ?? "";
        delete root.dataset.modalLockCount;
        delete root.dataset.modalPrevOverflow;
      } else {
        root.dataset.modalLockCount = String(next);
      }
    };
  }, [revisionDocId]);

  useEffect(() => {
    if (!revisionDocId || credentialModalOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        closeRevisionModal();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [revisionDocId, credentialModalOpen, closeRevisionModal]);

  if (!revisionDocId) return null;

  return (
    <div
      className="modal-scrim"
      onClick={(e) => {
        if (e.target === e.currentTarget) closeRevisionModal();
      }}
    >
      <div
        className="modal-box modal-box-wide"
        role="dialog"
        aria-modal="true"
        aria-labelledby="rev-modal-title"
      >
        <div className="modal-head" style={{ marginBottom: 14 }}>
          <div>
            <div className="section-micro mono">GET /api/v1/documents/{revisionDocId}/revisions</div>
            <h2 className="modal-title" id="rev-modal-title" style={{ marginTop: 4 }}>
              文档版次审计链
            </h2>
          </div>
          <button
            ref={closeRef}
            type="button"
            className="btn btn-sm btn-ghost"
            onClick={closeRevisionModal}
            aria-label="关闭版次弹窗"
          >
            <IconX size={13} />
            <span>关闭 (Esc)</span>
          </button>
        </div>

        {loading ? (
          <div className="loading-box" role="status">
            <span className="pulse-ring" aria-hidden="true" />
            <span>正在加载版次记录…</span>
          </div>
        ) : null}

        {!loading && error ? (
          <FourElementCallout
            error={error}
            onRetry={() => void load()}
            onOpenCredentials={openCredentialModal}
          />
        ) : null}

        {!loading && !error && data ? (
          <>
            <div className="section-note mono" style={{ marginBottom: 10 }}>
              组键：{data.revision_group_key} · 共 {data.total_revisions} 个版次
            </div>
            <div className="table-frame">
              <table>
                <thead>
                  <tr>
                    <th>版次 / 状态</th>
                    <th title="doc_id">文档编号</th>
                    <th>解析状态</th>
                    <th className="num">活跃/总块</th>
                    <th>物性审核分布</th>
                    <th>入库时间</th>
                  </tr>
                </thead>
                <tbody>
                  {data.revisions.map((rev) => (
                    <tr key={rev.doc_id}>
                      <td>
                        <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                          <span className="mono" style={{ fontWeight: 600 }}>
                            {rev.doc_revision}
                          </span>
                          {rev.is_latest_revision ? (
                            <span className="pill pill-ok">最新</span>
                          ) : (
                            <span className="pill pill-subtle">历史</span>
                          )}
                        </div>
                      </td>
                      <td className="mono" style={{ fontSize: 12 }} title={rev.doc_id}>
                        {rev.doc_id}
                      </td>
                      <td title={rev.parse_status}>{formatParseStatus(rev.parse_status)}</td>
                      <td className="num mono">
                        {rev.active_block_count} / {rev.total_block_count}
                      </td>
                      <td>
                        <div className="cond-line">
                          {Object.entries(rev.property_status_counts).length > 0 ? (
                            Object.entries(rev.property_status_counts).map(([k, v]) => (
                              <span className="cond-tag" key={k} title={k}>
                                {formatReviewStatus(k)}: <span className="mono">{v}</span>
                              </span>
                            ))
                          ) : (
                            <span className="section-note">无记录</span>
                          )}
                        </div>
                      </td>
                      <td className="mono" style={{ fontSize: 12, whiteSpace: "nowrap" }}>
                        {formatDateTime(rev.created_at)}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </>
        ) : null}
      </div>
    </div>
  );
};
