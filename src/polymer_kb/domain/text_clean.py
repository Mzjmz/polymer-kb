"""Deterministic linear-time cleaning of MinerU OCR/layout artifacts.

Handles PDF private-use-area (PUA) and standard Unicode ligatures, bare
inline ``<sup>``/``<sub>`` tags outside LaTeX math spans, and Markdown ``\\*``
escapes while leaving ``$...$`` / ``$$...$$`` math formulas untouched.
"""

from __future__ import annotations

import re
from typing import Literal

__all__ = ["clean_mineru_text"]

TextCleanMode = Literal["storage", "search", "footnote"]

_SUP_PUA_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"<sup>\s*\ue103\s*</sup>", re.IGNORECASE), "fi"),
    (re.compile(r"<sup>\s*\ue104\s*</sup>", re.IGNORECASE), "fl"),
    (re.compile(r"<sup>\s*\ue09d\s*</sup>", re.IGNORECASE), "ft"),
)

_LIGATURE_TRANS = str.maketrans(
    {
        "\ue103": "fi",
        "\ue104": "fl",
        "\ue09d": "ft",
        "\uf02a": "*",
        "\ufb00": "ff",
        "\ufb01": "fi",
        "\ufb02": "fl",
        "\ufb03": "ffi",
        "\ufb04": "ffl",
        "\ufb05": "st",
        "\ufb06": "st",
    }
)

_SUP_MAP: dict[str, str] = {
    "0": "⁰",
    "1": "¹",
    "2": "²",
    "3": "³",
    "4": "⁴",
    "5": "⁵",
    "6": "⁶",
    "7": "⁷",
    "8": "⁸",
    "9": "⁹",
    "+": "⁺",
    "-": "⁻",
    "\u2212": "⁻",
    "\u2013": "⁻",
    "(": "⁽",
    ")": "⁾",
    "n": "ⁿ",
    "i": "ⁱ",
}
_SUP_PASSTHROUGH = frozenset({",", "*", "†", "‡"})

_SUB_MAP: dict[str, str] = {
    "0": "₀",
    "1": "₁",
    "2": "₂",
    "3": "₃",
    "4": "₄",
    "5": "₅",
    "6": "₆",
    "7": "₇",
    "8": "₈",
    "9": "₉",
    "+": "₊",
    "-": "₋",
    "\u2212": "₋",
    "\u2013": "₋",
    "(": "₍",
    ")": "₎",
    "a": "ₐ",
    "e": "ₑ",
    "h": "ₕ",
    "i": "ᵢ",
    "j": "ⱼ",
    "k": "ₖ",
    "l": "ₗ",
    "m": "ₘ",
    "n": "ₙ",
    "o": "ₒ",
    "p": "ₚ",
    "r": "ᵣ",
    "s": "ₛ",
    "t": "ₜ",
    "u": "ᵤ",
    "v": "ᵥ",
    "x": "ₓ",
}
_SUB_PASSTHROUGH = frozenset({","})

_CITATION_SUP_RE = re.compile(r"^[0-9,\s*†‡+\-\u2212\u2013]+$")
_ORDINAL_SUP_RE = re.compile(r"^(?:st|nd|rd|th)$", re.IGNORECASE)
_BARE_SUP_SUB_RE = re.compile(r"<(sup|sub)>([^<]{0,80})</\1>", re.IGNORECASE)
_ESCAPED_STAR_RE = re.compile(r"\\\*")
_CURRENCY_START_RE = re.compile(
    r"^\d[\d.,]*(?:[kKmMbB])?(?:\s|$|<|[+\-–—~～;,/])"
)
_MATH_MARKER_CHARS = frozenset("\\_^={}")
_NOTE_PREFIX_RE = re.compile(
    r"^\s*(?:(?:notes?|footnotes?)\s*[:：]|注\s*[:：])\s*",
    re.IGNORECASE,
)
_CHEM_ELEMENTS = frozenset(
    {
        "H",
        "He",
        "Li",
        "Be",
        "B",
        "C",
        "N",
        "O",
        "F",
        "Ne",
        "Na",
        "Mg",
        "Al",
        "Si",
        "P",
        "S",
        "Cl",
        "Ar",
        "K",
        "Ca",
        "Sc",
        "Ti",
        "V",
        "Cr",
        "Mn",
        "Fe",
        "Co",
        "Ni",
        "Cu",
        "Zn",
        "Ga",
        "Ge",
        "As",
        "Se",
        "Br",
        "Kr",
        "Rb",
        "Sr",
        "Y",
        "Zr",
        "Nb",
        "Mo",
        "Ag",
        "Cd",
        "In",
        "Sn",
        "Sb",
        "Te",
        "I",
        "Xe",
        "Cs",
        "Ba",
        "La",
        "Ce",
        "Pt",
        "Au",
        "Hg",
        "Pb",
        "Bi",
    }
)
_CHEM_TAIL_RE = re.compile(r"(?:^|[^A-Za-z0-9])([A-Za-z]+)$")
_CHEM_ELEM_TOKEN_RE = re.compile(r"[A-Z][a-z]?")


