import React from "react";
import type { AnswerCitationPayload, EvidenceTarget } from "../api/types";
import {
  isEscapedAt,
  matchDisplayMathAt,
  matchInlineMathAt,
  renderDisplayMathBox,
  renderMathExpression,
  renderPlainTextWithSafeTags,
} from "./safeLatex";

export interface SafeMarkdownOptions {
  citations?: AnswerCitationPayload[];
  citationIndexMap?: Map<string, number>;
  onOpenEvidence?: (target: EvidenceTarget) => void;
}

const CITATION_TOKEN_RE = /\[(?:([^|\]]+)\|)?([^|\]]+)\|([^|\]]+)\|p\.(\d+)\]/g;
const CITATION_AT_RE = /^\[(?:([^|\]]+)\|)?([^|\]]+)\|([^|\]]+)\|p\.(\d+)\]/;
const ENDS_WITH_CITE_RE = /\[(?:[^|\]]+\|)?[^|\]]+\|[^|\]]+\|p\.\d+\]\s*$/;
const TRAILING_PUNCT_RE = /^(?:[）)】》」』”’)\]]+[。，；、：！？,.;:!?]*|[。，；、：！？,.;:!?]+)/;
const HEADING_LINE_RE = /^(#{1,4})\s+(.*)$/;
const BULLET_LINE_RE = /^(\s*)[-*•]\s+(.*)$/;
const ORDERED_LINE_RE = /^(\s*)\d+[.)]\s+(.*)$/;
const BLOCKQUOTE_LINE_RE = /^\s*>\s?(.*)$/;
const HR_LINE_RE = /^(?:(?:\s*-\s*){3,}|(?:\s*\*\s*){3,}|(?:\s*_\s*){3,})$/;
const CODE_FENCE_OPEN_RE = /^(`{3,}|~{3,})([^\n]*)$/;
const TABLE_SEP_CELL_RE = /^:?-{3,}:?$/;
const ONLY_PUNCT_RE = /^[\s。，；、,;:.!?！？·\-*•—–]+$/;
const ORPHAN_LEADING_PUNCT_RE = /^[；，,;、：:。]+\s*/;
const MAX_INLINE_DEPTH = 4;
const MAX_BLOCK_DEPTH = 4;

export function makeCitationKey(docId: string, blockId: string, pageNo: number | string): string {
  return `${docId.trim()}::${blockId.trim()}::${Number.parseInt(String(pageNo), 10)}`;
}

export function extractCitationKeys(text: string): string[] {
  if (!text) return [];
  const keys: string[] = [];
  const seen = new Set<string>();
  CITATION_TOKEN_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = CITATION_TOKEN_RE.exec(text)) !== null) {
    const key = makeCitationKey(match[2], match[3], match[4]);
    if (!seen.has(key)) {
      seen.add(key);
      keys.push(key);
    }
  }
  return keys;
}

function buildAutoCitationIndexMap(text: string): Map<string, number> {
  const map = new Map<string, number>();
  const keys = extractCitationKeys(text);
  keys.forEach((key, idx) => {
    map.set(key, idx + 1);
  });
  return map;
}

function findCitationMeta(
  citations: AnswerCitationPayload[] | undefined,
  docId: string,
  blockId: string,
  pageNum: number,
): AnswerCitationPayload | undefined {
  if (!citations || citations.length === 0) return undefined;
  const targetDoc = docId.trim();
  const targetBlock = blockId.trim();
  let best: AnswerCitationPayload | undefined;
  for (const c of citations) {
    if (c.block_id.trim() !== targetBlock || c.doc_id.trim() !== targetDoc || c.page_no !== pageNum) {
      continue;
    }
    if (!best) {
      best = c;
      continue;
    }
    const cGated =
      c.evidence_role === "gated_structured_fact" || c.evidence_role === "verified_property_card";
    const bestGated =
      best.evidence_role === "gated_structured_fact" ||
      best.evidence_role === "verified_property_card";
    if ((c.verified && !best.verified) || (c.verified === best.verified && cGated && !bestGated)) {
      best = c;
    }
  }
  return best;
}

type InlinePiece =
  | { kind: "text"; value: string }
  | { kind: "node"; node: React.ReactNode }
  | { kind: "cite"; node: React.ReactNode };

function renderCitationButton(
  docId: string,
  blockId: string,
  pageNo: string,
  opts: SafeMarkdownOptions,
  indexMap: Map<string, number>,
  key: string,
  sourceLabel?: string | null,
): React.ReactNode {
  const pageNum = Number.parseInt(pageNo, 10);
  const meta = findCitationMeta(opts.citations, docId, blockId, pageNum);
  const verified = meta ? meta.verified : false;
  const isGated =
    verified &&
    (meta?.evidence_role === "gated_structured_fact" ||
      meta?.evidence_role === "verified_property_card");
  const citeKey = makeCitationKey(docId, blockId, pageNum);
  const citeIndex = indexMap.get(citeKey);
  const displayName = meta?.file_name ?? docId;
  const labelPrefix = sourceLabel ? `${sourceLabel}：` : "";
  const badgeText = citeIndex !== undefined ? `[${citeIndex}]` : `p.${pageNo}`;
  const statusText = verified ? "点击溯源原文" : "未核验引用，请人工核对";
  const ariaLabel = `${citeIndex !== undefined ? `引用 [${citeIndex}]：` : "引用："}${labelPrefix}${displayName}，第 ${pageNo} 页（${statusText}）`;
  const titleText = verified
    ? `${labelPrefix}${displayName}（第 ${pageNo} 页）— ${statusText}`
    : `${labelPrefix}${displayName}（第 ${pageNo} 页）— ${statusText}`;
  const toneClass = !verified ? "is-unverified" : isGated ? "is-gated" : "is-lit";

  return (
    <button
      key={key}
      type="button"
      className={`cite-ref-badge ${toneClass}`}
      aria-label={ariaLabel}
      title={titleText}
      onClick={() =>
        opts.onOpenEvidence?.({
          blockId,
          titleHint: displayName,
        })
      }
    >
      <span className="mono">{badgeText}</span>
      {!verified && <span className="sr-only">（未核验）</span>}
    </button>
  );
}

function findClosingBacktick(text: string, start: number): number {
  for (let i = start + 1; i < text.length; i += 1) {
    if (text[i] === "\n") return -1;
    if (text[i] === "`") return i;
  }
  return -1;
}

