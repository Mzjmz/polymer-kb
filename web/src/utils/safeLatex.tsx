import React from "react";

export const MAX_MATH_DEPTH = 8;

const MAX_TOKENS_PER_EXPR = 2000;

const SYMBOL_MAP: Record<string, string> = {
  // Relations
  leqslant: "≤",
  leq: "≤",
  le: "≤",
  geqslant: "≥",
  geq: "≥",
  ge: "≥",
  neq: "≠",
  ne: "≠",
  approx: "≈",
  sim: "~",
  simeq: "≅",
  cong: "≅",
  equiv: "≡",
  propto: "∝",
  ll: "≪",
  gg: "≫",
  in: "∈",
  notin: "∉",
  subset: "⊂",
  subseteq: "⊆",

  // Operators & arrows
  times: "×",
  cdot: "·",
  pm: "±",
  mp: "∓",
  div: "÷",
  circ: "°",
  degree: "°",
  infty: "∞",
  partial: "∂",
  nabla: "∇",
  sum: "∑",
  prod: "∏",
  int: "∫",
  rightarrow: "→",
  to: "→",
  leftarrow: "←",
  leftrightarrow: "↔",
  Rightarrow: "⇒",
  rightleftharpoons: "⇌",
  uparrow: "↑",
  downarrow: "↓",
  prime: "′",
  dagger: "†",
  ddagger: "‡",
  ast: "*",
  star: "★",
  bullet: "•",
  dots: "…",
  ldots: "…",
  cdots: "…",
  angle: "∠",
  perp: "⊥",
  parallel: "∥",
  triangle: "Δ",
  AA: "Å",

  // Greek lowercase
  alpha: "α",
  beta: "β",
  gamma: "γ",
  delta: "δ",
  epsilon: "ϵ",
  varepsilon: "ε",
  zeta: "ζ",
  eta: "η",
  theta: "θ",
  vartheta: "ϑ",
  iota: "ι",
  kappa: "κ",
  lambda: "λ",
  mu: "μ",
  nu: "ν",
  xi: "ξ",
  omicron: "ο",
  pi: "π",
  varpi: "ϖ",
  rho: "ρ",
  varrho: "ϱ",
  sigma: "σ",
  varsigma: "ς",
  tau: "τ",
  upsilon: "υ",
  phi: "ϕ",
  varphi: "φ",
  chi: "χ",
  psi: "ψ",
  omega: "ω",

  // Greek uppercase
  Gamma: "Γ",
  Delta: "Δ",
  Theta: "Θ",
  Lambda: "Λ",
  Xi: "Ξ",
  Pi: "Π",
  Sigma: "Σ",
  Upsilon: "Υ",
  Phi: "Φ",
  Psi: "Ψ",
  Omega: "Ω",
};

const DELIMITER_MODIFIERS = new Set([
  "left",
  "right",
  "big",
  "Big",
  "bigg",
  "Bigg",
  "bigl",
  "bigr",
  "Bigl",
  "Bigr",
  "biggl",
  "biggr",
  "Biggl",
  "Biggr",
]);

const RM_COMMANDS = new Set(["mathrm", "text", "textrm", "operatorname"]);
const BOLD_COMMANDS = new Set(["mathbf", "textbf", "boldsymbol"]);
const ITALIC_COMMANDS = new Set(["mathit", "textit"]);
const OVERLINE_COMMANDS = new Set(["overline", "bar"]);
const FRAC_COMMANDS = new Set(["frac", "dfrac", "tfrac"]);

const COMBINING_ACCENTS: Record<string, string> = {
  hat: "\u0302",
  tilde: "\u0303",
  vec: "\u20D7",
};

const SPACE_COMMANDS: Record<string, string> = {
  ",": "\u2009",
  ";": "\u2005",
  ":": "\u2005",
  quad: "\u2003",
  qquad: "\u2003\u2003",
  " ": " ",
  "!": "",
};

const ESCAPED_CHARS: Record<string, string> = {
  "%": "%",
  _: "_",
  "{": "{",
  "}": "}",
  $: "$",
  "&": "&",
  "#": "#",
  "~": "~",
};

const MATH_COMMAND_RE = /\\[A-Za-z]+/;
const MATH_STRUCT_RE = /[_^={}*+<>/]/;
const CURRENCY_PROSE_RE = /^\d[\d.,]*\s+[A-Za-z]{2,}\b/;
const CURRENCY_LEADING_VALUE_RE = /^\d[\d.,]*(?:[kKmMbB])?(?:\s|$|<|[+\-–—~～;,/])/;
const SIMPLE_SINGLE_TOKEN_RE = /^[A-Za-z]$/;

