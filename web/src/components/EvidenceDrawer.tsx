import React, { useCallback, useEffect, useRef, useState } from "react";
import { ApiClientError, apiClient, makeEvidenceNotFoundError } from "../api/client";
import type { EvidenceSourceResponse, StructuredError } from "../api/types";
import { usePortal } from "../state/PortalContext";
import {
  formatConditionTags,
  formatFactValue,
  formatParseStatus,
  formatPropertyLabel,
  shortenFileName,
} from "../utils/format";
import { FourElementCallout } from "./FourElementCallout";
import { IconX } from "./Icons";

interface ParsedCell {
  text: string;
  footnoteMarkers: string[];
}

interface ParsedTableGrid {
  rows: ParsedCell[][];
  headerRowCount: number;
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function markerAppearsInCellText(text: string, core: string): boolean {
  const escaped = escapeRegExp(core);
  // Match boundary-delimited footnote notation like "1)", "(1)", "（1）", "1,2)", or "(1, 2)"
  // Never match arbitrary digits inside numbers like "190" or "23 °C" or "11)".
  const parenGroupRe = new RegExp(
    `(?:^|[\\s,;，；(（])${escaped}(?:[)）]|(?=[,;，；]\\s*[0-9a-zA-Z*†‡]+[)）]))`,
  );
  if (parenGroupRe.test(text)) return true;
  // Also catch a trailing bare footnote token separated by space after a closing unit/word
  // only when it is a non-digit symbol or parenthesized form; bare digits like "23 °C" won't match.
  const trailingGroupedListRe = new RegExp(
    `(?:[(（]|[\\s,;，；])(?:[0-9a-zA-Z*†‡]+\\s*[,;，；]\\s*)*${escaped}(?:\\s*[,;，；]\\s*[0-9a-zA-Z*†‡]+)*[)）]\\s*$`,
  );
  return trailingGroupedListRe.test(text);
}

function deduplicateMarkers(text: string, rawMarkers: string[]): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const raw of rawMarkers) {
    const trimmed = raw.trim();
    if (!trimmed) continue;
    // Expand comma-separated marker bundles like "1,2" so partial overlap is deduplicated accurately
    const subTokens = trimmed.includes(",") || trimmed.includes("，")
      ? trimmed.split(/[,，]/).map((s) => s.trim()).filter(Boolean)
      : [trimmed];
    for (const token of subTokens) {
      const core = token.replace(/[()（）]/g, "").trim();
      if (!core) continue;
      if (seen.has(core)) continue;
      if (markerAppearsInCellText(text, core)) continue;
      seen.add(core);
      out.push(token);
    }
  }
  return out;
}

function formatCellDisplayText(text: string): string {
  if (!text) return text;
  return text
    .replace(/\$\s*([A-Za-z0-9/·*.\-\s]+?)\s*\^\s*\{?\s*3\s*\}?\s*\$/g, "$1³")
    .replace(/\$\s*([A-Za-z0-9/·*.\-\s]+?)\s*\^\s*\{?\s*2\s*\}?\s*\$/g, "$1²")
    .replace(/\s*\$\s*\^\s*\{?\s*3\s*\}?\s*\$/g, "³")
    .replace(/\s*\$\s*\^\s*\{?\s*2\s*\}?\s*\$/g, "²")
    .replace(/\s*\$\s*\^\s*\{?\s*\\circ\s*\}?\s*\$/g, "°")
    .replace(/\bg\/cm\s*\^\s*\{?\s*3\s*\}?/g, "g/cm³")
    .replace(/\bkJ\/m\s*\^\s*\{?\s*2\s*\}?/g, "kJ/m²")
    .replace(/\bg\/cm3\b/g, "g/cm³")
    .replace(/\bkJ\/m2\b/g, "kJ/m²")
    .replace(/\bdegC\b/g, "°C")
    .replace(/\bOhm\*cm\b/g, "Ω·cm");
}