function findClosingItalic(text: string, start: number): number {
  const prevCh = start > 0 ? text[start - 1] : "";
  const nextCh = start + 1 < text.length ? text[start + 1] : "";
  if (!nextCh || /\s/.test(nextCh) || nextCh === "*") return -1;
  // Avoid treating intraword/unit multiplication like Ohm*cm, N*m, or 2*3 as italic.
  if (/[A-Za-z0-9]/.test(prevCh) && /[A-Za-z0-9]/.test(nextCh)) return -1;

  let i = start + 1;
  while (i < text.length) {
    const ch = text[i];
    if (ch === "\n") return -1;

    if (ch === "`") {
      const closeTick = findClosingBacktick(text, i);
      if (closeTick > i + 1) {
        i = closeTick + 1;
        continue;
      }
    }

    if (ch === "$" && !isEscapedAt(text, i)) {
      const displayMatch = matchDisplayMathAt(text, i);
      if (displayMatch && !displayMatch.raw.includes("\n")) {
        i = displayMatch.end;
        continue;
      }
      const inlineMatch = matchInlineMathAt(text, i);
      if (inlineMatch) {
        i = inlineMatch.end;
        continue;
      }
    }

    if (ch === "*" && !isEscapedAt(text, i)) {
      if (text[i + 1] === "*") {
        const closeBold = findClosingBold(text, i);
        if (closeBold > i + 2) {
          i = closeBold + 2;
          continue;
        }
        return -1;
      }
      const beforeClose = text[i - 1];
      const afterClose = i + 1 < text.length ? text[i + 1] : "";
      if (/[A-Za-z0-9]/.test(beforeClose) && /[A-Za-z0-9]/.test(afterClose)) {
        i += 1;
        continue;
      }
      if (!/\s/.test(beforeClose)) {
        return i;
      }
      return -1;
    }

    i += 1;
  }
  return -1;
}

function findClosingBold(text: string, start: number): number {
  let i = start + 2;
  while (i < text.length - 1) {
    const ch = text[i];
    if (ch === "\n") return -1;

    // Skip inline code spans so `*` or `**` inside backticks cannot terminate bold early.
    if (ch === "`") {
      const closeTick = findClosingBacktick(text, i);
      if (closeTick > i + 1) {
        i = closeTick + 1;
        continue;
      }
    }

    // Skip inline/display math spans so `*` inside e.g. `$W^{*}$` cannot terminate bold early.
    if (ch === "$" && !isEscapedAt(text, i)) {
      const displayMatch = matchDisplayMathAt(text, i);
      if (displayMatch && !displayMatch.raw.includes("\n")) {
        i = displayMatch.end;
        continue;
      }
      const inlineMatch = matchInlineMathAt(text, i);
      if (inlineMatch) {
        i = inlineMatch.end;
        continue;
      }
    }

    if (ch === "*" && !isEscapedAt(text, i)) {
      if (text[i + 1] === "*") {
        return i;
      }
      const closeItalic = findClosingItalic(text, i);
      if (closeItalic > i + 1) {
        i = closeItalic + 1;
        continue;
      }
      return -1;
    }
    i += 1;
  }
  return -1;
}