const INLINE_SCRIPT_TAG_STICKY_RE = /<(sup|sub)>([^<>\n]{1,80})<\/\1>/iy;

/**
 * Pure pre-normalization for RSC/MinerU Private Use Area and standard Unicode ligatures
 * before inline tag and math parsing.
 */
export function normalizeLigatures(text: string): string {
  if (!text) return text;
  return text
    .replace(/<sup>\s*\ue103\s*<\/sup>/gi, "fi")
    .replace(/<sup>\s*\ue104\s*<\/sup>/gi, "fl")
    .replace(/<sup>\s*\ue09d\s*<\/sup>/gi, "ft")
    .replace(/\ue103/g, "fi")
    .replace(/\ue104/g, "fl")
    .replace(/\ue09d/g, "ft")
    .replace(/\uf02a/g, "*")
    .replace(/\ufb00/g, "ff")
    .replace(/\ufb01/g, "fi")
    .replace(/\ufb02/g, "fl")
    .replace(/\ufb03/g, "ffi")
    .replace(/\ufb04/g, "ffl")
    .replace(/[\ufb05\ufb06]/g, "st");
}

/**
 * Plain-string unit normalization for contexts that require a plain string
 * (e.g. before footnote marker deduplication on table cells).
 * Converts unambiguous unit notations (e.g. `$g/cm^{3}$`, `g/cm3`, `kJ/m2`, `degC`, `Ohm*cm`)
 * into clean Unicode while preserving general LaTeX `$...$` formulas for `renderSafeLatex`.
 */
export function formatUnitDisplayText(text: string): string {
  if (!text) return text;
  return text
    .replace(/\\~/g, "~")
    .replace(/\$\s*((?:g|kg)\/cm|kg\/m|m|cm|mm)\s*\^\s*(?:\{\s*3\s*\}|3)\s*\$/g, "$1³")
    .replace(/\$\s*(kJ\/m|J\/m|N\/mm|m|cm|mm)\s*\^\s*(?:\{\s*2\s*\}|2)\s*\$/g, "$1²")
    .replace(/\s*\$\s*\^\s*(?:\{\s*\\circ\s*\}|\\circ)\s*\$/g, "°")
    .replace(/\bg\/cm\s*\^\s*(?:\{\s*3\s*\}|3)/g, "g/cm³")
    .replace(/\bkJ\/m\s*\^\s*(?:\{\s*2\s*\}|2)/g, "kJ/m²")
    .replace(/\bg\/cm3\b/g, "g/cm³")
    .replace(/\bkJ\/m2\b/g, "kJ/m²")
    .replace(/\bdegC\b/g, "°C")
    .replace(/\bOhm\*cm\b/g, "Ω·cm");
}

export function isEscapedAt(text: string, index: number): boolean {
  let backslashes = 0;
  let i = index - 1;
  while (i >= 0 && text[i] === "\\") {
    backslashes += 1;
    i -= 1;
  }
  return backslashes % 2 === 1;
}

function looksLikeCurrencyContent(inner: string, charAfterClose: string): boolean {
  const trimmed = inner.trim();
  if (!trimmed) return true;
  if (
    MATH_COMMAND_RE.test(trimmed) ||
    trimmed.includes("\\") ||
    trimmed.includes("_") ||
    trimmed.includes("^") ||
    trimmed.includes("=") ||
    trimmed.includes("{") ||
    trimmed.includes("}")
  ) {
    return false;
  }
  if (charAfterClose >= "0" && charAfterClose <= "9") {
    // e.g. "$50 to $100", "$50 + $100", "$50~$100", "$50;$100", "$50k-$80k", "$50–$100"
    if (CURRENCY_LEADING_VALUE_RE.test(trimmed)) {
      return true;
    }
  }
  if (CURRENCY_PROSE_RE.test(trimmed)) {
    return true;
  }
  return false;
}

function allowsPaddedInlineMath(inner: string): boolean {
  const trimmed = inner.trim();
  if (!trimmed) return false;
  // Strip escaped literal currency dollars so `\$100` never masquerades as a LaTeX command,
  // and bare `<sup>`/`<sub>` tags so `"$50<sup>1</sup> to $100"` never masquerades as math.
  const cleaned = trimmed
    .replace(/\\\$/g, "")
    .replace(/<\/?(?:sup|sub)>/gi, "");
  if (MATH_COMMAND_RE.test(cleaned) || MATH_STRUCT_RE.test(cleaned)) {
    return true;
  }
  if (SIMPLE_SINGLE_TOKEN_RE.test(cleaned)) return true;
  return false;
}