def _is_escaped_at(text: str, idx: int) -> bool:
    """Return True when ``text[idx]`` is preceded by an odd number of backslashes."""

    backslashes = 0
    j = idx - 1
    while j >= 0 and text[j] == "\\":
        backslashes += 1
        j -= 1
    return (backslashes % 2) == 1


def _looks_like_currency_content(inner: str) -> bool:
    """Return True when inline ``$...$`` content looks like currency rather than math."""

    if not inner:
        return False
    if any(ch in _MATH_MARKER_CHARS for ch in inner):
        return False
    return _CURRENCY_START_RE.match(inner) is not None


def _unescape_markdown_stars(segment: str) -> str:
    """Unescape odd-backslash ``\\*`` outside math while preserving ``\\\\*``."""

    if r"\*" not in segment:
        return segment
    return _ESCAPED_STAR_RE.sub(
        lambda m: "*" if _is_escaped_at(segment, m.start() + 1) else m.group(0),
        segment,
    )


def _is_chem_sub_prefix(text: str, start: int) -> bool:
    """Return True when ``<sub>`` digits follow a chemical element run or closing bracket."""

    if start <= 0:
        return False
    if text[start - 1] in (")", "]"):
        return True
    tail = text[max(0, start - 20) : start]
    match = _CHEM_TAIL_RE.search(tail)
    if match is None:
        return False
    run = match.group(1)
    pos = 0
    while pos < len(run):
        elem = _CHEM_ELEM_TOKEN_RE.match(run, pos)
        if elem is None or elem.group(0) not in _CHEM_ELEMENTS:
            return False
        pos = elem.end()
    return pos > 0


def _split_math_spans(text: str) -> list[tuple[bool, str]]:
    """Split ``text`` into ``(is_math, segment)`` tuples in strictly O(n) time."""

    n = len(text)
    if "$" not in text:
        return [(False, text)]
    segments: list[tuple[bool, str]] = []
    plain_start = 0
    i = 0
    no_more_display = False

    while i < n:
        ch = text[i]
        if ch != "$":
            i += 1
            continue
        if _is_escaped_at(text, i):
            i += 1
            continue

        if i + 1 < n and text[i + 1] == "$":
            if no_more_display:
                i += 2
                continue
            j = i + 2
            close = -1
            while j + 1 < n:
                if text[j] == "$" and text[j + 1] == "$" and not _is_escaped_at(text, j):
                    close = j
                    break
                j += 1
            if close != -1:
                if i > plain_start:
                    segments.append((False, text[plain_start:i]))
                segments.append((True, text[i : close + 2]))
                i = close + 2
                plain_start = i
            else:
                no_more_display = True
                i += 2
            continue

        # Inline $...$ math span; stop at blank line so a stray '$' cannot
        # swallow subsequent paragraphs and scanning stays O(n).
        j = i + 1
        close = -1
        while j < n:
            cj = text[j]
            if cj == "\n" and j + 1 < n and text[j + 1] == "\n":
                break
            if cj == "$" and not _is_escaped_at(text, j):
                close = j
                break
            j += 1
        if close != -1:
            inner = text[i + 1 : close]
            if _looks_like_currency_content(inner):
                i += 1
                continue
            if i > plain_start:
                segments.append((False, text[plain_start:i]))
            segments.append((True, text[i : close + 1]))
            i = close + 1
            plain_start = i
        else:
            # No unescaped '$' before j (either '\n\n' or EOF).
            i = j + 1

    if plain_start < n:
        segments.append((False, text[plain_start:]))
    return segments