function renderInline(
  text: string,
  opts: SafeMarkdownOptions,
  indexMap: Map<string, number>,
  keyPrefix: string,
  depth = 0,
  externalTrailingPunct = "",
): React.ReactNode[] {
  if (!text) return externalTrailingPunct ? [externalTrailingPunct] : [];
  if (depth > MAX_INLINE_DEPTH) return [text + externalTrailingPunct];

  const pieces: InlinePiece[] = [];
  let textBuf = "";
  let pos = 0;
  let tokenIdx = 0;

  const flushText = () => {
    if (textBuf) {
      pieces.push({ kind: "text", value: textBuf });
      textBuf = "";
    }
  };

  while (pos < text.length) {
    const ch = text[pos];

    // Inline code takes highest priority so `$`, `**`, `*`, and citations inside backticks stay literal.
    if (ch === "`") {
      const closeIdx = findClosingBacktick(text, pos);
      if (closeIdx > pos + 1) {
        flushText();
        const key = `${keyPrefix}-${tokenIdx++}`;
        pieces.push({
          kind: "node",
          node: <code key={key}>{text.slice(pos + 1, closeIdx)}</code>,
        });
        pos = closeIdx + 1;
        continue;
      }
    }

    // Citation token [doc|block|p.N] or [label|doc|block|p.N]
    if (ch === "[") {
      const citeMatch = CITATION_AT_RE.exec(text.slice(pos));
      if (citeMatch) {
        flushText();
        const key = `${keyPrefix}-${tokenIdx++}`;
        pieces.push({
          kind: "cite",
          node: renderCitationButton(
            citeMatch[2].trim(),
            citeMatch[3].trim(),
            citeMatch[4],
            opts,
            indexMap,
            key,
            citeMatch[1]?.trim() || null,
          ),
        });
        pos += citeMatch[0].length;
        continue;
      }
    }

    // Bold **...** (supports nested citations, italic, code, and inline LaTeX)
    if (ch === "*" && text[pos + 1] === "*" && !isEscapedAt(text, pos)) {
      const closeIdx = findClosingBold(text, pos);
      if (closeIdx > pos + 2) {
        flushText();
        const key = `${keyPrefix}-${tokenIdx++}`;
        const inner = text.slice(pos + 2, closeIdx);
        let boldTrailingPunct = "";
        let consumedExtra = 0;
        if (ENDS_WITH_CITE_RE.test(inner)) {
          const afterToken = text.slice(closeIdx + 2);
          const punctMatch = TRAILING_PUNCT_RE.exec(afterToken);
          if (punctMatch) {
            boldTrailingPunct = punctMatch[0];
            consumedExtra = boldTrailingPunct.length;
          }
        }
        pieces.push({
          kind: "node",
          node: (
            <strong key={key}>
              {renderInline(inner, opts, indexMap, `${key}-b`, depth + 1, boldTrailingPunct)}
            </strong>
          ),
        });
        pos = closeIdx + 2 + consumedExtra;
        continue;
      }
    }

    // Italic *...* (guards against **bold**, escaped \*, and 2 * 3 arithmetic)
    if (ch === "*" && text[pos + 1] !== "*" && !isEscapedAt(text, pos)) {
      const closeIdx = findClosingItalic(text, pos);
      if (closeIdx > pos + 1) {
        flushText();
        const key = `${keyPrefix}-${tokenIdx++}`;
        const inner = text.slice(pos + 1, closeIdx);
        pieces.push({
          kind: "node",
          node: (
            <em key={key}>
              {renderInline(inner, opts, indexMap, `${key}-i`, depth + 1)}
            </em>
          ),
        });
        pos = closeIdx + 1;
        continue;
      }
    }

    // Backslash runs before `$`: odd escapes `$` (literal `$`), even emits literal backslashes and leaves `$` as delimiter.
    if (ch === "\\") {
      let end = pos;
      while (end < text.length && text[end] === "\\") {
        end += 1;
      }
      if (end < text.length && text[end] === "$") {
        if (isEscapedAt(text, end)) {
          textBuf += text.slice(pos, end - 1) + "$";
          pos = end + 1;
        } else {
          textBuf += text.slice(pos, end);
          pos = end;
        }
        continue;
      }
      if (end > pos + 1) {
        textBuf += text.slice(pos, end);
        pos = end;
        continue;
      }
    }

    // Inline or embedded display math
    if (ch === "$") {
      const displayMatch = matchDisplayMathAt(text, pos);
      if (displayMatch) {
        flushText();
        const key = `${keyPrefix}-${tokenIdx++}`;
        pieces.push({
          kind: "node",
          node: renderDisplayMathBox(displayMatch.body, key, displayMatch.raw, "span"),
        });
        pos = displayMatch.end;
        continue;
      }

      const inlineMatch = matchInlineMathAt(text, pos);
      if (inlineMatch) {
        flushText();
        const key = `${keyPrefix}-${tokenIdx++}`;
        pieces.push({
          kind: "node",
          node: (
            <span key={key} className="math-inline" title={inlineMatch.raw}>
              {renderMathExpression(inlineMatch.body, key, false)}
            </span>
          ),
        });
        pos = inlineMatch.end;
        continue;
      }
    }

    textBuf += ch;
    pos += 1;
  }

  flushText();

  // Group ONLY adjacent citation badges with immediately following closing brackets/quotes
  // and sentence punctuation (plus any externalTrailingPunct forwarded from a parent bold
  // span) inside a nowrap span so long bold text continues to wrap freely.
  const nodes: React.ReactNode[] = [];
  let i = 0;
  let wrapIdx = 0;
  let externalConsumed = false;
  while (i < pieces.length) {
    const piece = pieces[i];
    if (piece.kind !== "cite") {
      if (piece.kind === "text") {
        nodes.push(...renderPlainTextWithSafeTags(piece.value, `${keyPrefix}-tx-${i}`));
      } else {
        nodes.push(piece.node);
      }
      i += 1;
      continue;
    }

    const citeNodes: React.ReactNode[] = [piece.node];
    let j = i + 1;
    while (j < pieces.length && pieces[j].kind === "cite") {
      citeNodes.push((pieces[j] as { kind: "cite"; node: React.ReactNode }).node);
      j += 1;
    }

    let trailingPunct = "";
    if (j < pieces.length && pieces[j].kind === "text") {
      const nextText = (pieces[j] as { kind: "text"; value: string }).value;
      const punctMatch = TRAILING_PUNCT_RE.exec(nextText);
      if (punctMatch) {
        trailingPunct = punctMatch[0];
        const rest = nextText.slice(trailingPunct.length);
        if (rest) {
          pieces[j] = { kind: "text", value: rest };
        } else {
          j += 1;
        }
      }
    }

    if (externalTrailingPunct && !externalConsumed) {
      const onlyTrailingWs =
        j === pieces.length ||
        (j === pieces.length - 1 &&
          pieces[j].kind === "text" &&
          (pieces[j] as { kind: "text"; value: string }).value.trim() === "");
      if (onlyTrailingWs) {
        trailingPunct += externalTrailingPunct;
        externalConsumed = true;
        j = pieces.length;
      }
    }

    if (trailingPunct || citeNodes.length > 1) {
      nodes.push(
        <span key={`${keyPrefix}-nw-${wrapIdx++}`} className="cite-nowrap">
          {citeNodes}
          {trailingPunct}
        </span>,
      );
    } else {
      nodes.push(citeNodes[0]);
    }
    i = j;
  }

  if (externalTrailingPunct && !externalConsumed) {
    nodes.push(externalTrailingPunct);
  }

  return nodes;
}