export interface MathSpanMatch {
  kind: "display" | "inline";
  start: number;
  end: number;
  raw: string;
  body: string;
}

/**
 * Checks whether an inline `$...$` span starts at `start` in `text`.
 * Rejects escaped `\$`, blank-line crossings, unclosed `$`, and prose currency strings.
 */
export function matchInlineMathAt(text: string, start: number): MathSpanMatch | null {
  if (text[start] !== "$") return null;
  if (isEscapedAt(text, start)) return null;
  // Do not treat `$$` as an empty inline math span.
  if (text[start + 1] === "$") return null;

  let i = start + 1;
  const len = text.length;
  while (i < len) {
    const ch = text[i];
    if (ch === "\n") {
      // Do not cross blank lines.
      let j = i + 1;
      while (j < len && (text[j] === " " || text[j] === "\t" || text[j] === "\r")) {
        j += 1;
      }
      if (j < len && text[j] === "\n") {
        return null;
      }
      i += 1;
      continue;
    }
    if (ch === "$" && !isEscapedAt(text, i)) {
      if (text[i + 1] === "$") {
        // Encountered display delimiter before closing single `$`.
        return null;
      }
      const body = text.slice(start + 1, i);
      if (!body.trim()) return null;

      const hasLeadingSpace = /^\s/.test(body);
      const hasTrailingSpace = /\s$/.test(body);
      if ((hasLeadingSpace || hasTrailingSpace) && !allowsPaddedInlineMath(body)) {
        return null;
      }

      const charAfterClose = i + 1 < len ? text[i + 1] : "";
      if (looksLikeCurrencyContent(body, charAfterClose)) {
        return null;
      }

      return {
        kind: "inline",
        start,
        end: i + 1,
        raw: text.slice(start, i + 1),
        body,
      };
    }
    i += 1;
  }

  return null;
}

/**
 * Checks whether a display `$$...$$` span starts at `start` in `text`.
 */
export function matchDisplayMathAt(text: string, start: number): MathSpanMatch | null {
  if (text[start] !== "$" || text[start + 1] !== "$") return null;
  if (isEscapedAt(text, start)) return null;

  const closeIdx = findClosingDisplayDelimiter(text, start + 2);
  if (closeIdx === -1) return null;

  const body = text.slice(start + 2, closeIdx);
  if (!body.trim()) return null;

  return {
    kind: "display",
    start,
    end: closeIdx + 2,
    raw: text.slice(start, closeIdx + 2),
    body,
  };
}

function findClosingDisplayDelimiter(text: string, from: number): number {
  let i = from;
  const len = text.length;
  while (i < len - 1) {
    if (text[i] === "$" && text[i + 1] === "$" && !isEscapedAt(text, i)) {
      return i;
    }
    i += 1;
  }
  return -1;
}

interface ParseState {
  src: string;
  pos: number;
  display: boolean;
  steps: number;
  tag: string | null;
}

interface ParseOptions {
  depth: number;
  rm: boolean;
}

function hasOwn(obj: Record<string, string>, key: string): boolean {
  return Object.prototype.hasOwnProperty.call(obj, key);
}

function skipWhitespace(state: ParseState): void {
  while (state.pos < state.src.length && /\s/.test(state.src[state.pos])) {
    state.pos += 1;
  }
}

function readControlSequence(state: ParseState): string {
  // Assumes state.src[state.pos] === '\\'
  state.pos += 1;
  if (state.pos >= state.src.length) return "";
  const first = state.src[state.pos];
  if (/[A-Za-z]/.test(first)) {
    const start = state.pos;
    while (state.pos < state.src.length && /[A-Za-z]/.test(state.src[state.pos])) {
      state.pos += 1;
    }
    return state.src.slice(start, state.pos);
  }
  state.pos += 1;
  return first;
}