def _convert_script(
    inner: str,
    mapping: dict[str, str],
    passthrough: frozenset[str],
) -> str:
    stripped = inner.strip()
    if not stripped:
        return ""
    out: list[str] = []
    for ch in stripped:
        mapped = mapping.get(ch)
        if mapped is not None:
            out.append(mapped)
        elif ch in passthrough or ch.isspace():
            out.append(ch)
        else:
            return stripped
    return "".join(out)


def _clean_plain_segment(segment: str, mode: TextCleanMode, *, at_start: bool = True) -> str:
    text = _unescape_markdown_stars(segment)
    if "<" not in text:
        return text

    def _is_leading_sup(start: int) -> bool:
        nl = text.rfind("\n", 0, start)
        if nl >= 0:
            before = text[nl + 1 : start]
        elif at_start:
            before = text[:start]
        else:
            return False
        return not before.strip() or _NOTE_PREFIX_RE.fullmatch(before) is not None

    def _replace(match: re.Match[str]) -> str:
        tag = match.group(1).lower()
        inner = match.group(2)
        stripped = inner.strip()
        if not stripped:
            return ""
        start = match.start()
        end = match.end()
        left_is_alnum = start > 0 and text[start - 1].isalnum()
        right_is_alnum = end < len(text) and text[end].isalnum()

        if mode == "footnote":
            if tag == "sup" and _is_leading_sup(start) and right_is_alnum:
                return f"{stripped} "
            return stripped
        if mode == "search":
            if tag == "sup":
                if _CITATION_SUP_RE.match(stripped):
                    return " " if (left_is_alnum and right_is_alnum) else ""
                if _ORDINAL_SUP_RE.match(stripped) and start > 0 and text[start - 1].isdigit():
                    return f"{stripped} " if right_is_alnum else stripped
                prefix = " " if left_is_alnum else ""
                suffix = " " if right_is_alnum else ""
                return f"{prefix}{stripped}{suffix}"
            # tag == "sub"
            if stripped.isdigit() and _is_chem_sub_prefix(text, start):
                return stripped
            prefix = " " if left_is_alnum else ""
            suffix = " " if right_is_alnum else ""
            return f"{prefix}{stripped}{suffix}"
        # mode == "storage"
        if tag == "sup":
            rendered = _convert_script(inner, _SUP_MAP, _SUP_PASSTHROUGH)
            if _is_leading_sup(start) and right_is_alnum:
                return f"{rendered} "
            return rendered
        return _convert_script(inner, _SUB_MAP, _SUB_PASSTHROUGH)

    return _BARE_SUP_SUB_RE.sub(_replace, text)


def clean_mineru_text(
    text: str,
    *,
    mode: Literal["storage", "search", "footnote"] = "storage",
) -> str:
    """Clean MinerU PUA ligatures, bare ``<sup>``/``<sub>`` tags, and ``\\*`` escapes.

    Modes:
    - ``"storage"``: convert numeric/marker scripts to Unicode super/subscripts.
    - ``"search"``: drop pure citation superscripts and flatten subscripts to ASCII.
    - ``"footnote"``: strip tags to plain ASCII so footnote markers remain parseable.
    """

    if mode not in ("storage", "search", "footnote"):
        raise ValueError(f"unsupported clean_mineru_text mode: {mode!r}")
    if not text:
        return text

    cleaned = text
    if "\ue103" in cleaned or "\ue104" in cleaned or "\ue09d" in cleaned:
        for pattern, replacement in _SUP_PUA_PATTERNS:
            cleaned = pattern.sub(replacement, cleaned)
    cleaned = cleaned.translate(_LIGATURE_TRANS)

    if "$" not in cleaned:
        return _clean_plain_segment(cleaned, mode, at_start=True)

    parts: list[str] = []
    for idx, (is_math, segment) in enumerate(_split_math_spans(cleaned)):
        if is_math:
            parts.append(segment)
        else:
            parts.append(_clean_plain_segment(segment, mode, at_start=(idx == 0)))
    return "".join(parts)