function normalizeIndent(rawPrefix: string): string {
  return rawPrefix.replace(/\t/g, "  ");
}

function findUnescapedDisplayDelimiter(line: string, from = 0): number {
  for (let i = from; i < line.length - 1; i += 1) {
    if (line[i] === "$" && line[i + 1] === "$" && !isEscapedAt(line, i)) {
      return i;
    }
  }
  return -1;
}

function matchCodeFenceOpen(line: string): { char: string; len: number; lang: string } | null {
  const m = CODE_FENCE_OPEN_RE.exec(line.trim());
  if (!m) return null;
  const fence = m[1];
  const info = m[2].trim();
  if (fence[0] === "`" && info.includes("`")) return null;
  const lang = info.split(/\s+/)[0] ?? "";
  return { char: fence[0], len: fence.length, lang };
}

function isCodeFenceClose(line: string, fenceChar: string, fenceLen: number): boolean {
  const trimmed = line.trim();
  if (trimmed.length < fenceLen) return false;
  for (let i = 0; i < trimmed.length; i += 1) {
    if (trimmed[i] !== fenceChar) return false;
  }
  return true;
}

function splitTableCells(line: string): string[] {
  const trimmed = line.trim();
  const hasLeadingPipe = trimmed.startsWith("|");
  const hasTrailingPipe = trimmed.endsWith("|") && !isEscapedAt(trimmed, trimmed.length - 1);
  const inner = trimmed.slice(
    hasLeadingPipe ? 1 : 0,
    hasTrailingPipe ? trimmed.length - 1 : trimmed.length,
  );

  const cells: string[] = [];
  let current = "";
  let inBackticks = false;
  let bracketDepth = 0;
  let inInlineMath = false;

  for (let i = 0; i < inner.length; i += 1) {
    const ch = inner[i];

    // Properly handle runs of backslashes before `|`:
    // odd count -> escaped literal `|`; even count -> literal backslashes + column separator `|`.
    if (ch === "\\") {
      let end = i;
      while (end < inner.length && inner[end] === "\\") {
        end += 1;
      }
      if (end < inner.length && inner[end] === "|") {
        const bsCount = end - i;
        if (bsCount % 2 === 1) {
          current += "\\".repeat((bsCount - 1) / 2) + "|";
          i = end;
          continue;
        }
        current += "\\".repeat(bsCount / 2);
        i = end - 1;
        continue;
      }
      current += inner.slice(i, end);
      i = end - 1;
      continue;
    }

    if (ch === "`") {
      inBackticks = !inBackticks;
      current += ch;
      continue;
    }

    if (!inBackticks) {
      if (ch === "$" && !isEscapedAt(inner, i)) {
        if (!inInlineMath) {
          const m = matchInlineMathAt(inner, i);
          if (m) {
            current += inner.slice(i, m.end);
            i = m.end - 1;
            continue;
          }
        }
        inInlineMath = !inInlineMath;
        current += ch;
        continue;
      }

      if (!inInlineMath) {
        if (ch === "[") {
          bracketDepth += 1;
          current += ch;
          continue;
        }
        if (ch === "]" && bracketDepth > 0) {
          bracketDepth -= 1;
          current += ch;
          continue;
        }
        if (ch === "|" && bracketDepth === 0) {
          cells.push(current.trim());
          current = "";
          continue;
        }
      }
    }

    current += ch;
  }
  cells.push(current.trim());
  return cells;
}