function readBracedSlice(state: ParseState): string | null {
  skipWhitespace(state);
  if (state.pos >= state.src.length || state.src[state.pos] !== "{") return null;
  state.pos += 1;
  const start = state.pos;
  let braceDepth = 1;
  while (state.pos < state.src.length && braceDepth > 0) {
    const ch = state.src[state.pos];
    if (ch === "\\" && state.pos + 1 < state.src.length) {
      state.pos += 2;
      continue;
    }
    if (ch === "{") braceDepth += 1;
    else if (ch === "}") braceDepth -= 1;
    if (braceDepth > 0) state.pos += 1;
  }
  if (braceDepth !== 0) {
    // Unclosed brace: take remaining slice safely without throwing.
    return state.src.slice(start);
  }
  const inner = state.src.slice(start, state.pos);
  state.pos += 1;
  return inner;
}

function readOptionalBracketSlice(state: ParseState): string | null {
  skipWhitespace(state);
  if (state.pos >= state.src.length || state.src[state.pos] !== "[") return null;
  state.pos += 1;
  const start = state.pos;
  let depth = 1;
  while (state.pos < state.src.length && depth > 0) {
    const ch = state.src[state.pos];
    if (ch === "\\" && state.pos + 1 < state.src.length) {
      state.pos += 2;
      continue;
    }
    if (ch === "[") depth += 1;
    else if (ch === "]") depth -= 1;
    if (depth > 0) state.pos += 1;
  }
  if (depth !== 0) {
    return state.src.slice(start);
  }
  const inner = state.src.slice(start, state.pos);
  state.pos += 1;
  return inner;
}

function readRawArgSlice(state: ParseState): string {
  skipWhitespace(state);
  if (state.pos >= state.src.length) return "";
  if (state.src[state.pos] === "{") {
    return readBracedSlice(state) ?? "";
  }
  if (state.src[state.pos] === "\\") {
    const start = state.pos;
    readControlSequence(state);
    return state.src.slice(start, state.pos);
  }
  const ch = state.src[state.pos];
  state.pos += 1;
  return ch;
}

function isDegreeOnlySlice(raw: string): boolean {
  const trimmed = raw.trim();
  return trimmed === "\\circ" || trimmed === "\\degree" || trimmed === "°";
}

function renderAccent(base: string, combining: string): string {
  if (!base) return combining;
  return `${base}${combining}`;
}

function parseSlice(
  slice: string,
  keyPrefix: string,
  display: boolean,
  opts: ParseOptions,
  parentSteps: number,
): { nodes: React.ReactNode[]; steps: number } {
  if (opts.depth >= MAX_MATH_DEPTH) {
    return { nodes: [slice], steps: parentSteps + 1 };
  }
  const subState: ParseState = { src: slice, pos: 0, display, steps: parentSteps, tag: null };
  const nodes = parseSequence(subState, keyPrefix, opts);
  return { nodes, steps: subState.steps };
}

function renderPlainArgAsString(slice: string): string {
  let out = "";
  const s: ParseState = { src: slice, pos: 0, display: false, steps: 0, tag: null };
  while (s.pos < s.src.length && s.steps < MAX_TOKENS_PER_EXPR) {
    s.steps += 1;
    const ch = s.src[s.pos];
    if (ch === "\\") {
      const cmd = readControlSequence(s);
      if (hasOwn(SYMBOL_MAP, cmd)) out += SYMBOL_MAP[cmd];
      else if (hasOwn(ESCAPED_CHARS, cmd)) out += ESCAPED_CHARS[cmd];
      else if (hasOwn(SPACE_COMMANDS, cmd)) out += SPACE_COMMANDS[cmd];
      else if (cmd) out += `\\${cmd}`;
      continue;
    }
    if (ch === "{" || ch === "}") {
      s.pos += 1;
      continue;
    }
    out += ch;
    s.pos += 1;
  }
  return out;
}

