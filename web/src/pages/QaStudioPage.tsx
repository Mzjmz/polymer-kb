import React, { useState } from "react";
import { Link } from "react-router-dom";
import { FourElementCallout } from "../components/FourElementCallout";
import { IconAlert, IconCheck, IconCopy, IconX } from "../components/Icons";
import { PropertyFactTable } from "../components/PropertyFactTable";
import { usePortal } from "../state/PortalContext";
import { EXPERIMENT_IDS, QA_EXAMPLES } from "../utils/constants";
import { copyToClipboard, formatRouteMode, normalizeRouteMode, shortenFileName } from "../utils/format";
import { renderSafeMarkdown } from "../utils/safeMarkdown";

export const QaStudioPage: React.FC = () => {
  const {
    qaDraft,
    updateQaDraft,
    qaRunning,
    qaElapsedSec,
    qaError,
    qaResult,
    qaResultVerifyAnswer,
    qaRequestId,
    qaElapsedMs,
    submitQa,
    cancelQa,
    clearQaError,
    openEvidence,
    openCredentialModal,
  } = usePortal();

  const [advOpen, setAdvOpen] = useState(false);
  const [reqCopied, setReqCopied] = useState(false);
  const [copyFallback, setCopyFallback] = useState(false);

  const handleKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
      e.preventDefault();
      void submitQa();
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

  const normalizedMode = qaResult ? normalizeRouteMode(qaResult.route.mode) : null;
  const routeInfo = qaResult ? formatRouteMode(qaResult.route.mode) : null;
  const gated = qaResult?.query_response?.gated_structured_facts ?? null;
  const gatedRows = gated?.rows ?? [];
  const hasStructuredText = Boolean(qaResult?.structured_answer_text?.trim());
  const hasMechanismText = Boolean(qaResult?.mechanism_answer_text?.trim());
  const unverifiedCitations = qaResult?.citations.filter((c) => !c.verified) ?? [];
  const isModeC = normalizedMode === "C";
  const isModeCSingleSide =
    Boolean(qaResult && !qaResult.abstained && isModeC) &&
    ((gatedRows.length > 0 || hasStructuredText) !== hasMechanismText);
  const hasPartialResult = Boolean(
    qaResult && !qaResult.abstained && (isModeCSingleSide || unverifiedCitations.length > 0),
  );

  const warningList = (() => {
    if (!qaResult) return [];
    const list = [...qaResult.warnings];
    if (gated?.cross_document_synthesis_warning) {
      list.push("跨文档拼接提示：当前多指标交集来自同一牌号的不同文档，请结合测试条件核对。");
    }
    if (gated?.multi_condition_bucket_warning) {
      list.push("多条件桶提示：结果涵盖不同干湿态/温度/标准桶，请勿直接混比不同条件下的数值。");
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

  return (
    <main className="canvas-editorial" aria-label="智能问答">
      <div className="page-lead">
        <div className="lead-kicker mono">
          <span className="dot dot-hybrid" aria-hidden="true" />
          <span>POLYMER INTELLIGENCE WORKBENCH // MODE A·B·C</span>
        </div>
        <h2 className="page-h1">高分子材料知识库问答</h2>
        <p className="page-desc">
          结构化物性由 PostgreSQL 硬门控严格放行；机理与文献综合标注可信边界并支持单元格级溯源。
        </p>
      </div>

      <form
        className="composer"
        onSubmit={(e) => {
          e.preventDefault();
          void submitQa();
        }}
      >
        <textarea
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
                value={qaDraft.topK}
                onChange={(e) => {
                  const val = Number.parseInt(e.target.value, 10);
                  updateQaDraft({ topK: Number.isNaN(val) ? 5 : val });
                }}
                onBlur={() => {
                  const clamped = Math.max(1, Math.min(50, Math.round(qaDraft.topK || 5)));
                  if (clamped !== qaDraft.topK) updateQaDraft({ topK: clamped });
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
        <div className="callout callout-accent" role="status" aria-live="polite">
          <div className="callout-head">
            <div className="callout-title">
              <span className="pulse-ring" aria-hidden="true" />
              <span>知识库正在检索与生成回答</span>
              <span className="pill pill-subtle mono">已等待 {qaElapsedSec} s</span>
            </div>
            <button type="button" className="btn btn-sm btn-danger" onClick={cancelQa}>
              <IconX size={13} />
              <span>停止等待</span>
            </button>
          </div>
          <div className="callout-body">
            当前为同步 HTTP 检索与合成请求（包含路由判断、检索重排与答案合成，复杂机理问题可能耗时
            10–30 秒）。不伪造阶段进度；若点击“停止等待”，仅中止前端等待，服务端状态将标记为未知。
          </div>
        </div>
      ) : null}

      {!qaRunning && qaError ? (
        <FourElementCallout
          error={qaError}
          onRetry={() => void submitQa()}
          onOpenCredentials={openCredentialModal}
          onDismiss={clearQaError}
          retryLabel="重新提交本次查询"
        />
      ) : null}

      {qaResult ? (
        <section className={`answer-shell ${shellModifier}`} aria-label="问答结果">
          <div className="answer-meta">
            <div className="answer-meta-left">
              {qaResult.abstained ? (
                <span className="pill pill-warn">
                  <span className="dot dot-warn" aria-hidden="true" />
                  <span>▲ 已完成 · 诚实拒答</span>
                </span>
              ) : (
                <span className={`pill pill-${routeInfo?.tone ?? "hybrid"}`}>
                  <span className={`dot dot-${routeInfo?.tone ?? "hybrid"}`} aria-hidden="true" />
                  <span>
                    {routeInfo?.glyph} {routeInfo?.label}
                  </span>
                </span>
              )}
              {hasPartialResult ? (
                <span className="pill pill-warn">
                  <span className="dot dot-warn" aria-hidden="true" />
                  <span>部分结果 · 需人工核对</span>
                </span>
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

          {qaResult.route.trigger_reasons.length > 0 ? (
            <div className="trigger-reasons" aria-label="路由触发原因">
              <span className="section-note">触发原因：</span>
              {qaResult.route.trigger_reasons.map((r) => (
                <span className="cond-tag mono" key={r}>
                  {r}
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
                  <span>未在当前证据边界内找到足够依据（诚实拒答 · HTTP 200）</span>
                </div>
                <div className="callout-body">
                  {qaResult.abstention_reason ? (
                    <div style={{ marginBottom: 8 }}>
                      原因码：<span className="cond-tag mono">{qaResult.abstention_reason}</span>
                    </div>
                  ) : null}
                  {renderSafeMarkdown(qaResult.answer_text, {
                    citations: qaResult.citations,
                    onOpenEvidence: openEvidence,
                  })}
                </div>
                <div className="callout-actions" style={{ marginTop: 14 }}>
                  <Link to="/catalog" className="btn btn-sm">
                    查看已覆盖材料目录
                  </Link>
                  <Link to="/explorer" className="btn btn-sm btn-primary">
                    切换至结构化筛选
                  </Link>
                </div>
              </div>
            </div>
          ) : (
            <>
              {(normalizedMode === "A" || normalizedMode === "C") &&
              (gatedRows.length > 0 || hasStructuredText) ? (
                <div className="answer-section">
                  <div className="section-head">
                    <div className="section-title">
                      <span className="dot dot-ok" aria-hidden="true" />
                      <span>■ 硬门控已放行数值（Mode A）</span>
                    </div>
                    <span className="section-note">来自 PostgreSQL v_searchable_properties</span>
                  </div>

                  {hasStructuredText
                    ? renderSafeMarkdown(qaResult.structured_answer_text!, {
                        citations: qaResult.citations,
                        onOpenEvidence: openEvidence,
                      })
                    : null}

                  {gatedRows.length > 0 ? (
                    <div style={{ marginTop: hasStructuredText ? 14 : 0 }}>
                      <PropertyFactTable facts={gatedRows} onInspect={openEvidence} />
                    </div>
                  ) : null}
                </div>
              ) : null}

              {(normalizedMode === "B" || normalizedMode === "C") &&
              hasMechanismText ? (
                <div className="answer-section">
                  <div className="section-head">
                    <div className="section-title">
                      <span className="dot dot-ref" aria-hidden="true" />
                      <span>◆ 文献检索参考 · 段落数字未审核（Mode B）</span>
                    </div>
                    <span className="section-note">
                      can_promote_numbers_as_verified_fact = false
                    </span>
                  </div>
                  {renderSafeMarkdown(qaResult.mechanism_answer_text!, {
                    citations: qaResult.citations,
                    onOpenEvidence: openEvidence,
                  })}
                </div>
              ) : null}

              {!hasStructuredText && !hasMechanismText && qaResult.answer_text ? (
                <div className="answer-section">
                  <div className="section-head">
                    <div className="section-title">
                      <span className={`dot dot-${routeInfo?.tone ?? "ref"}`} aria-hidden="true" />
                      <span>
                        {normalizedMode === "A"
                          ? "■ 硬门控回答正文"
                          : "◆ 文献检索参考 · 段落数字未审核"}
                      </span>
                    </div>
                  </div>
                  {renderSafeMarkdown(qaResult.answer_text, {
                    citations: qaResult.citations,
                    onOpenEvidence: openEvidence,
                  })}
                </div>
              ) : null}

              {isModeCSingleSide ? (
                <div className="warnings-strip" role="status">
                  <div className="warning-item">
                    <IconAlert size={14} />
                    <span>
                      部分结果提示：Mode C 混合路由仅命中单侧证据，另一侧未返回有效内容。
                    </span>
                  </div>
                </div>
              ) : null}

              {qaResult.citations.length > 0 ? (
                <div className="citations-tray">
                  <div className="section-micro">
                    引用来源清单（{qaResult.citations.length} 条
                    {unverifiedCitations.length > 0
                      ? ` · 其中 ${unverifiedCitations.length} 条未通过核验`
                      : ""}
                    ）
                  </div>
                  <div className="citations-list">
                    {qaResult.citations.map((c, idx) => (
                      <button
                        key={`${c.doc_id}-${c.block_id}-${c.evidence_role}-${idx}`}
                        type="button"
                        className={`cite-btn${c.verified ? "" : " cite-btn-unverified"}`}
                        onClick={() =>
                          openEvidence({
                            blockId: c.block_id,
                            titleHint: c.file_name ?? c.doc_id,
                          })
                        }
                      >
                        <span
                          className={`dot ${c.verified ? "dot-ok" : "dot-warn"}`}
                          aria-hidden="true"
                        />
                        <span>{c.file_name ? shortenFileName(c.file_name, 26) : shortenFileName(c.doc_id, 18)}</span>
                        <span className="cite-pg mono">p.{c.page_no}</span>
                        <span className="cite-pg">{c.verified ? "已核验" : "未核验"}</span>
                      </button>
                    ))}
                  </div>
                </div>
              ) : null}
            </>
          )}
        </section>
      ) : null}
    </main>
  );
};