type TableAlign = "left" | "center" | "right" | undefined;

function parseTableSeparator(line: string): TableAlign[] | null {
  const trimmed = line.trim();
  if (!trimmed.includes("-") || !trimmed.includes("|")) return null;
  const cells = splitTableCells(trimmed);
  if (cells.length === 0) return null;
  const aligns: TableAlign[] = [];
  for (const cell of cells) {
    const compact = cell.replace(/\s+/g, "");
    if (!TABLE_SEP_CELL_RE.test(compact)) return null;
    const startsColon = compact.startsWith(":");
    const endsColon = compact.endsWith(":");
    if (startsColon && endsColon) aligns.push("center");
    else if (endsColon) aligns.push("right");
    else if (startsColon) aligns.push("left");
    else aligns.push(undefined);
  }
  return aligns;
}

function cleanupProsePunctuation(line: string): string {
  return line
    .replace(
      /(\[(?:[^|\]]+\|)?[^|\]]+\|[^|\]]+\|p\.\d+\])\s+([）)】》」』”’)\]。，；、：！？,.;:!?])/g,
      "$1$2",
    )
    .replace(/；。/g, "。")
    .replace(/，。/g, "。")
    .replace(/;\./g, ".");
}

function preprocessMarkdownLines(raw: string): string[] {
  const rawLines = raw.replace(/\r\n/g, "\n").split("\n");
  const cleanedLines: string[] = [];
  let inDisplayMath = false;
  let activeFence: { char: string; len: number } | null = null;

  for (let lineIdx = 0; lineIdx < rawLines.length; lineIdx += 1) {
    const rawLine = rawLines[lineIdx];
    const trimmedRaw = rawLine.trim();

    if (activeFence) {
      cleanedLines.push(rawLine);
      if (isCodeFenceClose(rawLine, activeFence.char, activeFence.len)) {
        activeFence = null;
      }
      continue;
    }

    if (inDisplayMath) {
      cleanedLines.push(rawLine);
      if (findUnescapedDisplayDelimiter(trimmedRaw, 0) !== -1) {
        inDisplayMath = false;
      }
      continue;
    }

    const fenceOpen = matchCodeFenceOpen(rawLine);
    if (fenceOpen) {
      activeFence = { char: fenceOpen.char, len: fenceOpen.len };
      cleanedLines.push(rawLine);
      continue;
    }

    const line = cleanupProsePunctuation(rawLine);
    const trimmed = line.trim();

    if (trimmed.startsWith("$$")) {
      const singleLineMatch = matchDisplayMathAt(trimmed, 0);
      if (singleLineMatch) {
        cleanedLines.push(trimmed);
        continue;
      }
      let hasClosing = false;
      for (let k = lineIdx + 1; k < rawLines.length; k += 1) {
        if (findUnescapedDisplayDelimiter(rawLines[k], 0) !== -1) {
          hasClosing = true;
          break;
        }
      }
      if (hasClosing) {
        inDisplayMath = true;
      }
      cleanedLines.push(line);
      continue;
    }

    if (!trimmed) {
      cleanedLines.push("");
      continue;
    }

    if (HR_LINE_RE.test(trimmed)) {
      cleanedLines.push(trimmed);
      continue;
    }

    if (BLOCKQUOTE_LINE_RE.test(line)) {
      cleanedLines.push(line.trimEnd());
      continue;
    }

    if (ONLY_PUNCT_RE.test(trimmed)) {
      continue;
    }

    const headingMatch = HEADING_LINE_RE.exec(trimmed);
    if (headingMatch) {
      const headingContent = headingMatch[2].trim();
      if (!headingContent || ONLY_PUNCT_RE.test(headingContent)) {
        continue;
      }
      cleanedLines.push(`${headingMatch[1]} ${headingContent}`);
      continue;
    }

    const bulletMatch = BULLET_LINE_RE.exec(line);
    if (bulletMatch) {
      const indent = normalizeIndent(bulletMatch[1]);
      const content = bulletMatch[2].trim().replace(ORPHAN_LEADING_PUNCT_RE, "").trim();
      if (!content || ONLY_PUNCT_RE.test(content)) {
        continue;
      }
      cleanedLines.push(`${indent}- ${content}`);
      continue;
    }

    const orderedMatch = ORDERED_LINE_RE.exec(line);
    if (orderedMatch) {
      const indent = normalizeIndent(orderedMatch[1]);
      const content = orderedMatch[2].trim().replace(ORPHAN_LEADING_PUNCT_RE, "").trim();
      if (!content || ONLY_PUNCT_RE.test(content)) {
        continue;
      }
      const markerPrefix = line.slice(bulletMarkerStart(line), line.length - orderedMatch[2].length);
      cleanedLines.push(`${indent}${markerPrefix}${content}`);
      continue;
    }

    const content = trimmed.replace(ORPHAN_LEADING_PUNCT_RE, "").trim();
    if (!content || ONLY_PUNCT_RE.test(content)) {
      continue;
    }
    cleanedLines.push(content);
  }

  let checkFence: { char: string; len: number } | null = null;
  const hasSubstantiveProse = cleanedLines.some((line) => {
    const t = line.trim();
    if (!t) return false;
    if (checkFence) {
      if (isCodeFenceClose(line, checkFence.char, checkFence.len)) {
        checkFence = null;
      }
      return true;
    }
    const fo = matchCodeFenceOpen(line);
    if (fo) {
      checkFence = { char: fo.char, len: fo.len };
      return true;
    }
    if (HR_LINE_RE.test(t)) return false;
    const stripped = t
      .replace(/^>\s?/, "")
      .replace(/^#{1,4}\s+/, "")
      .replace(/^[-*•]\s+/, "")
      .replace(/^\d+[.)]\s+/, "")
      .replace(CITATION_TOKEN_RE, "")
      .replace(/[\s。，；、,;:.!?！？·—–()（）[\]]+/g, "");
    return stripped.length > 0;
  });

  if (!hasSubstantiveProse) {
    return cleanedLines;
  }

  let filterFence: { char: string; len: number } | null = null;
  return cleanedLines.filter((line) => {
    if (filterFence) {
      if (isCodeFenceClose(line, filterFence.char, filterFence.len)) {
        filterFence = null;
      }
      return true;
    }
    const fo = matchCodeFenceOpen(line);
    if (fo) {
      filterFence = { char: fo.char, len: fo.len };
      return true;
    }
    const bm = BULLET_LINE_RE.exec(line);
    const om = bm ? null : ORDERED_LINE_RE.exec(line);
    const match = bm ?? om;
    if (!match) return true;
    const bodyWithoutCites = match[2]
      .replace(CITATION_TOKEN_RE, "")
      .replace(/[\s。，；、,;:.!?！？·—–()（）[\]]+/g, "");
    return bodyWithoutCites.length > 0;
  });
}