function parseAtom(
  state: ParseState,
  keyPrefix: string,
  opts: ParseOptions,
): React.ReactNode | null {
  if (state.pos >= state.src.length) return null;
  if (state.steps >= MAX_TOKENS_PER_EXPR) {
    const rest = state.src.slice(state.pos);
    state.pos = state.src.length;
    return rest;
  }
  state.steps += 1;

  const ch = state.src[state.pos];

  if (ch === "{") {
    const inner = readBracedSlice(state) ?? "";
    if (opts.depth >= MAX_MATH_DEPTH) {
      return inner;
    }
    const parsed = parseSlice(inner, `${keyPrefix}-g`, state.display, { depth: opts.depth + 1, rm: opts.rm }, state.steps);
    state.steps = parsed.steps;
    return parsed.nodes.length === 1 ? parsed.nodes[0] : <React.Fragment key={keyPrefix}>{parsed.nodes}</React.Fragment>;
  }

  if (ch === "\\") {
    const cmd = readControlSequence(state);
    if (!cmd) return "\\";

    if (cmd === "\\") {
      return state.display ? <br key={keyPrefix} /> : " ";
    }

    if (hasOwn(SPACE_COMMANDS, cmd)) {
      return SPACE_COMMANDS[cmd] || null;
    }

    if (hasOwn(ESCAPED_CHARS, cmd)) {
      return ESCAPED_CHARS[cmd];
    }

    if (DELIMITER_MODIFIERS.has(cmd)) {
      skipWhitespace(state);
      if (state.pos < state.src.length && state.src[state.pos] === ".") {
        // `\left.` and `\right.` produce an invisible delimiter.
        state.pos += 1;
        return null;
      }
      if (state.pos < state.src.length && state.src[state.pos] === "\\") {
        const nextPos = state.pos;
        const nextCmd = readControlSequence(state);
        if (nextCmd === "{" || nextCmd === "}" || nextCmd === "|") {
          return nextCmd === "|" ? "‖" : nextCmd;
        }
        state.pos = nextPos;
      }
      return null;
    }

    if (FRAC_COMMANDS.has(cmd)) {
      const numRaw = readRawArgSlice(state);
      const denRaw = readRawArgSlice(state);
      if (opts.depth >= MAX_MATH_DEPTH) {
        return `(${numRaw})/(${denRaw})`;
      }
      const num = parseSlice(numRaw, `${keyPrefix}-n`, state.display, { depth: opts.depth + 1, rm: opts.rm }, state.steps);
      state.steps = num.steps;
      const den = parseSlice(denRaw, `${keyPrefix}-d`, state.display, { depth: opts.depth + 1, rm: opts.rm }, state.steps);
      state.steps = den.steps;
      return (
        <span key={keyPrefix} className="math-frac">
          <span className="math-frac-num">{num.nodes}</span>
          <span className="math-frac-den">{den.nodes}</span>
        </span>
      );
    }

    if (cmd === "sqrt") {
      const idxRaw = readOptionalBracketSlice(state);
      const bodyRaw = readRawArgSlice(state);
      if (opts.depth >= MAX_MATH_DEPTH) {
        return idxRaw ? `√[${idxRaw}](${bodyRaw})` : `√(${bodyRaw})`;
      }
      let idxNodes: React.ReactNode[] | null = null;
      if (idxRaw !== null) {
        const idxParsed = parseSlice(idxRaw, `${keyPrefix}-i`, state.display, { depth: opts.depth + 1, rm: opts.rm }, state.steps);
        state.steps = idxParsed.steps;
        idxNodes = idxParsed.nodes;
      }
      const bodyParsed = parseSlice(bodyRaw, `${keyPrefix}-b`, state.display, { depth: opts.depth + 1, rm: opts.rm }, state.steps);
      state.steps = bodyParsed.steps;
      return (
        <span key={keyPrefix} className="math-sqrt">
          {idxNodes ? <sup className="math-sqrt-idx">{idxNodes}</sup> : null}
          <span className="math-sqrt-rad" aria-hidden="true">√</span>
          <span className="math-sqrt-body">{bodyParsed.nodes}</span>
        </span>
      );
    }

    if (RM_COMMANDS.has(cmd)) {
      const arg = readRawArgSlice(state);
      const parsed = parseSlice(arg, `${keyPrefix}-rm`, state.display, { depth: opts.depth + 1, rm: true }, state.steps);
      state.steps = parsed.steps;
      return (
        <span key={keyPrefix} className="math-rm">
          {parsed.nodes}
        </span>
      );
    }

    if (BOLD_COMMANDS.has(cmd)) {
      const arg = readRawArgSlice(state);
      const parsed = parseSlice(arg, `${keyPrefix}-bf`, state.display, { depth: opts.depth + 1, rm: true }, state.steps);
      state.steps = parsed.steps;
      return <strong key={keyPrefix}>{parsed.nodes}</strong>;
    }

    if (ITALIC_COMMANDS.has(cmd)) {
      const arg = readRawArgSlice(state);
      const parsed = parseSlice(arg, `${keyPrefix}-it`, state.display, { depth: opts.depth + 1, rm: true }, state.steps);
      state.steps = parsed.steps;
      return <em key={keyPrefix}>{parsed.nodes}</em>;
    }

    if (OVERLINE_COMMANDS.has(cmd)) {
      const arg = readRawArgSlice(state);
      const parsed = parseSlice(arg, `${keyPrefix}-ol`, state.display, { depth: opts.depth + 1, rm: opts.rm }, state.steps);
      state.steps = parsed.steps;
      return (
        <span key={keyPrefix} className="math-overline">
          {parsed.nodes}
        </span>
      );
    }

    if (hasOwn(COMBINING_ACCENTS, cmd)) {
      const arg = readRawArgSlice(state);
      const baseText = renderPlainArgAsString(arg);
      return renderAccent(baseText, COMBINING_ACCENTS[cmd]);
    }

    if (cmd === "tag") {
      skipWhitespace(state);
      let starred = false;
      if (state.pos < state.src.length && state.src[state.pos] === "*") {
        starred = true;
        state.pos += 1;
      }
      const tagRaw = readRawArgSlice(state);
      const tagText = renderPlainArgAsString(tagRaw).trim();
      if (tagText) {
        const formattedTag = starred ? tagText : `(${tagText})`;
        if (state.display) {
          state.tag = formattedTag;
          return null;
        }
        return ` ${formattedTag}`;
      }
      return null;
    }

    if (hasOwn(SYMBOL_MAP, cmd)) {
      return SYMBOL_MAP[cmd];
    }

    // Unknown command degrades safely to escaped literal text.
    return `\\${cmd}`;
  }

  if (/[A-Za-z]/.test(ch)) {
    const start = state.pos;
    while (state.pos < state.src.length && /[A-Za-z]/.test(state.src[state.pos])) {
      state.pos += 1;
    }
    const word = state.src.slice(start, state.pos);
    if (!opts.rm && word.length === 1) {
      return (
        <var key={keyPrefix} className="math-var">
          {word}
        </var>
      );
    }
    return word;
  }

  if (/[0-9]/.test(ch)) {
    const start = state.pos;
    while (state.pos < state.src.length && /[0-9.]/.test(state.src[state.pos])) {
      state.pos += 1;
    }
    return state.src.slice(start, state.pos);
  }

  if (ch === "}") {
    // Stray closing brace: consume safely.
    state.pos += 1;
    return "";
  }

  state.pos += 1;
  return ch;
}