function parseCell(raw: unknown): ParsedCell {
  if (raw === null || raw === undefined) {
    return { text: "", footnoteMarkers: [] };
  }
  if (typeof raw === "object" && !Array.isArray(raw)) {
    const rec = raw as Record<string, unknown>;
    const textVal = rec.text ?? rec.value ?? rec.raw_text ?? "";
    const rawText = textVal === null || textVal === undefined ? "" : String(textVal);
    const text = formatCellDisplayText(rawText);
    const markers = Array.isArray(rec.footnote_markers)
      ? deduplicateMarkers(
          text,
          rec.footnote_markers
            .filter((m) => m !== null && m !== undefined && String(m).trim() !== "")
            .map((m) => String(m)),
        )
      : [];
    return { text, footnoteMarkers: markers };
  }
  return { text: formatCellDisplayText(String(raw)), footnoteMarkers: [] };
}

function normalizeGridRows(raw: unknown): ParsedCell[][] {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((r) => Array.isArray(r))
    .map((r) => (r as unknown[]).map((c) => parseCell(c)));
}

function parseTableGrid(grid: unknown): ParsedTableGrid | null {
  if (!grid) return null;
  if (Array.isArray(grid)) {
    const rows = normalizeGridRows(grid);
    return rows.length > 0 ? { rows, headerRowCount: 1 } : null;
  }
  if (typeof grid === "object") {
    const rec = grid as Record<string, unknown>;
    const declaredHeaderCount =
      typeof rec.header_row_count === "number" &&
      Number.isInteger(rec.header_row_count) &&
      rec.header_row_count >= 0
        ? rec.header_row_count
        : rec.has_valid_header === false
          ? 0
          : 1;
    if (Array.isArray(rec.cells)) {
      const cells = normalizeGridRows(rec.cells);
      return cells.length > 0 ? { rows: cells, headerRowCount: declaredHeaderCount } : null;
    }
    if (Array.isArray(rec.rows)) {
      const bodyRows = normalizeGridRows(rec.rows);
      if (Array.isArray(rec.headers)) {
        const headerRow = (rec.headers as unknown[]).map((c) => parseCell(c));
        return { rows: [headerRow, ...bodyRows], headerRowCount: 1 };
      }
      return bodyRows.length > 0 ? { rows: bodyRows, headerRowCount: declaredHeaderCount } : null;
    }
  }
  return null;
}

