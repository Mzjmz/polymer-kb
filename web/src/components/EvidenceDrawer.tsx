import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiClientError, apiClient, makeEvidenceNotFoundError } from "../api/client";
import type {
  AdjacentBlockContext,
  EvidenceSourceResponse,
  PdfPageImageResult,
  StructuredError,
} from "../api/types";
import { usePortal } from "../state/PortalContext";
import { ownLookup } from "../utils/conditions";
import { VALUE_ROLE_LABELS } from "../utils/constants";
import {
  copyToClipboard,
  formatConditionTags,
  formatFactValue,
  formatParseStatus,
  formatPropertyLabel,
  formatReviewStatus,
  shortenFileName,
} from "../utils/format";
import { formatUnitDisplayText, renderSafeLatex } from "../utils/safeLatex";
import { FourElementCallout } from "./FourElementCallout";
import { IconCheck, IconCopy, IconX } from "./Icons";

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

function parseCell(raw: unknown): ParsedCell {
  if (raw === null || raw === undefined) {
    return { text: "", footnoteMarkers: [] };
  }
  if (typeof raw === "object" && !Array.isArray(raw)) {
    const rec = raw as Record<string, unknown>;
    const textVal = rec.text ?? rec.value ?? rec.raw_text ?? "";
    const rawText = textVal === null || textVal === undefined ? "" : String(textVal);
    const text = formatUnitDisplayText(rawText);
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
  return { text: formatUnitDisplayText(String(raw)), footnoteMarkers: [] };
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

function firstNonEmpty(
  a: string | null | undefined,
  b: string | null | undefined,
): string | null {
  if (a && a.trim()) return a;
  if (b && b.trim()) return b;
  return null;
}

function formatFormulaBlockText(block: AdjacentBlockContext): string {
  const raw = (firstNonEmpty(block.content_latex, block.content_text) ?? "").trim();
  if (!raw) return "";
  if (raw.startsWith("$$") && raw.endsWith("$$") && raw.length >= 4) return raw;
  if (raw.startsWith("$") && raw.endsWith("$") && raw.length >= 2 && !raw.startsWith("$$")) return raw;
  return `$$\n${raw}\n$$`;
}

function splitAdjacentBlocks(
  blockType: string | null | undefined,
  adjacent: AdjacentBlockContext[] | undefined,
  anchorReadingOrderIdx?: number | null,
): {
  attachedFormulas: AdjacentBlockContext[];
  remainingAdjacent: AdjacentBlockContext[];
} {
  const list = adjacent ?? [];
  if (list.length === 0) {
    return { attachedFormulas: [], remainingAdjacent: [] };
  }

  const prevBlocks = list
    .filter((b) => b.relation === "prev")
    .sort((a, b) => a.reading_order_idx - b.reading_order_idx);
  const nextBlocks = list
    .filter((b) => b.relation === "next")
    .sort((a, b) => a.reading_order_idx - b.reading_order_idx);

  const attachedFormulas: AdjacentBlockContext[] = [];
  let restNextStart = 0;

  if (blockType === "text" && nextBlocks.length > 0) {
    if (typeof anchorReadingOrderIdx === "number") {
      let expectedIdx = anchorReadingOrderIdx + 1;
      while (restNextStart < nextBlocks.length) {
        const blk = nextBlocks[restNextStart];
        if (blk.block_type !== "formula" || blk.reading_order_idx !== expectedIdx) {
          break;
        }
        attachedFormulas.push(blk);
        expectedIdx += 1;
        restNextStart += 1;
      }
    } else {
      let expectedIdx: number | null = null;
      while (restNextStart < nextBlocks.length) {
        const blk = nextBlocks[restNextStart];
        if (blk.block_type !== "formula") {
          break;
        }
        if (expectedIdx !== null && blk.reading_order_idx !== expectedIdx) {
          break;
        }
        attachedFormulas.push(blk);
        expectedIdx = blk.reading_order_idx + 1;
        restNextStart += 1;
      }
    }
  }

  const remainingAdjacent = [...prevBlocks, ...nextBlocks.slice(restNextStart)];
  return { attachedFormulas, remainingAdjacent };
}

const TRUST_LEVEL_LABELS: Record<string, string> = {
  expert_verified: "专家核验",
  model_extracted: "模型抽取",
  manual_curated: "人工校对",
};

function formatAuditFieldValue(val: unknown): string | null {
  if (val === null || val === undefined) return null;
  if (typeof val === "string") {
    const trimmed = val.trim();
    return trimmed ? trimmed : null;
  }
  if (typeof val === "number" || typeof val === "boolean") {
    return String(val);
  }
  return null;
}

function getAuditSummaryRows(
  audit: Record<string, unknown>,
): Array<{ key: string; label: string; value: string; mono?: boolean }> {
  const rows: Array<{ key: string; label: string; value: string; mono?: boolean }> = [];
  const reviewStatus = formatAuditFieldValue(audit.review_status);
  if (reviewStatus) {
    rows.push({
      key: "review_status",
      label: "审核状态",
      value: formatReviewStatus(reviewStatus),
    });
  }
  const trust = formatAuditFieldValue(audit.trust_level);
  if (trust) {
    rows.push({
      key: "trust_level",
      label: "可信等级",
      value: ownLookup(TRUST_LEVEL_LABELS, trust) ?? trust,
    });
  }
  const conflictGroupId = formatAuditFieldValue(audit.conflict_group_id);
  if (conflictGroupId) {
    rows.push({
      key: "conflict_group_id",
      label: "冲突组编号",
      value: conflictGroupId,
      mono: true,
    });
  }
  if (typeof audit.is_latest_revision === "boolean") {
    rows.push({
      key: "is_latest_revision",
      label: "版次状态",
      value: audit.is_latest_revision ? "最新" : "历史版次",
    });
  }
  const docRevision = formatAuditFieldValue(audit.doc_revision);
  if (docRevision) {
    rows.push({
      key: "doc_revision",
      label: "文档版次",
      value: docRevision,
      mono: true,
    });
  }
  const valueRole = formatAuditFieldValue(audit.value_role);
  if (valueRole) {
    rows.push({
      key: "value_role",
      label: "数值角色",
      value: ownLookup(VALUE_ROLE_LABELS, valueRole) ?? valueRole,
    });
  }
  const propId = formatAuditFieldValue(audit.prop_id);
  if (propId) {
    rows.push({
      key: "prop_id",
      label: "属性记录编号",
      value: propId,
      mono: true,
    });
  }
  const canonicalGrade = formatAuditFieldValue(audit.canonical_grade);
  if (canonicalGrade) {
    rows.push({ key: "canonical_grade", label: "牌号", value: canonicalGrade });
  }
  const propName = formatAuditFieldValue(audit.property_name_std);
  if (propName) {
    rows.push({
      key: "property_name_std",
      label: "物性指标",
      value: formatPropertyLabel(propName),
    });
  }
  const rawVal = formatAuditFieldValue(audit.raw_value_str);
  const rawUnit = formatAuditFieldValue(audit.raw_unit);
  if (rawVal) {
    rows.push({
      key: "raw_value",
      label: "原始值",
      value: rawUnit ? `${rawVal} ${rawUnit}` : rawVal,
      mono: true,
    });
  }
  const rejectReason = formatAuditFieldValue(audit.rejection_reason);
  if (rejectReason) {
    rows.push({ key: "rejection_reason", label: "驳回原因", value: rejectReason });
  }
  const reviewNote = formatAuditFieldValue(audit.review_note) ?? formatAuditFieldValue(audit.note);
  if (reviewNote) {
    rows.push({ key: "review_note", label: "审核备注", value: reviewNote });
  }
  return rows;
}

interface BboxRect {
  x0: number;
  y0: number;
  x1: number;
  y1: number;
}

function toValidBboxRect(arr: unknown): BboxRect | null {
  if (!Array.isArray(arr) || arr.length < 4) return null;
  const nums = arr.slice(0, 4).map((v) => Number(v));
  if (nums.some((n) => !Number.isFinite(n))) return null;
  const [x0, y0, x1, y1] = nums;
  if (x1 <= x0 || y1 <= y0) return null;
  return { x0, y0, x1, y1 };
}

function scaleRectWithPageSize(
  rect: BboxRect,
  rawPageSize: unknown,
  bboxSpace: string = "normalized_1000",
  rawCoordSpace?: unknown,
): BboxRect {
  const maxCoord = Math.max(rect.x0, rect.y0, rect.x1, rect.y1);
  const declaredSpace =
    typeof rawCoordSpace === "string" && rawCoordSpace.trim()
      ? rawCoordSpace.trim().toLowerCase()
      : "";
  const effectiveSpace = declaredSpace || (bboxSpace || "normalized_1000").trim().toLowerCase();

  // MinerU v4 defaults to normalized 0..1000 coordinates. Do NOT double-scale
  // them by page_size unless explicitly marked as pdf_points/pixels or >1001.
  const isExplicitNonNormalized =
    declaredSpace === "pdf_points" ||
    declaredSpace === "pixels" ||
    (declaredSpace !== "" && declaredSpace !== "normalized_1000") ||
    effectiveSpace !== "normalized_1000";
  if (!isExplicitNonNormalized && maxCoord <= 1001) {
    return rect;
  }

  if (!Array.isArray(rawPageSize) || rawPageSize.length < 2) return rect;
  const w = Number(rawPageSize[0]);
  const h = Number(rawPageSize[1]);
  if (!Number.isFinite(w) || !Number.isFinite(h) || w <= 0 || h <= 0) return rect;
  if (maxCoord <= Math.max(w, h) + 1) {
    return {
      x0: (rect.x0 / w) * 1000,
      y0: (rect.y0 / h) * 1000,
      x1: (rect.x1 / w) * 1000,
      y1: (rect.y1 / h) * 1000,
    };
  }
  return rect;
}

export function extractBboxesForPage(
  rawBbox: unknown,
  activePage: number,
  defaultPage: number | null | undefined,
  bboxSpace: string = "normalized_1000",
): BboxRect[] {
  if (rawBbox === null || rawBbox === undefined) return [];
  let source: unknown = rawBbox;
  if (typeof source === "string") {
    const trimmed = source.trim();
    if (!trimmed) return [];
    try {
      source = JSON.parse(trimmed);
    } catch {
      return [];
    }
  }

  const out: BboxRect[] = [];

  const handleEntry = (entry: unknown) => {
    if (!entry) return;
    if (Array.isArray(entry)) {
      const rect = toValidBboxRect(entry);
      if (rect && (defaultPage === null || defaultPage === undefined || activePage === defaultPage)) {
        out.push(rect);
      }
      return;
    }
    if (typeof entry === "object") {
      const rec = entry as Record<string, unknown>;
      const entryPageRaw = rec.page ?? rec.page_no;
      const entryPage =
        typeof entryPageRaw === "number" && Number.isFinite(entryPageRaw)
          ? entryPageRaw
          : typeof entryPageRaw === "string" && entryPageRaw.trim()
            ? Number.parseInt(entryPageRaw, 10)
            : null;
      const pageMatches =
        entryPage !== null && Number.isFinite(entryPage)
          ? entryPage === activePage
          : defaultPage === null || defaultPage === undefined || activePage === defaultPage;
      if (!pageMatches) return;
      const coords = rec.coords ?? rec.bbox ?? rec.box;
      const rect = toValidBboxRect(coords);
      if (rect) {
        out.push(scaleRectWithPageSize(rect, rec.page_size, bboxSpace, rec.coord_space));
      }
    }
  };

  if (Array.isArray(source)) {
    const directRect = toValidBboxRect(source);
    if (directRect) {
      if (defaultPage === null || defaultPage === undefined || activePage === defaultPage) {
        out.push(directRect);
      }
    } else {
      for (const item of source) {
        handleEntry(item);
      }
    }
  } else if (typeof source === "object") {
    handleEntry(source);
  }

  return out;
}

function extractPageSpanNumbers(pageSpan: unknown[] | undefined, primaryPage: number | null): number[] {
  const pages = new Set<number>();
  if (typeof primaryPage === "number" && Number.isInteger(primaryPage) && primaryPage > 0) {
    pages.add(primaryPage);
  }
  if (Array.isArray(pageSpan)) {
    for (const item of pageSpan) {
      const num = typeof item === "number" ? item : Number.parseInt(String(item), 10);
      if (Number.isInteger(num) && num > 0) {
        pages.add(num);
      }
    }
  }
  return Array.from(pages).sort((a, b) => a - b);
}

export const EvidenceDrawer: React.FC = () => {
  const { evidenceTarget, closeEvidence, scope, openCredentialModal, credentialModalOpen } = usePortal();
  const [loading, setLoading] = useState(false);
  const [data, setData] = useState<EvidenceSourceResponse | null>(null);
  const [error, setError] = useState<StructuredError | null>(null);
  const [wide, setWide] = useState(false);
  const [idCopied, setIdCopied] = useState(false);
  const [idCopyFallback, setIdCopyFallback] = useState(false);
  const [viewTab, setViewTab] = useState<"text" | "pdf">("text");
  const [activePdfPage, setActivePdfPage] = useState<number | null>(null);
  const [pdfScale, setPdfScale] = useState<number>(1.5);
  const [pageJumpInput, setPageJumpInput] = useState<string>("");
  const [lastKnownPageCount, setLastKnownPageCount] = useState<number | null>(null);
  const [pdfLoading, setPdfLoading] = useState(false);
  const [pdfError, setPdfError] = useState<StructuredError | null>(null);
  const [pdfImage, setPdfImage] = useState<PdfPageImageResult | null>(null);
  const copyTimerRef = useRef<number | null>(null);
  const copySeqRef = useRef(0);
  const closeBtnRef = useRef<HTMLButtonElement | null>(null);
  const hlCellRef = useRef<HTMLTableCellElement | null>(null);
  const abortRef = useRef<AbortController | null>(null);
  const reqSeqRef = useRef(0);
  const pdfAbortRef = useRef<AbortController | null>(null);
  const pdfSeqRef = useRef(0);
  const pdfBlobUrlRef = useRef<string | null>(null);

  const revokePdfBlobUrl = useCallback(() => {
    if (pdfBlobUrlRef.current) {
      try {
        URL.revokeObjectURL(pdfBlobUrlRef.current);
      } catch {
        // Ignore revoke errors
      }
      pdfBlobUrlRef.current = null;
    }
  }, []);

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

  const clearCopyTimer = useCallback(() => {
    if (copyTimerRef.current !== null) {
      window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = null;
    }
  }, []);

  const handleCopyBlockId = useCallback(async () => {
    if (!evidenceTarget) return;
    const targetId = evidenceTarget.blockId;
    clearCopyTimer();
    const seq = ++copySeqRef.current;
    const ok = await copyToClipboard(targetId);
    if (seq !== copySeqRef.current) return;
    if (ok) {
      setIdCopied(true);
      setIdCopyFallback(false);
      copyTimerRef.current = window.setTimeout(() => {
        if (seq !== copySeqRef.current) return;
        copyTimerRef.current = null;
        setIdCopied(false);
      }, 1800);
    } else {
      setIdCopied(false);
      setIdCopyFallback(true);
    }
  }, [clearCopyTimer, evidenceTarget]);

  useEffect(() => {
    return () => {
      copySeqRef.current += 1;
      clearCopyTimer();
      pdfAbortRef.current?.abort();
      pdfAbortRef.current = null;
      revokePdfBlobUrl();
    };
  }, [clearCopyTimer, revokePdfBlobUrl]);

  useEffect(() => {
    setWide(false);
    setViewTab("text");
    setActivePdfPage(null);
    setPdfScale(1.5);
    setPageJumpInput("");
    setLastKnownPageCount(null);
    pdfAbortRef.current?.abort();
    pdfAbortRef.current = null;
    pdfSeqRef.current += 1;
    revokePdfBlobUrl();
    setPdfImage(null);
    setPdfError(null);
    setPdfLoading(false);
    copySeqRef.current += 1;
    clearCopyTimer();
    setIdCopied(false);
    setIdCopyFallback(false);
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
      copySeqRef.current += 1;
      abortRef.current?.abort();
      abortRef.current = null;
      pdfAbortRef.current?.abort();
      pdfAbortRef.current = null;
    };
  }, [evidenceTarget, loadEvidence, clearCopyTimer, revokePdfBlobUrl]);

  const loadPdfPageImage = useCallback(
    async (pageNo: number, scale: number) => {
      if (!evidenceTarget) return;
      pdfAbortRef.current?.abort();
      const ctrl = new AbortController();
      pdfAbortRef.current = ctrl;
      const seq = ++pdfSeqRef.current;

      setPdfLoading(true);
      setPdfError(null);
      try {
        const res = await apiClient.getEvidencePageImageBlob(
          evidenceTarget.blockId,
          {
            page_no: pageNo,
            caller_scope_filter: scope,
            scale,
          },
          ctrl.signal,
        );
        if (seq !== pdfSeqRef.current || ctrl.signal.aborted) {
          try {
            URL.revokeObjectURL(res.blobUrl);
          } catch {
            // Ignore revoke error
          }
          return;
        }
        revokePdfBlobUrl();
        pdfBlobUrlRef.current = res.blobUrl;
        setPdfImage(res);
        if (res.pageCount > 0) {
          setLastKnownPageCount(res.pageCount);
        }
      } catch (err) {
        if (seq !== pdfSeqRef.current || ctrl.signal.aborted) return;
        if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
        revokePdfBlobUrl();
        setPdfImage(null);
        if (err instanceof ApiClientError) {
          if (err.structured.pageCount && err.structured.pageCount > 0) {
            setLastKnownPageCount(err.structured.pageCount);
          }
          setPdfError(err.structured);
        } else {
          setPdfError({
            kind: "network",
            step: "原 PDF 页面加载失败",
            reason: "无法获取该页 PDF 图像，请稍后重试或切回文本溯源",
            impact: "文本溯源与表格网格视图仍可正常使用",
            nextStep: "点击下方按钮可一键切回文本溯源。",
            retryable: true,
          });
        }
      } finally {
        if (seq === pdfSeqRef.current && !ctrl.signal.aborted) {
          setPdfLoading(false);
        }
      }
    },
    [evidenceTarget, scope, revokePdfBlobUrl],
  );

  const canViewPdf = Boolean(data?.doc_id && data?.page_no);
  const resolvedPdfPage = activePdfPage ?? data?.page_no ?? 1;
  const effectivePageCount =
    pdfImage && pdfImage.pageCount > 0 ? pdfImage.pageCount : lastKnownPageCount;

  useEffect(() => {
    setPageJumpInput(String(resolvedPdfPage));
  }, [resolvedPdfPage]);

  useEffect(() => {
    if (viewTab !== "pdf" || !canViewPdf || !evidenceTarget) return;
    void loadPdfPageImage(resolvedPdfPage, pdfScale);
    return () => {
      pdfAbortRef.current?.abort();
      pdfAbortRef.current = null;
    };
  }, [viewTab, canViewPdf, evidenceTarget, resolvedPdfPage, pdfScale, loadPdfPageImage]);

  const handleJumpPage = (e?: React.FormEvent) => {
    e?.preventDefault();
    const parsed = Number.parseInt(pageJumpInput.trim(), 10);
    if (!Number.isFinite(parsed)) {
      setPageJumpInput(String(resolvedPdfPage));
      return;
    }
    const maxPage = effectivePageCount && effectivePageCount > 0 ? effectivePageCount : null;
    const clamped = maxPage !== null ? Math.max(1, Math.min(maxPage, parsed)) : Math.max(1, parsed);
    setPageJumpInput(String(clamped));
    setActivePdfPage(clamped);
  };

  const pageSpanNumbers = useMemo(
    () => extractPageSpanNumbers(data?.page_span, data?.page_no ?? null),
    [data?.page_span, data?.page_no],
  );

  const activeBboxes = useMemo(
    () =>
      extractBboxesForPage(
        data?.bbox,
        resolvedPdfPage,
        data?.page_no,
        pdfImage?.bboxSpace ?? "normalized_1000",
      ),
    [data?.bbox, resolvedPdfPage, data?.page_no, pdfImage?.bboxSpace],
  );

  const pdfViewBox = useMemo(() => {
    if (
      pdfImage &&
      pdfImage.bboxSpace !== "normalized_1000" &&
      pdfImage.width > 0 &&
      pdfImage.height > 0
    ) {
      return `0 0 ${pdfImage.width} ${pdfImage.height}`;
    }
    return "0 0 1000 1000";
  }, [pdfImage]);

  useEffect(() => {
    if (!evidenceTarget) return;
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
  }, [evidenceTarget]);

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
          <div className="drawer-head-left">
            <div className="drawer-kicker-row">
              <span className="drawer-kicker-label">原文证据溯源</span>
              <span className="drawer-id-chip mono" title={evidenceTarget.blockId}>
                {evidenceTarget.blockId}
              </span>
              <button
                type="button"
                className="btn btn-sm btn-ghost drawer-copy-btn"
                onClick={() => void handleCopyBlockId()}
                title="复制证据块编号"
                aria-label={idCopied ? "已复制证据块编号" : "复制证据块编号"}
              >
                {idCopied ? <IconCheck size={12} /> : <IconCopy size={12} />}
                <span>{idCopied ? "已复制" : "复制"}</span>
              </button>
            </div>
            {idCopyFallback ? (
              <div className="copy-fallback-hint">
                浏览器禁止自动复制，请手动选中编号：<span className="mono">{evidenceTarget.blockId}</span>
              </div>
            ) : null}
            <h2
              className="drawer-title"
              id="evidence-drawer-title"
              title={data?.file_name ?? evidenceTarget.titleHint ?? undefined}
            >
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
                <span className="kv-k" title="doc_id">文档编号</span>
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
                  {data.parser_fingerprint?.trim().toLowerCase().startsWith("pypdf_fallback") ? (
                    <span
                      className="cond-tag cond-tag-diff"
                      style={{ marginLeft: 8 }}
                      title={data.parser_fingerprint}
                    >
                      纯文本降级解析（无表格还原）
                    </span>
                  ) : null}
                </span>
              </div>

              {canViewPdf ? (
                <div
                  style={{
                    display: "flex",
                    alignItems: "center",
                    justifyContent: "space-between",
                    gap: 10,
                    flexWrap: "wrap",
                    marginTop: 14,
                    marginBottom: 4,
                  }}
                >
                  <div className="tabs" role="tablist" aria-label="溯源视图切换">
                    <button
                      type="button"
                      role="tab"
                      aria-selected={viewTab === "text"}
                      className={`tab${viewTab === "text" ? " is-active" : ""}`}
                      onClick={() => setViewTab("text")}
                    >
                      文本溯源
                    </button>
                    <button
                      type="button"
                      role="tab"
                      aria-selected={viewTab === "pdf"}
                      className={`tab${viewTab === "pdf" ? " is-active" : ""}`}
                      onClick={() => {
                        setActivePdfPage((prev) => prev ?? data.page_no ?? 1);
                        setViewTab("pdf");
                      }}
                    >
                      原 PDF 页红框定位
                    </button>
                  </div>
                  {viewTab === "pdf" ? (
                    <span className="section-note mono">
                      当前页 p.{resolvedPdfPage}
                      {activeBboxes.length > 0 ? ` · 红框 ${activeBboxes.length} 处` : " · 无红框坐标"}
                    </span>
                  ) : null}
                </div>
              ) : null}

              {viewTab === "pdf" && canViewPdf ? (
                <div className="drawer-section" aria-label="原 PDF 页面红框定位">
                  <div
                    style={{
                      display: "flex",
                      alignItems: "center",
                      justifyContent: "space-between",
                      gap: 8,
                      flexWrap: "wrap",
                      marginBottom: 10,
                    }}
                  >
                    <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                      <button
                        type="button"
                        className="btn btn-sm"
                        disabled={pdfLoading || resolvedPdfPage <= 1}
                        onClick={() => setActivePdfPage(Math.max(1, resolvedPdfPage - 1))}
                      >
                        上一页
                      </button>
                      <span className="pill pill-subtle mono">
                        第 {resolvedPdfPage}
                        {effectivePageCount && effectivePageCount > 0 ? ` / ${effectivePageCount}` : ""} 页
                      </span>
                      <button
                        type="button"
                        className="btn btn-sm"
                        disabled={
                          pdfLoading ||
                          (effectivePageCount !== null &&
                            effectivePageCount > 0 &&
                            resolvedPdfPage >= effectivePageCount)
                        }
                        onClick={() => setActivePdfPage(resolvedPdfPage + 1)}
                      >
                        下一页
                      </button>
                      <form
                        className="pdf-page-jump-form"
                        noValidate
                        onSubmit={handleJumpPage}
                        style={{ display: "inline-flex", alignItems: "center", gap: 4 }}
                      >
                        <input
                          type="number"
                          min={1}
                          max={effectivePageCount && effectivePageCount > 0 ? effectivePageCount : undefined}
                          className="input input-sm mono"
                          style={{ width: 58 }}
                          aria-label="跳转 PDF 页码"
                          value={pageJumpInput}
                          onChange={(e) => setPageJumpInput(e.target.value)}
                        />
                        <button type="submit" className="btn btn-sm" disabled={pdfLoading}>
                          跳转
                        </button>
                      </form>
                      <select
                        className="select select-sm mono"
                        aria-label="PDF 渲染缩放"
                        value={String(pdfScale)}
                        disabled={pdfLoading}
                        onChange={(e) => {
                          const next = Number.parseFloat(e.target.value);
                          if (Number.isFinite(next) && next > 0) setPdfScale(next);
                        }}
                      >
                        <option value="1">1.0x</option>
                        <option value="1.5">1.5x</option>
                        <option value="2">2.0x</option>
                      </select>
                      {data.page_no && resolvedPdfPage !== data.page_no ? (
                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          disabled={pdfLoading}
                          onClick={() => setActivePdfPage(data.page_no!)}
                        >
                          回到证据页（第 {data.page_no} 页）
                        </button>
                      ) : null}
                    </div>
                    {pageSpanNumbers.length > 1 ? (
                      <div style={{ display: "flex", alignItems: "center", gap: 4, flexWrap: "wrap" }}>
                        <span className="section-note">证据跨页：</span>
                        {pageSpanNumbers.map((pg) => (
                          <button
                            key={pg}
                            type="button"
                            className={`btn btn-sm mono${pg === resolvedPdfPage ? " btn-primary" : " btn-ghost"}`}
                            onClick={() => setActivePdfPage(pg)}
                          >
                            p.{pg}
                          </button>
                        ))}
                      </div>
                    ) : null}
                  </div>

                  {pdfLoading ? (
                    <div className="loading-box" role="status">
                      <span className="pulse-ring" aria-hidden="true" />
                      <span>正在渲染原始 PDF 第 {resolvedPdfPage} 页…</span>
                    </div>
                  ) : null}

                  {!pdfLoading && pdfError ? (
                    <div>
                      <FourElementCallout
                        error={pdfError}
                        onRetry={() => void loadPdfPageImage(resolvedPdfPage, pdfScale)}
                        onOpenCredentials={openCredentialModal}
                      />
                      <div style={{ marginTop: 10 }}>
                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          onClick={() => setViewTab("text")}
                        >
                          返回文本溯源
                        </button>
                      </div>
                    </div>
                  ) : null}

                  {!pdfLoading && !pdfError && pdfImage ? (
                    <div
                      className="pdf-viewer-stage"
                      style={{
                        position: "relative",
                        width: "100%",
                        border: "1px solid var(--border)",
                        borderRadius: 8,
                        overflow: "hidden",
                        background: "var(--surface-subtle)",
                      }}
                    >
                      <img
                        src={pdfImage.blobUrl}
                        alt={`${data.file_name ?? data.doc_id ?? "PDF"} 第 ${resolvedPdfPage} 页原图`}
                        className="pdf-page-img"
                        style={{ display: "block", width: "100%", height: "auto" }}
                      />
                      {activeBboxes.length > 0 ? (
                        <svg
                          className="pdf-bbox-svg"
                          viewBox={pdfViewBox}
                          preserveAspectRatio="none"
                          aria-label={`第 ${resolvedPdfPage} 页证据红框高亮`}
                          style={{
                            position: "absolute",
                            inset: 0,
                            width: "100%",
                            height: "100%",
                            pointerEvents: "none",
                          }}
                        >
                          {activeBboxes.map((box, idx) => (
                            <rect
                              key={`${box.x0}-${box.y0}-${box.x1}-${box.y1}-${idx}`}
                              x={box.x0}
                              y={box.y0}
                              width={box.x1 - box.x0}
                              height={box.y1 - box.y0}
                              fill="color-mix(in srgb, var(--sem-err) 14%, transparent)"
                              stroke="var(--sem-err)"
                              strokeWidth={2.5}
                              vectorEffect="non-scaling-stroke"
                            />
                          ))}
                        </svg>
                      ) : null}
                    </div>
                  ) : null}
                </div>
              ) : null}

              {viewTab === "text" || !canViewPdf ? (
                <>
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
                                  {renderSafeLatex(cell.text, `cell-${rIdx}-${cIdx}`)}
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
                (() => {
                  const { attachedFormulas, remainingAdjacent } = splitAdjacentBlocks(
                    data.block_type,
                    data.adjacent_blocks,
                    data.reading_order_idx,
                  );
                  const mainText = firstNonEmpty(data.content_text, data.content_latex);
                  return (
                    <>
                      <div className="drawer-section">
                        <div className="drawer-section-title">原文内容</div>
                        <div className="drawer-text-box">
                          {mainText
                            ? renderSafeLatex(formatUnitDisplayText(mainText), "drawer-content")
                            : "（该块无纯文本内容）"}
                          {attachedFormulas.map((formulaBlk) => {
                            const formulaText = formatFormulaBlockText(formulaBlk);
                            if (!formulaText) return null;
                            return (
                              <div
                                key={formulaBlk.block_id}
                                className="drawer-attached-formula"
                              >
                                {renderSafeLatex(formulaText, `drawer-formula-${formulaBlk.block_id}`)}
                              </div>
                            );
                          })}
                        </div>
                      </div>
                      {remainingAdjacent.length > 0 ? (
                        <div className="drawer-section">
                          <details className="raw-echo-details">
                            <summary className="raw-echo-summary">
                              查看相邻上下文段落（{remainingAdjacent.length} 条）
                            </summary>
                            <div className="drawer-adjacent-list">
                              {remainingAdjacent.map((blk) => {
                                const adjText =
                                  blk.block_type === "formula"
                                    ? formatFormulaBlockText(blk)
                                    : formatUnitDisplayText(
                                        firstNonEmpty(blk.content_text, blk.content_latex) ?? "",
                                      );
                                return (
                                  <div key={blk.block_id} className="drawer-adjacent-item">
                                    <div className="drawer-adjacent-meta">
                                      <span className="cond-tag">
                                        {blk.relation === "prev" ? "前文" : "后文"}
                                      </span>
                                      <span className="mono">p.{blk.page_no}</span>
                                    </div>
                                    <div className="drawer-text-box">
                                      {adjText
                                        ? renderSafeLatex(adjText, `drawer-adj-${blk.block_id}`)
                                        : "（该块无纯文本内容）"}
                                    </div>
                                  </div>
                                );
                              })}
                            </div>
                          </details>
                        </div>
                      ) : null}
                    </>
                  );
                })()
              )}

              {data.linked_footnote_text ? (
                <div className="drawer-section">
                  <div className="drawer-section-title">绑定脚注</div>
                  <div className="drawer-text-box">
                    {renderSafeLatex(
                      formatUnitDisplayText(data.linked_footnote_text),
                      "drawer-footnote",
                    )}
                  </div>
                </div>
              ) : null}

              {data.property_fact ? (
                <div className="drawer-section">
                  <div className="drawer-section-title">已放行结构化事实</div>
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
                (() => {
                  const isCardMappingAudit = Boolean(
                    data.property_fact &&
                      data.property_audit &&
                      !data.property_audit.review_status &&
                      (data.property_audit.card_chunk_id || data.property_audit.backing_block_id),
                  );
                  if (isCardMappingAudit) {
                    const cardChunkId = formatAuditFieldValue(data.property_audit.card_chunk_id);
                    const backingBlockId = formatAuditFieldValue(
                      data.property_audit.backing_block_id,
                    );
                    return (
                      <div className="drawer-section">
                        <div className="drawer-section-title">卡片溯源映射</div>
                        <div className="drawer-text-box">
                          <div className="kv-grid">
                            {cardChunkId ? (
                              <>
                                <span className="kv-k" title="card_chunk_id">
                                  卡片块编号
                                </span>
                                <span className="kv-v mono">{cardChunkId}</span>
                              </>
                            ) : null}
                            {backingBlockId ? (
                              <>
                                <span className="kv-k" title="backing_block_id">
                                  源表块编号
                                </span>
                                <span className="kv-v mono">{backingBlockId}</span>
                              </>
                            ) : null}
                          </div>
                        </div>
                      </div>
                    );
                  }
                  const auditRows = getAuditSummaryRows(data.property_audit);
                  return (
                    <div className="drawer-section">
                      <div className="drawer-section-title">未放行审核记录</div>
                      <div className="callout callout-warn" style={{ marginTop: 0 }}>
                        <div className="callout-title">
                          <span className="dot dot-warn" aria-hidden="true" />
                          <span>口径未确认 · 未进入硬门控放行视图</span>
                        </div>
                        <div className="callout-body">
                          该条目当前处于非放行审核态，系统不会将其作为硬门控确定事实返回。
                        </div>
                        {auditRows.length > 0 ? (
                          <div
                            className="kv-grid"
                            style={{
                              marginTop: 10,
                              paddingTop: 10,
                              borderTop: "1px solid var(--border-subtle)",
                            }}
                          >
                            {auditRows.map((item) => (
                              <React.Fragment key={item.key}>
                                <span className="kv-k">{item.label}</span>
                                <span className={item.mono ? "kv-v mono" : "kv-v"}>
                                  {item.value}
                                </span>
                              </React.Fragment>
                            ))}
                          </div>
                        ) : null}
                        <details className="raw-echo-details" style={{ marginTop: 10 }}>
                          <summary className="raw-echo-summary">查看原始审计 JSON</summary>
                          <pre className="code-pre mono" style={{ marginTop: 8 }}>
                            {JSON.stringify(data.property_audit, null, 2)}
                          </pre>
                        </details>
                      </div>
                    </div>
                  );
                })()
              ) : null}
                </>
              ) : null}
            </>
          ) : null}
        </div>
      </div>
    </div>
  );
};