function parseSequence(
  state: ParseState,
  keyPrefix: string,
  opts: ParseOptions,
): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  let idx = 0;

  while (state.pos < state.src.length && state.steps < MAX_TOKENS_PER_EXPR) {
    const ch = state.src[state.pos];
    if (/\s/.test(ch)) {
      while (state.pos < state.src.length && /\s/.test(state.src[state.pos])) {
        state.pos += 1;
      }
      if (nodes.length > 0 && state.pos < state.src.length) {
        nodes.push(" ");
      }
      continue;
    }

    const itemKey = `${keyPrefix}-${idx++}`;
    let base: React.ReactNode | null = null;
    if (ch !== "_" && ch !== "^") {
      base = parseAtom(state, itemKey, opts);
    }

    // Collect optional subscript and/or superscript in either order.
    let subRaw: string | null = null;
    let supRaw: string | null = null;

    while (state.pos < state.src.length) {
      const savedPos = state.pos;
      skipWhitespace(state);
      const next = state.src[state.pos];
      if (next === "_" && subRaw === null) {
        state.pos += 1;
        subRaw = readRawArgSlice(state);
        continue;
      }
      if (next === "^" && supRaw === null) {
        state.pos += 1;
        supRaw = readRawArgSlice(state);
        continue;
      }
      state.pos = savedPos;
      break;
    }

    if (base === null && subRaw === null && supRaw === null) {
      continue;
    }

    if (base !== null && base !== "") {
      nodes.push(base);
    }

    if (subRaw !== null && supRaw !== null) {
      const subParsed = parseSlice(subRaw, `${itemKey}-sub`, state.display, { depth: opts.depth + 1, rm: opts.rm }, state.steps);
      state.steps = subParsed.steps;
      const supNode = isDegreeOnlySlice(supRaw)
        ? "°"
        : (() => {
            const supParsed = parseSlice(supRaw, `${itemKey}-sup`, state.display, { depth: opts.depth + 1, rm: opts.rm }, state.steps);
            state.steps = supParsed.steps;
            return <sup className="math-sup">{supParsed.nodes}</sup>;
          })();
      if (typeof supNode === "string") {
        nodes.push(<sub key={`${itemKey}-sub`}>{subParsed.nodes}</sub>);
        nodes.push(supNode);
      } else {
        // DOM order sub then sup preserves readable textContent while column-reverse displays sup above sub.
        nodes.push(
          <span key={`${itemKey}-ss`} className="math-scripts">
            <sub className="math-sub">{subParsed.nodes}</sub>
            {supNode}
          </span>,
        );
      }
    } else if (subRaw !== null) {
      const subParsed = parseSlice(subRaw, `${itemKey}-sub`, state.display, { depth: opts.depth + 1, rm: opts.rm }, state.steps);
      state.steps = subParsed.steps;
      nodes.push(<sub key={`${itemKey}-sub`}>{subParsed.nodes}</sub>);
    } else if (supRaw !== null) {
      if (isDegreeOnlySlice(supRaw)) {
        nodes.push("°");
      } else {
        const supParsed = parseSlice(supRaw, `${itemKey}-sup`, state.display, { depth: opts.depth + 1, rm: opts.rm }, state.steps);
        state.steps = supParsed.steps;
        nodes.push(<sup key={`${itemKey}-sup`}>{supParsed.nodes}</sup>);
      }
    }
  }

  return nodes;
}