export const EvidenceDrawer: React.FC = () => {
  const { evidenceTarget, closeEvidence, scope, openCredentialModal, credentialModalOpen } = usePortal();
  const [loading, setLoading] = useState(false);
  const [data, setData] = useState<EvidenceSourceResponse | null>(null);
  const [error, setError] = useState<StructuredError | null>(null);
  const [wide, setWide] = useState(false);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const hlCellRef = useRef<HTMLTableCellElement | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const reqSeqRef = useRef(0);

  const loadEvidence = useCallback(async () => {
    if (!evidenceTarget) return;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const seq = ++reqSeqRef.current;

    setLoading(true);
    setError(null);
    try {
      const res = await apiClient.getEvidenceSource(
        evidenceTarget.blockId,
        { prop_id: evidenceTarget.propId, caller_scope_filter: scope },
        controller.signal,
      );
      if (seq !== reqSeqRef.current || controller.signal.aborted) return;
      if (res.data.found === false) {
        setData(null);
        setError(makeEvidenceNotFoundError(scope, evidenceTarget.blockId, res.requestId));
        return;
      }
      setData(res.data);
    } catch (err) {
      if (seq !== reqSeqRef.current || controller.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") {
        return;
      }
      setData(null);
      if (err instanceof ApiClientError) {
        setError(err.structured);
      } else {
        setError({
          kind: "network",
          step: "原文证据加载失败",
          reason: "连接中断或超时，无法读取该原文块",
          impact: "主页面当前问答与筛选结果未受影响",
          nextStep: "请检查服务连通性后点击重试。",
          retryable: true,
        });
      }
    } finally {
      if (seq === reqSeqRef.current && !controller.signal.aborted) {
        setLoading(false);
      }
    }
  }, [evidenceTarget, scope]);

  useEffect(() => {
    setWide(false);
    if (!evidenceTarget) {
      abortRef.current?.abort();
      abortRef.current = null;
      reqSeqRef.current += 1;
      setLoading(false);
      setData(null);
      setError(null);
      return;
    }
    void loadEvidence();
    window.setTimeout(() => closeBtnRef.current?.focus(), 0);
    return () => {
      abortRef.current?.abort();
      abortRef.current = null;
    };
  }, [evidenceTarget, loadEvidence]);

  useEffect(() => {
    if (!evidenceTarget || credentialModalOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        closeEvidence();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [evidenceTarget, credentialModalOpen, closeEvidence]);

  const parsedGrid = parseTableGrid(data?.table_grid_json);
  const gridRows = parsedGrid?.rows ?? null;
  const headerRowCount = parsedGrid?.headerRowCount ?? 1;
  const targetRow =
    evidenceTarget?.sourceRowIdx ?? data?.property_fact?.citation.source_row_idx ?? null;
  const targetCol =
    evidenceTarget?.sourceColIdx ?? data?.property_fact?.citation.source_col_idx ?? null;
  const hasValidHighlight =
    gridRows !== null &&
    targetRow !== null &&
    targetCol !== null &&
    targetRow >= 0 &&
    targetRow < gridRows.length &&
    targetCol >= 0 &&
    targetCol < (gridRows[targetRow]?.length ?? 0);

  useEffect(() => {
    if (!hasValidHighlight || !data) return;
    const id = window.setTimeout(() => {
      hlCellRef.current?.scrollIntoView?.({
        behavior: "smooth",
        block: "center",
        inline: "center",
      });
    }, 60);
    return () => window.clearTimeout(id);
  }, [data, targetRow, targetCol, wide, hasValidHighlight]);

  if (!evidenceTarget) return null;

  return (
    <div
      className="scrim"
      onClick={(e) => {
        if (e.target === e.currentTarget) closeEvidence();
      }}
    >
      <div
        className={`drawer${wide ? " is-wide" : ""}`}
        role="dialog"
        aria-modal="true"
        aria-labelledby="evidence-drawer-title"
      >
        <div className="drawer-head">
          <div>
            <div className="section-micro mono">原文证据溯源 · {evidenceTarget.blockId}</div>
            <h2 className="drawer-title" id="evidence-drawer-title">
              {data?.file_name
                ? shortenFileName(data.file_name, 46)
                : evidenceTarget.titleHint || "证据来源详情"}
            </h2>
          </div>
          <div style={{ display: "flex", alignItems: "center", gap: 6, flexShrink: 0 }}>
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => setWide((v) => !v)}
              aria-pressed={wide}
            >
              {wide ? "标准宽度" : "宽屏展开"}
            </button>
            <button
              ref={closeBtnRef}
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={closeEvidence}
              aria-label="关闭证据抽屉"
            >
              <IconX size={13} />
              <span>关闭 (Esc)</span>
            </button>
          </div>
        </div>

        <div className="drawer-body">
          {loading ? (
            <div className="loading-box" role="status">
              <span className="pulse-ring" aria-hidden="true" />
              <span>正在拉取原文块与审核状态…</span>
            </div>
          ) : null}

          {!loading && error ? (
            <FourElementCallout
              error={error}
              onRetry={() => void loadEvidence()}
              onOpenCredentials={openCredentialModal}
            />
          ) : null}

          {!loading && !error && data ? (
            <>
              <div className="kv-grid" style={{ paddingBottom: 14, borderBottom: "1px solid var(--border-subtle)" }}>
                <span className="kv-k">文档编号 (doc_id)</span>
                <span className="kv-v mono">{data.doc_id ?? "—"}</span>
                <span className="kv-k">文件名</span>
                <span className="kv-v">{data.file_name ?? "—"}</span>
                <span className="kv-k">版次 / 最新态</span>
                <span className="kv-v mono">
                  {data.doc_revision ?? "—"}
                  {data.is_latest_revision === true ? "（最新）" : data.is_latest_revision === false ? "（历史）" : ""}
                </span>
                <span className="kv-k">页码 / 章节</span>
                <span className="kv-v">
                  p.{data.page_no ?? "—"}
                  {data.section_path ? ` · ${data.section_path}` : ""}
                </span>
                <span className="kv-k">块类型 / 解析状态</span>
                <span className="kv-v">
                  <span className="mono">{data.block_type ?? "—"}</span>
                  {data.parse_status ? (
                    <span title={data.parse_status}> · {formatParseStatus(data.parse_status)}</span>
                  ) : null}
                  <span> · </span>
                  <span className="mono">{data.scope_tag ?? scope}</span>
                </span>
              </div>

              {gridRows ? (
                <div className="drawer-section">
                  <div className="drawer-section-title">
                    解析表格网格
                    {hasValidHighlight ? `（高亮单元格 R${targetRow} · C${targetCol}）` : ""}
                  </div>
                  <div className="table-frame">
                    <table>
                      <tbody>
                        {gridRows.map((row, rIdx) => (
                          <tr key={rIdx}>
                            {row.map((cell, cIdx) => {
                              const isHl = hasValidHighlight && targetRow === rIdx && targetCol === cIdx;
                              const Tag = rIdx < headerRowCount ? "th" : "td";
                              return (
                                <Tag
                                  key={cIdx}
                                  ref={isHl ? hlCellRef : undefined}
                                  className={isHl ? "hl-cell" : undefined}
                                >
                                  {cell.text}
                                  {cell.footnoteMarkers.length > 0 ? (
                                    <sup className="mono" style={{ marginLeft: 3 }}>
                                      {cell.footnoteMarkers.join(",")}
                                    </sup>
                                  ) : null}
                                </Tag>
                              );
                            })}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              ) : (
                <div className="drawer-section">
                  <div className="drawer-section-title">原文内容</div>
                  <div className="drawer-text-box">{data.content_text || "（该块无纯文本内容）"}</div>
                </div>
              )}

              {data.linked_footnote_text ? (
                <div className="drawer-section">
                  <div className="drawer-section-title">绑定脚注</div>
                  <div className="drawer-text-box">{data.linked_footnote_text}</div>
                </div>
              ) : null}

              {data.property_fact ? (
                <div className="drawer-section">
                  <div className="drawer-section-title">已放行结构化事实 (property_fact)</div>
                  <div className="callout callout-ok" style={{ marginTop: 0 }}>
                    <div className="callout-title">
                      <span className="dot dot-ok" aria-hidden="true" />
                      <span>
                        {data.property_fact.canonical_grade} ·{" "}
                        {formatPropertyLabel(data.property_fact.property_name_std)}
                      </span>
                    </div>
                    <div className="callout-body">
                      {(() => {
                        const v = formatFactValue(data.property_fact);
                        const tags = formatConditionTags(data.property_fact.conditions);
                        return (
                          <>
                            <div>
                              放行值：<strong className="mono">{v.display}</strong>{" "}
                              <span className="mono">{v.unit}</span>
                            </div>
                            {tags.length > 0 ? (
                              <div className="cond-line" style={{ marginTop: 6 }}>
                                {tags.map((t, idx) => (
                                  <span className="cond-tag" key={`${t}-${idx}`}>
                                    {t}
                                  </span>
                                ))}
                              </div>
                            ) : null}
                          </>
                        );
                      })()}
                    </div>
                  </div>
                </div>
              ) : null}

              {data.property_audit ? (
                <div className="drawer-section">
                  <div className="drawer-section-title">未放行审核审计记录 (property_audit)</div>
                  <div className="callout callout-warn" style={{ marginTop: 0 }}>
                    <div className="callout-title">
                      <span className="dot dot-warn" aria-hidden="true" />
                      <span>口径未确认 · 未进入硬门控放行视图</span>
                    </div>
                    <div className="callout-body">
                      该条目当前处于非放行审核态，系统不会将其作为硬门控确定事实返回。
                    </div>
                    <pre className="code-pre mono" style={{ marginTop: 10 }}>
                      {JSON.stringify(data.property_audit, null, 2)}
                    </pre>
                  </div>
                </div>
              ) : null}
            </>
          ) : null}
        </div>
      </div>
    </div>
  );
};