function bulletMarkerStart(line: string): number {
  const m = /^\s*/.exec(line);
  return m ? m[0].length : 0;
}

interface ParsedListLine {
  kind: "ul" | "ol";
  indent: number;
  content: string;
}

function parseListLine(line: string): ParsedListLine | null {
  if (HR_LINE_RE.test(line.trim())) return null;
  const bm = BULLET_LINE_RE.exec(line);
  if (bm) {
    return { kind: "ul", indent: normalizeIndent(bm[1]).length, content: bm[2] };
  }
  const om = ORDERED_LINE_RE.exec(line);
  if (om) {
    return { kind: "ol", indent: normalizeIndent(om[1]).length, content: om[2] };
  }
  return null;
}

function parseListBlock(
  lines: string[],
  startIndex: number,
  opts: SafeMarkdownOptions,
  indexMap: Map<string, number>,
  keyPrefix: string,
): { node: React.ReactNode; nextIndex: number } {
  const first = parseListLine(lines[startIndex]);
  if (!first) {
    return { node: null, nextIndex: startIndex + 1 };
  }

  const listKind = first.kind;
  const baseIndent = first.indent;
  const items: React.ReactNode[] = [];
  let i = startIndex;
  let itemIdx = 0;

  while (i < lines.length) {
    if (!lines[i].trim()) break;
    const curr = parseListLine(lines[i]);
    if (!curr) break;
    if (curr.indent < baseIndent) break;
    if (curr.indent === baseIndent && curr.kind !== listKind) break;
    if (curr.indent > baseIndent) {
      break;
    }

    const itemKey = `${keyPrefix}-li-${itemIdx++}`;
    const inlineContent = renderInline(curr.content, opts, indexMap, itemKey);
    const children: React.ReactNode[] = [...inlineContent];
    i += 1;

    while (i < lines.length) {
      if (!lines[i].trim()) break;
      const next = parseListLine(lines[i]);
      if (!next || next.indent <= baseIndent) break;
      const nested = parseListBlock(lines, i, opts, indexMap, `${itemKey}-sub`);
      if (nested.node) children.push(nested.node);
      i = nested.nextIndex;
    }

    items.push(<li key={itemKey}>{children}</li>);
  }

  const listNode =
    listKind === "ul" ? (
      <ul key={keyPrefix}>{items}</ul>
    ) : (
      <ol key={keyPrefix}>{items}</ol>
    );

  return { node: listNode, nextIndex: i };
}