function parseMathWithTag(
  latex: string,
  keyPrefix: string,
  display: boolean,
): { nodes: React.ReactNode[]; tag: string | null } {
  if (!latex) return { nodes: [], tag: null };
  const state: ParseState = {
    src: normalizeLigatures(latex).trim(),
    pos: 0,
    display,
    steps: 0,
    tag: null,
  };
  const nodes = parseSequence(state, keyPrefix, { depth: 0, rm: false });
  if (state.tag) {
    while (nodes.length > 0 && typeof nodes[nodes.length - 1] === "string" && (nodes[nodes.length - 1] as string).trim() === "") {
      nodes.pop();
    }
  }
  return { nodes, tag: state.tag };
}

/**
 * Pure React recursive-descent parser for a single LaTeX math expression.
 * Bounded by `MAX_MATH_DEPTH` to prevent stack overflow on pathological nesting.
 */
export function renderMathExpression(
  latex: string,
  keyPrefix = "math",
  display = false,
): React.ReactNode {
  if (!latex) return null;
  const { nodes, tag } = parseMathWithTag(latex, keyPrefix, display);
  if (display && tag) {
    return (
      <>
        <span className="math-display-body">{nodes}</span>
        <span className="math-tag">{tag}</span>
      </>
    );
  }
  return nodes;
}

/**
 * Renders a display `$$...$$` math expression with `\tag`/`\tag*` extraction
 * and consistent `.math-display` / `.math-display.has-tag` container markup.
 * Use `as="span"` when embedding inside phrasing content such as `<p>`.
 */
export function renderDisplayMathBox(
  body: string,
  keyPrefix: string,
  ariaLabel?: string,
  as: "div" | "span" = "div",
): React.ReactNode {
  const { nodes, tag } = parseMathWithTag(body, keyPrefix, true);
  const className = tag ? "math-display has-tag" : "math-display";
  const children = tag ? (
    <>
      <span className="math-display-body">{nodes}</span>
      <span className="math-tag">{tag}</span>
    </>
  ) : (
    nodes
  );
  if (as === "span") {
    return (
      <span
        key={keyPrefix}
        className={className}
        role="math"
        aria-label={ariaLabel ?? body}
      >
        {children}
      </span>
    );
  }
  return (
    <div
      key={keyPrefix}
      className={className}
      role="math"
      aria-label={ariaLabel ?? body}
    >
      {children}
    </div>
  );
}

/**
 * Renders a plain-text segment (strictly outside math and code spans) with:
 * - PUA and standard Unicode ligature normalization (including `<sup>\ue104</sup>` -> `fl`)
 * - Unescaping of odd-backslash `\*` -> `*`
 * - Whitelisted bare `<sup>`/`<sub>` tags (all other HTML remains escaped text)
 */
