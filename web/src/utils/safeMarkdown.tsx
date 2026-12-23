import React from "react";
import type { AnswerCitationPayload, EvidenceTarget } from "../api/types";
import {
  isEscapedAt,
  matchDisplayMathAt,
  matchInlineMathAt,
  renderMathExpression,
} from "./safeLatex";

export interface SafeMarkdownOptions {
  citations?: AnswerCitationPayload[];
  citationIndexMap?: Map<string, number>;
  onOpenEvidence?: (target: EvidenceTarget) => void;
}

const CITATION_TOKEN_RE = /\[([^|\]]+)\|([^|\]]+)\|p\.(\d+)\]/g;
const CITATION_AT_RE = /^\[([^|\]]+)\|([^|\]]+)\|p\.(\d+)\]/;
const ENDS_WITH_CITE_RE = /\[[^|\]]+\|[^|\]]+\|p\.\d+\]\s*$/;
const TRAILING_PUNCT_RE = /^(?:[）)】》」』”’)\]]+[。，；、：！？,.;:!?]*|[。，；、：！？,.;:!?]+)/;
const HEADING_LINE_RE = /^(#{1,4})\s+(.*)$/;
const BULLET_LINE_RE = /^(\s*)[-*•]\s+(.*)$/;
const ORDERED_LINE_RE = /^(\s*)\d+[.)]\s+(.*)$/;
const ONLY_PUNCT_RE = /^[\s。，；、,;:.!?！？·\-*•—–]+$/;
const ORPHAN_LEADING_PUNCT_RE = /^[；，,;、：:。]+\s*/;
const MAX_INLINE_DEPTH = 4;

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
    const key = makeCitationKey(match[1], match[2], match[3]);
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
  const badgeText = citeIndex !== undefined ? `[${citeIndex}]` : `p.${pageNo}`;
  const statusText = verified ? "点击溯源原文" : "未核验引用，请人工核对";
  const ariaLabel = `${citeIndex !== undefined ? `引用 [${citeIndex}]：` : "引用："}${displayName}，第 ${pageNo} 页（${statusText}）`;
  const titleText = verified
    ? `${displayName}（第 ${pageNo} 页）— ${statusText}`
    : `${displayName}（第 ${pageNo} 页）— ${statusText}`;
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

    if (ch === "*" && text[i + 1] === "*") {
      return i;
    }
    if (ch === "*") return -1;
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

    // Inline code takes highest priority so `$`, `**`, and citations inside backticks stay literal.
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

    // Citation token [doc|block|p.N]
    if (ch === "[") {
      const citeMatch = CITATION_AT_RE.exec(text.slice(pos));
      if (citeMatch) {
        flushText();
        const key = `${keyPrefix}-${tokenIdx++}`;
        pieces.push({
          kind: "cite",
          node: renderCitationButton(
            citeMatch[1].trim(),
            citeMatch[2].trim(),
            citeMatch[3],
            opts,
            indexMap,
            key,
          ),
        });
        pos += citeMatch[0].length;
        continue;
      }
    }

    // Bold **...** (supports nested citations, code, and inline LaTeX)
    if (ch === "*" && text[pos + 1] === "*") {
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
          node: (
            <span
              key={key}
              className="math-display"
              role="math"
              aria-label={displayMatch.raw}
            >
              {renderMathExpression(displayMatch.body, key, true)}
            </span>
          ),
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
      nodes.push(piece.kind === "text" ? piece.value : piece.node);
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

function preprocessMarkdownLines(raw: string): string[] {
  const normalized = raw
    .replace(/\r\n/g, "\n")
    .replace(/(\[[^|\]]+\|[^|\]]+\|p\.\d+\])\s+([）)】》」』”’)\]。，；、：！？,.;:!?])/g, "$1$2")
    .replace(/；。/g, "。")
    .replace(/，。/g, "。")
    .replace(/;\./g, ".");

  const rawLines = normalized.split("\n");
  const cleanedLines: string[] = [];
  let inDisplayMath = false;

  for (let lineIdx = 0; lineIdx < rawLines.length; lineIdx += 1) {
    const line = rawLines[lineIdx];
    const trimmed = line.trim();

    if (inDisplayMath) {
      cleanedLines.push(line);
      if (findUnescapedDisplayDelimiter(trimmed, 0) !== -1) {
        inDisplayMath = false;
      }
      continue;
    }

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

  const hasSubstantiveProse = cleanedLines.some((line) => {
    const t = line.trim();
    if (!t) return false;
    const stripped = t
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

  return cleanedLines.filter((line) => {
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
      // Orphan indented item without a parent; treat at current level if needed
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

  // Single-line standalone `$$...$$`
  const singleMatch = matchDisplayMathAt(firstTrimmed, 0);
  if (singleMatch && singleMatch.end === firstTrimmed.length) {
    return {
      raw: singleMatch.raw,
      body: singleMatch.body,
      trailing: "",
      nextIndex: startIndex + 1,
    };
  }

  // Only attempt multi-line accumulation if the opening line didn't already close `$$`.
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

/**
 * Pure React AST Markdown renderer.
 * Supports: headings (h3/h4), paragraphs, **bold** (recursive), `inline code`,
 * inline `$...$` and display `$$...$$` LaTeX math, nested bullet/ordered lists
 * (2+ space indent), and compact ordered [N] citation badges.
 * All unknown HTML/script text is rendered strictly as escaped text nodes.
 */
export function renderSafeMarkdown(text: string, opts: SafeMarkdownOptions = {}): React.ReactNode {
  if (!text || !text.trim()) return null;

  const lines = preprocessMarkdownLines(text);
  const indexMap = opts.citationIndexMap ?? buildAutoCitationIndexMap(lines.join("\n"));
  const blocks: React.ReactNode[] = [];
  let i = 0;
  let blockKey = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }

    const displayMath = tryParseDisplayMathBlock(lines, i);
    if (displayMath) {
      const dmKey = `dm-${blockKey++}`;
      blocks.push(
        <div
          key={dmKey}
          className="math-display"
          role="math"
          aria-label={displayMath.raw}
        >
          {renderMathExpression(displayMath.body, dmKey, true)}
        </div>,
      );
      if (displayMath.trailing) {
        const tailKey = `dm-tail-${blockKey++}`;
        blocks.push(
          <p key={tailKey}>
            {renderInline(displayMath.trailing, opts, indexMap, tailKey)}
          </p>,
        );
      }
      i = displayMath.nextIndex;
      continue;
    }

    const headingMatch = HEADING_LINE_RE.exec(line);
    if (headingMatch) {
      const level = headingMatch[1].length;
      const hKey = `h-${blockKey++}`;
      const children = renderInline(headingMatch[2], opts, indexMap, hKey);
      blocks.push(level >= 4 ? <h4 key={hKey}>{children}</h4> : <h3 key={hKey}>{children}</h3>);
      i += 1;
      continue;
    }

    if (parseListLine(line)) {
      const listKey = `list-${blockKey++}`;
      const parsed = parseListBlock(lines, i, opts, indexMap, listKey);
      if (parsed.node) blocks.push(parsed.node);
      i = parsed.nextIndex;
      continue;
    }

    const paraLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !HEADING_LINE_RE.test(lines[i]) &&
      !parseListLine(lines[i]) &&
      !tryParseDisplayMathBlock(lines, i)
    ) {
      paraLines.push(lines[i]);
      i += 1;
    }

    const paraChildren: React.ReactNode[] = [];
    paraLines.forEach((pLine, idx) => {
      if (idx > 0) paraChildren.push(<br key={`br-${blockKey}-${idx}`} />);
      paraChildren.push(...renderInline(pLine, opts, indexMap, `p-${blockKey}-${idx}`));
    });
    blocks.push(<p key={`p-${blockKey++}`}>{paraChildren}</p>);
  }

  return <div className="prose">{blocks}</div>;
}