interface ParsedDisplayMathBlock {
  raw: string;
  body: string;
  trailing: string;
  nextIndex: number;
}

function tryParseDisplayMathBlock(
  lines: string[],
  startIndex: number,
): ParsedDisplayMathBlock | null {
  const firstTrimmed = lines[startIndex].trim();
  if (!firstTrimmed.startsWith("$$")) return null;

  const singleMatch = matchDisplayMathAt(firstTrimmed, 0);
  if (singleMatch && singleMatch.end === firstTrimmed.length) {
    return {
      raw: singleMatch.raw,
      body: singleMatch.body,
      trailing: "",
      nextIndex: startIndex + 1,
    };
  }

  if (singleMatch) return null;

  for (let j = startIndex + 1; j < lines.length; j += 1) {
    if (findUnescapedDisplayDelimiter(lines[j], 0) !== -1) {
      const candidate = lines.slice(startIndex, j + 1).join("\n").trim();
      const multiMatch = matchDisplayMathAt(candidate, 0);
      if (multiMatch) {
        return {
          raw: multiMatch.raw,
          body: multiMatch.body,
          trailing: candidate.slice(multiMatch.end).trim(),
          nextIndex: j + 1,
        };
      }
      return null;
    }
  }
  return null;
}

function tryParseCodeFenceBlock(
  lines: string[],
  startIndex: number,
  key: string,
): { node: React.ReactNode; nextIndex: number } | null {
  const open = matchCodeFenceOpen(lines[startIndex]);
  if (!open) return null;

  const bodyLines: string[] = [];
  let i = startIndex + 1;
  while (i < lines.length) {
    if (isCodeFenceClose(lines[i], open.char, open.len)) {
      i += 1;
      break;
    }
    bodyLines.push(lines[i]);
    i += 1;
  }

  return {
    node: (
      <pre key={key} className="md-code-block" data-lang={open.lang || undefined}>
        <code>{bodyLines.join("\n")}</code>
      </pre>
    ),
    nextIndex: i,
  };
}