export function renderPlainTextWithSafeTags(
  text: string,
  keyPrefix = "tx",
): React.ReactNode[] {
  if (!text) return [];
  const normalized = normalizeLigatures(text);
  const out: React.ReactNode[] = [];
  let buf = "";
  let i = 0;
  let partIdx = 0;
  const len = normalized.length;

  const flush = () => {
    if (buf) {
      out.push(buf);
      buf = "";
    }
  };

  while (i < len) {
    const ch = normalized[i];

    if (ch === "\\") {
      let end = i;
      while (end < len && normalized[end] === "\\") {
        end += 1;
      }
      if (end < len && normalized[end] === "*" && (end - i) % 2 === 1) {
        buf += normalized.slice(i, end - 1) + "*";
        i = end + 1;
        continue;
      }
      buf += normalized.slice(i, end);
      i = end;
      continue;
    }

    if (ch === "<") {
      INLINE_SCRIPT_TAG_STICKY_RE.lastIndex = i;
      const scriptMatch = INLINE_SCRIPT_TAG_STICKY_RE.exec(normalized);
      if (scriptMatch) {
        flush();
        const tagName = scriptMatch[1].toLowerCase();
        const inner = scriptMatch[2];
        const key = `${keyPrefix}-${tagName}-${partIdx++}`;
        out.push(
          tagName === "sup" ? (
            <sup key={key} className="text-sup">
              {inner}
            </sup>
          ) : (
            <sub key={key} className="text-sub">
              {inner}
            </sub>
          ),
        );
        i = INLINE_SCRIPT_TAG_STICKY_RE.lastIndex;
        continue;
      }
    }

    buf += ch;
    i += 1;
  }

  flush();
  return out;
}

/**
 * Renders mixed prose + display `$$...$$` + inline `$...$` LaTeX + whitelisted
 * bare `<sup>`/`<sub>` tags into pure React JSX.
 * Escaped `\$` renders as literal `$`, escaped `\*` renders as literal `*`.
 * Unclosed delimiters, currency strings, and non-whitelisted HTML degrade safely to text.
 */
export function renderSafeLatex(text: string, keyPrefix = "lx"): React.ReactNode {
  if (!text) return null;

  const normalized = normalizeLigatures(text.replace(/\r\n/g, "\n"));
  const out: React.ReactNode[] = [];
  let textBuf = "";
  let i = 0;
  let partIdx = 0;
  const len = normalized.length;

  const flushBuf = () => {
    if (textBuf) {
      out.push(textBuf);
      textBuf = "";
    }
  };

  while (i < len) {
    const ch = normalized[i];

    // Backslash runs before `$` or `*`: odd escapes `$`/`*` as literal, even emits literal backslashes.
    if (ch === "\\") {
      let end = i;
      while (end < len && normalized[end] === "\\") {
        end += 1;
      }
      if (end < len && normalized[end] === "$") {
        if (isEscapedAt(normalized, end)) {
          textBuf += normalized.slice(i, end - 1) + "$";
          i = end + 1;
        } else {
          textBuf += normalized.slice(i, end);
          i = end;
        }
        continue;
      }
      if (end < len && normalized[end] === "*" && (end - i) % 2 === 1) {
        textBuf += normalized.slice(i, end - 1) + "*";
        i = end + 1;
        continue;
      }
      if (end > i + 1) {
        textBuf += normalized.slice(i, end);
        i = end;
        continue;
      }
    }

    if (ch === "$") {
      const displayMatch = matchDisplayMathAt(normalized, i);
      if (displayMatch) {
        flushBuf();
        const key = `${keyPrefix}-dm-${partIdx++}`;
        out.push(renderDisplayMathBox(displayMatch.body, key, displayMatch.raw));
        i = displayMatch.end;
        continue;
      }

      const inlineMatch = matchInlineMathAt(normalized, i);
      if (inlineMatch) {
        flushBuf();
        const key = `${keyPrefix}-im-${partIdx++}`;
        out.push(
          <span key={key} className="math-inline" title={inlineMatch.raw}>
            {renderMathExpression(inlineMatch.body, key, false)}
          </span>,
        );
        i = inlineMatch.end;
        continue;
      }
    }

    if (ch === "<") {
      INLINE_SCRIPT_TAG_STICKY_RE.lastIndex = i;
      const scriptMatch = INLINE_SCRIPT_TAG_STICKY_RE.exec(normalized);
      if (scriptMatch) {
        flushBuf();
        const tagName = scriptMatch[1].toLowerCase();
        const inner = scriptMatch[2];
        const key = `${keyPrefix}-${tagName}-${partIdx++}`;
        out.push(
          tagName === "sup" ? (
            <sup key={key} className="text-sup">
              {inner}
            </sup>
          ) : (
            <sub key={key} className="text-sub">
              {inner}
            </sub>
          ),
        );
        i = INLINE_SCRIPT_TAG_STICKY_RE.lastIndex;
        continue;
      }
    }

    textBuf += ch;
    i += 1;
  }

  flushBuf();
  return out.length === 1 ? out[0] : out;
}
