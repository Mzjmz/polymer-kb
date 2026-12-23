import React from "react";
import type { AnswerCitationPayload, EvidenceTarget } from "../api/types";
import { shortenFileName } from "./format";

export interface SafeMarkdownOptions {
  citations?: AnswerCitationPayload[];
  onOpenEvidence?: (target: EvidenceTarget) => void;
}

const CITATION_TOKEN_RE = /\[([^|\]]+)\|([^|\]]+)\|p\.(\d+)\]/g;
const INLINE_TOKEN_RE = /(\[[^|\]]+\|[^|\]]+\|p\.\d+\]|\*\*[^*\n]+\*\*|`[^`\n]+`)/g;

function renderInline(text: string, opts: SafeMarkdownOptions, keyPrefix: string): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  let lastIndex = 0;
  INLINE_TOKEN_RE.lastIndex = 0;

  let match: RegExpExecArray | null;
  let tokenIdx = 0;
  while ((match = INLINE_TOKEN_RE.exec(text)) !== null) {
    if (match.index > lastIndex) {
      nodes.push(text.slice(lastIndex, match.index));
    }
    const token = match[0];
    const key = `${keyPrefix}-${tokenIdx++}`;

    if (token.startsWith("**") && token.endsWith("**") && token.length > 4) {
      nodes.push(<strong key={key}>{token.slice(2, -2)}</strong>);
    } else if (token.startsWith("`") && token.endsWith("`") && token.length > 2) {
      nodes.push(<code key={key}>{token.slice(1, -1)}</code>);
    } else {
      CITATION_TOKEN_RE.lastIndex = 0;
      const citeMatch = CITATION_TOKEN_RE.exec(token);
      if (citeMatch) {
        const docId = citeMatch[1].trim();
        const blockId = citeMatch[2].trim();
        const pageNo = citeMatch[3];
        const pageNum = Number.parseInt(pageNo, 10);
        const meta = opts.citations?.find(
          (c) => c.block_id === blockId && c.doc_id === docId && c.page_no === pageNum,
        );
        const verified = meta ? meta.verified : false;
        const label = meta?.file_name ? shortenFileName(meta.file_name, 22) : shortenFileName(docId, 16);
        nodes.push(
          <button
            key={key}
            type="button"
            className={`cite-btn${verified ? "" : " cite-btn-unverified"}`}
            title={
              verified
                ? `点击核验原文：${docId} / ${blockId}（第 ${pageNo} 页）`
                : `未核验引用：${docId} / ${blockId}（第 ${pageNo} 页）— 请人工核对原文`
            }
            onClick={() =>
              opts.onOpenEvidence?.({
                blockId,
                titleHint: meta?.file_name ?? docId,
              })
            }
          >
            <span
              className={`dot ${verified ? "dot-ref" : "dot-warn"}`}
              aria-hidden="true"
            />
            <span>{label}</span>
            <span className="cite-pg mono">p.{pageNo}</span>
            {!verified && <span className="sr-only">（未核验）</span>}
          </button>,
        );
      } else {
        nodes.push(token);
      }
    }

    lastIndex = match.index + token.length;
  }

  if (lastIndex < text.length) {
    nodes.push(text.slice(lastIndex));
  }
  return nodes;
}

const BULLET_LINE_RE = /^\s*[-*•]\s+(.*)$/;
const ORDERED_LINE_RE = /^\s*\d+[.)]\s+(.*)$/;
const ONLY_PUNCT_RE = /^[\s。，；、,;:.!?！？·\-*•—–]+$/;
const ORPHAN_LEADING_PUNCT_RE = /^[；，,;、：:。]+\s*/;

function preprocessMarkdownLines(raw: string): string[] {
  const normalized = raw
    .replace(/\r\n/g, "\n")
    .replace(/(\[[^|\]]+\|[^|\]]+\|p\.\d+\])\s+([。；，、：！？])/g, "$1$2")
    .replace(/；。/g, "。")
    .replace(/，。/g, "。")
    .replace(/;\./g, ".");

  const rawLines = normalized.split("\n");
  const cleanedLines: string[] = [];

  for (const line of rawLines) {
    const trimmed = line.trim();
    if (!trimmed) {
      cleanedLines.push("");
      continue;
    }

    if (ONLY_PUNCT_RE.test(trimmed)) {
      continue;
    }

    const bulletMatch = BULLET_LINE_RE.exec(line);
    if (bulletMatch) {
      const content = bulletMatch[1].trim().replace(ORPHAN_LEADING_PUNCT_RE, "").trim();
      if (!content || ONLY_PUNCT_RE.test(content)) {
        continue;
      }
      cleanedLines.push(`- ${content}`);
      continue;
    }

    const orderedMatch = ORDERED_LINE_RE.exec(line);
    if (orderedMatch) {
      const prefix = line.slice(0, line.length - orderedMatch[1].length);
      const content = orderedMatch[1].trim().replace(ORPHAN_LEADING_PUNCT_RE, "").trim();
      if (!content || ONLY_PUNCT_RE.test(content)) {
        continue;
      }
      cleanedLines.push(`${prefix}${content}`);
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
    const bodyWithoutCites = match[1]
      .replace(CITATION_TOKEN_RE, "")
      .replace(/[\s。，；、,;:.!?！？·—–()（）[\]]+/g, "");
    return bodyWithoutCites.length > 0;
  });
}

/**
 * Pure React AST Markdown renderer.
 * Supports: paragraphs, **bold**, `inline code`, bullet lists, numbered lists,
 * and clickable [doc_id|block_id|p.N] citation chips.
 * All unknown HTML/script text is rendered strictly as escaped text nodes.
 */
export function renderSafeMarkdown(text: string, opts: SafeMarkdownOptions = {}): React.ReactNode {
  if (!text || !text.trim()) return null;

  const lines = preprocessMarkdownLines(text);
  const blocks: React.ReactNode[] = [];
  let i = 0;
  let blockKey = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }

    if (BULLET_LINE_RE.test(line)) {
      const items: React.ReactNode[] = [];
      let itemKey = 0;
      while (i < lines.length) {
        const m = BULLET_LINE_RE.exec(lines[i]);
        if (!m) break;
        items.push(<li key={`li-${blockKey}-${itemKey++}`}>{renderInline(m[1], opts, `ul-${blockKey}-${itemKey}`)}</li>);
        i += 1;
      }
      blocks.push(<ul key={`ul-${blockKey++}`}>{items}</ul>);
      continue;
    }

    if (ORDERED_LINE_RE.test(line)) {
      const items: React.ReactNode[] = [];
      let itemKey = 0;
      while (i < lines.length) {
        const m = ORDERED_LINE_RE.exec(lines[i]);
        if (!m) break;
        items.push(<li key={`oli-${blockKey}-${itemKey++}`}>{renderInline(m[1], opts, `ol-${blockKey}-${itemKey}`)}</li>);
        i += 1;
      }
      blocks.push(<ol key={`ol-${blockKey++}`}>{items}</ol>);
      continue;
    }

    const paraLines: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() !== "" &&
      !BULLET_LINE_RE.test(lines[i]) &&
      !ORDERED_LINE_RE.test(lines[i])
    ) {
      paraLines.push(lines[i]);
      i += 1;
    }

    const paraChildren: React.ReactNode[] = [];
    paraLines.forEach((pLine, idx) => {
      if (idx > 0) paraChildren.push(<br key={`br-${blockKey}-${idx}`} />);
      paraChildren.push(...renderInline(pLine, opts, `p-${blockKey}-${idx}`));
    });
    blocks.push(<p key={`p-${blockKey++}`}>{paraChildren}</p>);
  }

  return <div className="prose">{blocks}</div>;
}