function tryParseTableBlock(
  lines: string[],
  startIndex: number,
  opts: SafeMarkdownOptions,
  indexMap: Map<string, number>,
  key: string,
): { node: React.ReactNode; nextIndex: number } | null {
  if (startIndex + 1 >= lines.length) return null;
  const headerLine = lines[startIndex];
  if (!headerLine.includes("|")) return null;
  const aligns = parseTableSeparator(lines[startIndex + 1]);
  if (!aligns) return null;

  const headerCells = splitTableCells(headerLine);
  if (headerCells.length === 0) return null;
  const colCount = Math.max(headerCells.length, aligns.length);
  const normHeaders = Array.from({ length: colCount }, (_, idx) => headerCells[idx] ?? "");

  const bodyRows: string[][] = [];
  let i = startIndex + 2;
  while (i < lines.length) {
    const rowLine = lines[i];
    const trimmed = rowLine.trim();
    if (
      !trimmed ||
      !trimmed.includes("|") ||
      matchCodeFenceOpen(rowLine) !== null ||
      HEADING_LINE_RE.test(trimmed) ||
      HR_LINE_RE.test(trimmed) ||
      BLOCKQUOTE_LINE_RE.test(rowLine)
    ) {
      break;
    }
    const cells = splitTableCells(rowLine);
    bodyRows.push(Array.from({ length: colCount }, (_, idx) => cells[idx] ?? ""));
    i += 1;
  }

  return {
    node: (
      <div key={key} className="md-table-wrap">
        <table className="md-table">
          <thead>
            <tr>
              {normHeaders.map((cellText, colIdx) => {
                const align = aligns[colIdx];
                return (
                  <th
                    key={`${key}-th-${colIdx}`}
                    style={align ? { textAlign: align } : undefined}
                  >
                    {renderInline(cellText, opts, indexMap, `${key}-th-${colIdx}`)}
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody>
            {bodyRows.map((row, rowIdx) => (
              <tr key={`${key}-tr-${rowIdx}`}>
                {row.map((cellText, colIdx) => {
                  const align = aligns[colIdx];
                  return (
                    <td
                      key={`${key}-td-${rowIdx}-${colIdx}`}
                      style={align ? { textAlign: align } : undefined}
                    >
                      {renderInline(cellText, opts, indexMap, `${key}-td-${rowIdx}-${colIdx}`)}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    ),
    nextIndex: i,
  };
}

function renderBlocks(
  lines: string[],
  opts: SafeMarkdownOptions,
  indexMap: Map<string, number>,
  keyPrefix: string,
  depth = 0,
): React.ReactNode[] {
  const blocks: React.ReactNode[] = [];
  let i = 0;
  let blockKey = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) {
      i += 1;
      continue;
    }

    const codeBlock = tryParseCodeFenceBlock(lines, i, `${keyPrefix}-cb-${blockKey++}`);
    if (codeBlock) {
      blocks.push(codeBlock.node);
      i = codeBlock.nextIndex;
      continue;
    }

    const displayMath = tryParseDisplayMathBlock(lines, i);
    if (displayMath) {
      const dmKey = `${keyPrefix}-dm-${blockKey++}`;
      blocks.push(renderDisplayMathBox(displayMath.body, dmKey, displayMath.raw));
      if (displayMath.trailing) {
        const tailKey = `${keyPrefix}-dm-tail-${blockKey++}`;
        blocks.push(
          <p key={tailKey}>
            {renderInline(displayMath.trailing, opts, indexMap, tailKey)}
          </p>,
        );
      }
      i = displayMath.nextIndex;
      continue;
    }

    if (HR_LINE_RE.test(trimmed)) {
      blocks.push(<hr key={`${keyPrefix}-hr-${blockKey++}`} className="md-hr" />);
      i += 1;
      continue;
    }

    const tableBlock = tryParseTableBlock(lines, i, opts, indexMap, `${keyPrefix}-tbl-${blockKey++}`);
    if (tableBlock) {
      blocks.push(tableBlock.node);
      i = tableBlock.nextIndex;
      continue;
    }

    if (BLOCKQUOTE_LINE_RE.test(line) && depth < MAX_BLOCK_DEPTH) {
      const quoteLines: string[] = [];
      while (i < lines.length && BLOCKQUOTE_LINE_RE.test(lines[i])) {
        const m = BLOCKQUOTE_LINE_RE.exec(lines[i]);
        quoteLines.push(m ? m[1] : "");
        i += 1;
      }
      const bqKey = `${keyPrefix}-bq-${blockKey++}`;
      blocks.push(
        <blockquote key={bqKey} className="md-blockquote">
          {renderBlocks(quoteLines, opts, indexMap, bqKey, depth + 1)}
        </blockquote>,
      );
      continue;
    }

    const headingMatch = HEADING_LINE_RE.exec(line);
    if (headingMatch) {
      const level = headingMatch[1].length;
      const hKey = `${keyPrefix}-h-${blockKey++}`;
      const children = renderInline(headingMatch[2], opts, indexMap, hKey);
      blocks.push(level >= 4 ? <h4 key={hKey}>{children}</h4> : <h3 key={hKey}>{children}</h3>);
      i += 1;
      continue;
    }

    if (parseListLine(line)) {
      const listKey = `${keyPrefix}-list-${blockKey++}`;
      const parsed = parseListBlock(lines, i, opts, indexMap, listKey);
      if (parsed.node) blocks.push(parsed.node);
      i = parsed.nextIndex;
      continue;
    }

    const paraLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      matchCodeFenceOpen(lines[i]) === null &&
      !HR_LINE_RE.test(lines[i].trim()) &&
      !BLOCKQUOTE_LINE_RE.test(lines[i]) &&
      !HEADING_LINE_RE.test(lines[i]) &&
      !parseListLine(lines[i]) &&
      !tryParseDisplayMathBlock(lines, i) &&
      !(
        i + 1 < lines.length &&
        lines[i].includes("|") &&
        parseTableSeparator(lines[i + 1]) !== null
      )
    ) {
      paraLines.push(lines[i]);
      i += 1;
    }

    const paraChildren: React.ReactNode[] = [];
    paraLines.forEach((pLine, idx) => {
      if (idx > 0) paraChildren.push(<br key={`${keyPrefix}-br-${blockKey}-${idx}`} />);
      paraChildren.push(...renderInline(pLine, opts, indexMap, `${keyPrefix}-p-${blockKey}-${idx}`));
    });
    blocks.push(<p key={`${keyPrefix}-p-${blockKey++}`}>{paraChildren}</p>);
  }

  return blocks;
}

/**
 * Pure React AST Markdown renderer.
 * Supports: headings (h3/h4), paragraphs, **bold**, *italic*, `inline code`,
 * fenced code blocks, GFM tables (with alignment and safe inline citations),
 * blockquotes, horizontal rules, inline `$...$` and display `$$...$$` LaTeX math,
 * nested bullet/ordered lists (2+ space indent), and compact ordered [N] citation
 * badges (both 3-segment `[doc|block|p.N]` and 4-segment `[label|doc|block|p.N]`).
 * All unknown HTML/script text is rendered strictly as escaped text nodes.
 */
export function renderSafeMarkdown(text: string, opts: SafeMarkdownOptions = {}): React.ReactNode {
  if (!text || !text.trim()) return null;

  const lines = preprocessMarkdownLines(text);
  const indexMap = opts.citationIndexMap ?? buildAutoCitationIndexMap(lines.join("\n"));
  const blocks = renderBlocks(lines, opts, indexMap, "md");

  return <div className="prose">{blocks}</div>;
}
