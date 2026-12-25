"""Safe scoped ``pg_trgm`` grade resolution for API and natural-language queries.

Centralizes:
1. ``SAVEPOINT``-protected ``fuzzy_search_grades_trgm`` execution with clean
   degradation when ``pg_trgm`` or PostgreSQL is unavailable.
2. Numeric-code-conserving safety verification (``trgm_candidate_is_safe``)
   that allows minor brand typos and OCR visual confusions (``1/I/l``, ``0/O``)
   while strictly refusing to conflate distinct grade codes such as
   ``2805`` vs ``2405``, ``101`` vs ``102``, or ``70G33`` vs ``70G33L``.
3. Natural-language candidate extraction (``extract_grade_query_candidates``)
   and scoped exact-miss-only lookup (``resolve_natural_language_grades``)
   used as a safe additive recall clue in ``HybridRetriever``.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from contextlib import suppress
from typing import Any

import psycopg

from polymer_kb.db.connection import connect
from polymer_kb.db.trgm_search import fuzzy_search_grades_trgm
from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.domain.identity import extract_exact_tokens

logger = logging.getLogger(__name__)

_TRGM_SAVEPOINT = "_polymer_kb_trgm_sp"
_EXACT_SAVEPOINT = "_polymer_kb_exact_grade_sp"

_TRADEMARK_MARKS = ("®", "™", "©")
_NUMERIC_GRADE_TOKEN_RE = re.compile(r"\b[A-Za-z0-9]*\d+[A-Za-z0-9]*\b")
_WORD_RE = re.compile(r"[A-Za-z0-9]+")
_BRAND_OCR_TOKEN_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]{2,}[A-Za-z]$")

# Candidate spans inside natural-language sentences:
# 1) Brand-like token followed by a numeric/alphanumeric grade code (plus
#    optional split trailing letter like "Zytel 70G33 L").
# 2) Standalone mixed letter+digit code like "70G33L" or "A3EG6".
_NL_BRAND_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"([A-Za-z][A-Za-z0-9]{2,24})"
    r"[\s\-]+"
    r"((?:[A-Za-z]{0,4}\d+[A-Za-z0-9\-]*)(?:\s+[A-Z](?![a-z/]))?)"
    r"(?![A-Za-z0-9])"
)
_SINGLE_LETTER_UNITS = frozenset({"C", "F", "K", "V", "W", "A", "M", "G", "X"})
_FILLER_CODE_RE = re.compile(r"^(?:gf|cf|md|mf)\d{1,2}$", re.IGNORECASE)
_NL_STANDALONE_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9/\-])"
    r"((?:\d+[A-Za-z]+[A-Za-z0-9]*)|(?:[A-Za-z]+\d+[A-Za-z0-9]*))"
    r"(?![A-Za-z0-9/\-])"
)

_STANDARD_WORDS = frozenset(
    {
        "iso",
        "astm",
        "iec",
        "din",
        "jis",
        "gb",
        "gbt",
        "ul",
        "en",
        "bs",
        "sae",
        "mil",
        "ieee",
    }
)
_UNIT_WORDS = frozenset(
    {
        "mpa",
        "gpa",
        "kpa",
        "pa",
        "kj",
        "j",
        "mm",
        "cm",
        "um",
        "nm",
        "m",
        "kg",
        "g",
        "mg",
        "wt",
        "vol",
        "phr",
        "hz",
        "khz",
        "mhz",
        "ghz",
        "min",
        "hr",
        "sec",
        "deg",
        "c",
        "k",
        "rh",
        "ppm",
        "bar",
        "psi",
        "ohm",
        "mol",
        "ml",
        "cc",
        "db",
        "kv",
        "mv",
        "v",
        "w",
    }
)
_NON_GRADE_BRAND_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "what",
        "how",
        "why",
        "when",
        "where",
        "which",
        "compare",
        "versus",
        "grade",
        "grades",
        "resin",
        "resins",
        "polymer",
        "plastic",
        "material",
        "film",
        "sheet",
        "fiber",
        "fibers",
        "temperature",
        "temp",
        "humidity",
        "thickness",
        "frequency",
        "load",
        "speed",
        "rate",
        "time",
        "type",
        "part",
        "table",
        "figure",
        "fig",
        "section",
        "page",
        "step",
        "run",
        "sample",
        "test",
        "class",
        "level",
        "method",
        "model",
        "version",
        "data",
        "tensile",
        "flexural",
        "impact",
        "strength",
        "modulus",
        "viscosity",
        "density",
        "rating",
        "flame",
        "under",
        "above",
        "below",
        "over",
        "than",
        "at",
        "in",
        "of",
        "to",
        "by",
        "on",
        "as",
        "or",
        "is",
        "are",
        "was",
        "were",
        "has",
        "have",
        "can",
        "may",
        "will",
        "not",
        "no",
        "all",
        "any",
        "both",
        "each",
        "more",
        "less",
        "most",
        "least",
        "high",
        "low",
        "dry",
        "wet",
        "neat",
        "pure",
        "about",
        "after",
        "before",
        "during",
        "between",
        "using",
        "into",
        "around",
        "value",
        "values",
    }
)
_POLYMER_FAMILY_KEYS = frozenset(f.casefold() for f in POLYMER_FAMILIES) | frozenset(
    {
        "pa66",
        "pa6",
        "pa11",
        "pa12",
        "pa46",
        "pa610",
        "pa612",
        "pa69",
        "pa1010",
        "pa1012",
        "pa1212",
        "pa4t",
        "pa410",
        "pa6t",
        "pa6i",
        "pbt",
        "pet",
        "petg",
        "rpet",
        "pla",
        "plla",
        "pdla",
        "peek",
        "pekk",
        "pvdf",
        "ptfe",
        "psu",
        "ppsu",
        "pes",
        "pei",
        "pps",
        "ppa",
        "pbi",
        "lcp",
        "pbat",
        "pbs",
        "abs",
        "san",
        "pom",
        "pmma",
        "ppo",
        "ppe",
        "epdm",
        "pdms",
        "hdpe",
        "ldpe",
        "lldpe",
        "uhmwpe",
        "tpu",
        "cfrp",
        "gfrp",
        "gf30",
        "gf15",
        "gf20",
        "gf35",
        "gf40",
        "cf30",
        "cf20",
        "cf40",
        "ul94",
        "v0",
        "v1",
        "v2",
        "5va",
        "5vb",
        "hb",
        "mwcnt",
        "mwcnts",
        "swcnt",
        "swcnts",
        "dwcnt",
        "dwcnts",
        "dopo",
        "tio2",
        "sio2",
        "al2o3",
        "tb4o7",
        "fe3o4",
        "fe2o3",
        "co2",
        "h2o",
        "nh2",
        "ch4",
        "n2",
        "o2",
        "no2",
        "so2",
        "so4",
        "po4",
        "caco3",
        "mgoh2",
        "aloh3",
        "zno",
    }
)
_CHEMICAL_FORMULA_RE = re.compile(
    r"^(?:(?:Al|Si|Ti|Fe|Zn|Mg|Ca|Cu|Ni|Co|Mn|Tb|La|Ce|Na|K|Li|B|C|N|O|P|S|F|Cl|Br|H)\d*){2,}$"
)
_EA_SCOPE_COL_SQL = """
SELECT EXISTS (
    SELECT 1
    FROM information_schema.columns
    WHERE table_schema = current_schema()
      AND table_name = 'entity_aliases'
      AND column_name = 'scope_tag'
) AS has_col
"""
_EXACT_GRADE_SQL = """
SELECT mg.grade_id, mg.canonical_grade, mg.polymer_family, mg.manufacturer
FROM material_grades mg
LEFT JOIN entity_aliases ea
  ON ea.grade_id = mg.grade_id AND ea.approved IS TRUE{alias_scope_clause}
WHERE (
    LOWER(BTRIM(mg.canonical_grade)) = LOWER(BTRIM(%(cand)s))
    OR LOWER(BTRIM(COALESCE(ea.alias_text, ''))) = LOWER(BTRIM(%(cand)s))
)
AND (
    EXISTS (
        SELECT 1 FROM material_properties mp
        JOIN raw_documents rd ON rd.doc_id = mp.doc_id
        WHERE mp.grade_id = mg.grade_id AND rd.scope_tag = %(scope_tag)s
    )
    {er_clause}
)
LIMIT 1
"""


def _compact_grade_text(value: str) -> str:
    text = value
    for mark in _TRADEMARK_MARKS:
        text = text.replace(mark, "")
    return "".join(text.casefold().split())


def _visual_skeleton(word: str) -> str:
    """Fold common OCR/visual confusions (``1/I/l -> l``, ``0/O -> o``)."""

    return word.casefold().replace("1", "l").replace("i", "l").replace("0", "o")


def _edit_distance_le_one(left: str, right: str) -> bool:
    """Return True iff Levenshtein edit distance between two strings is <= 1."""

    if left == right:
        return True
    len_l, len_r = len(left), len(right)
    if abs(len_l - len_r) > 1:
        return False
    if len_l == len_r:
        diffs = 0
        for a, b in zip(left, right, strict=True):
            if a != b:
                diffs += 1
                if diffs > 1:
                    return False
        return True
    shorter, longer = (left, right) if len_l < len_r else (right, left)
    i = j = 0
    diffs = 0
    while i < len(shorter) and j < len(longer):
        if shorter[i] == longer[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
    return True


def _is_ocr_brand_match(token: str, candidate_words: frozenset[str]) -> bool:
    """True when ``token`` is a brand word with an embedded ``1``/``0`` OCR typo.

    Only applies to words of length >= 4 starting and ending with ASCII letters
    whose digits are exclusively ``0`` or ``1`` flanked by letters, AND whose
    visual skeleton strictly matches an alpha word in the candidate grade name.
    Grade codes like ``70G33L``, ``A3EG6``, ``E130i``, ``2805``, ``2405`` never
    satisfy this rule.
    """

    if not _BRAND_OCR_TOKEN_RE.fullmatch(token):
        return False
    digits = [ch for ch in token if ch.isdigit()]
    if not digits or len(digits) > 2 or any(ch not in {"0", "1"} for ch in digits):
        return False
    skel = _visual_skeleton(token)
    for cand in candidate_words:
        if cand.isalpha() and len(cand) >= 4 and _visual_skeleton(cand) == skel:
            return True
    return False


def _alpha_brand_words(value: str) -> frozenset[str]:
    return frozenset(
        tok.casefold()
        for tok in _WORD_RE.findall(value)
        if tok.isalpha() and len(tok) >= 3
    )


def _brand_words_compatible(query_text: str, candidate_text: str) -> bool:
    """True when query alpha brand tokens plausibly match candidate brand tokens."""

    q_words = [
        tok
        for tok in _WORD_RE.findall(query_text)
        if len(tok) >= 3 and (tok.isalpha() or _BRAND_OCR_TOKEN_RE.fullmatch(tok))
    ]
    if not q_words:
        return True
    c_alpha = _alpha_brand_words(candidate_text)
    if not c_alpha:
        return False
    for qw in q_words:
        ql = qw.casefold()
        q_skel = _visual_skeleton(qw)
        matched = False
        for cw in c_alpha:
            if ql == cw or q_skel == _visual_skeleton(cw):
                matched = True
                break
            if len(ql) >= 5 and len(cw) >= 5 and _edit_distance_le_one(ql, cw):
                matched = True
                break
        if matched:
            return True
    return False


def _grade_code_tokens(
    value: str,
    *,
    ignore_ocr_brand_for: frozenset[str] = frozenset(),
) -> frozenset[str]:
    codes: set[str] = set()
    for token in extract_exact_tokens(value):
        if len(token) >= 2 and any(ch.isdigit() for ch in token):
            if ignore_ocr_brand_for and _is_ocr_brand_match(token, ignore_ocr_brand_for):
                continue
            codes.add(token.casefold())
    for match in _NUMERIC_GRADE_TOKEN_RE.findall(value):
        if len(match) >= 2 and any(ch.isdigit() for ch in match):
            if ignore_ocr_brand_for and _is_ocr_brand_match(match, ignore_ocr_brand_for):
                continue
            codes.add(match.casefold())
    return frozenset(codes)


def trgm_candidate_is_safe(
    query_text: str,
    canonical_grade: str,
    matched_text: str,
    *,
    require_brand_match: bool = False,
) -> bool:
    """Allow fuzzy typo/OCR matches without conflating distinct grade codes."""

    q_compact = _compact_grade_text(query_text)
    if q_compact and q_compact == _compact_grade_text(canonical_grade):
        return True

    m_alpha = _alpha_brand_words(matched_text)
    c_alpha = _alpha_brand_words(canonical_grade)
    all_cand_alpha = m_alpha | c_alpha

    q_codes = _grade_code_tokens(query_text, ignore_ocr_brand_for=all_cand_alpha)
    m_codes = _grade_code_tokens(matched_text)
    c_codes = _grade_code_tokens(canonical_grade)

    if q_compact and q_compact == _compact_grade_text(matched_text) and (q_codes or not c_codes):
        return True

    if q_codes:
        codes_ok = q_codes == m_codes or q_codes == c_codes
        if not codes_ok:
            return False
        if require_brand_match:
            return _brand_words_compatible(query_text, matched_text) or _brand_words_compatible(
                query_text, canonical_grade
            )
        return True
    return not m_codes and not c_codes


def safe_trgm_fallback(
    conn: Any,
    query_text: str,
    *,
    scope_tag: str,
    polymer_family: str | None = None,
    manufacturer: str | None = None,
    limit: int = 10,
    min_similarity: float = 0.25,
) -> list[dict[str, Any]]:
    """Run ``fuzzy_search_grades_trgm`` inside a ``SAVEPOINT`` when supported."""

    savepoint = _TRGM_SAVEPOINT
    use_savepoint = False
    try:
        conn.execute(f"SAVEPOINT {savepoint}")
        use_savepoint = True
    except (psycopg.OperationalError, psycopg.ProgrammingError, AttributeError):
        use_savepoint = False
    try:
        rows = fuzzy_search_grades_trgm(
            conn,
            query_text,
            scope_tag=scope_tag,
            polymer_family=polymer_family,
            manufacturer=manufacturer,
            limit=limit,
            min_similarity=min_similarity,
        )
    except (
        psycopg.errors.UndefinedFunction,
        psycopg.OperationalError,
        psycopg.ProgrammingError,
    ):
        if use_savepoint:
            with suppress(Exception):
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        return []
    except Exception as exc:  # noqa: BLE001 - safe degradation on unexpected DB issues
        if use_savepoint:
            with suppress(Exception):
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        logger.debug("trgm fallback skipped: %s", exc)
        return []
    if use_savepoint:
        with suppress(Exception):
            conn.execute(f"RELEASE SAVEPOINT {savepoint}")
    return rows


def _is_noise_code_token(token: str) -> bool:
    low = token.casefold()
    if low in _POLYMER_FAMILY_KEYS or low in _STANDARD_WORDS or low in _UNIT_WORDS:
        return True
    if _FILLER_CODE_RE.fullmatch(token):
        return True
    if _UNIT_WORDS and any(low.endswith(u) and low[: -len(u)].replace(".", "").isdigit() for u in _UNIT_WORDS):
        return True
    if _CHEMICAL_FORMULA_RE.fullmatch(token):
        # Avoid common inorganic/reagent formulas (Tb4O7, TiO2, Al2O3, CO2, H2O).
        return True
    return bool(re.fullmatch(r"(?:19|20)\d{2}", token))


def _is_plausible_brand_word(word: str) -> bool:
    low = word.casefold()
    if len(low) < 3:
        return False
    if low in _NON_GRADE_BRAND_STOPWORDS or low in _STANDARD_WORDS or low in _UNIT_WORDS:
        return False
    return low not in _POLYMER_FAMILY_KEYS


def extract_grade_query_candidates(
    query_text: str,
    *,
    max_candidates: int = 4,
) -> list[str]:
    """Extract suspected commercial grade spans from a natural-language query.

    Returns deduplicated spans (e.g. ``['ZyteI 70G33L']``, ``['Makro1on 2805']``,
    ``['Ultramld A3EG6']``, ``['Zytel 70G33 L']``). Returns ``[]`` for generic
    polymer prose with no suspected commercial grade tokens so ``pg_trgm`` is
    never called unnecessarily.
    """

    if not isinstance(query_text, str) or not query_text.strip() or max_candidates <= 0:
        return []

    candidates: list[str] = []
    seen_compact: set[str] = set()
    covered_spans: list[tuple[int, int]] = []

    def _add(span: str, start: int, end: int) -> None:
        cleaned = " ".join(span.split()).strip(".,;:!?()[]{}'\"")
        key = _compact_grade_text(cleaned)
        if not cleaned or not key or key in seen_compact:
            return
        seen_compact.add(key)
        candidates.append(cleaned)
        covered_spans.append((start, end))

    for match in _NL_BRAND_CODE_RE.finditer(query_text):
        brand = match.group(1)
        code = match.group(2)
        if not _is_plausible_brand_word(brand):
            continue
        code_parts = code.split()
        if len(code_parts) == 2 and code_parts[1].upper() in _SINGLE_LETTER_UNITS:
            code = code_parts[0]
        code_first = code.split()[0]
        if _is_noise_code_token(code_first):
            continue
        # Reject bare 1-2 digit prose numbers after generic words (already filtered),
        # and require >= 3 chars for pure numeric grade codes (e.g. 2805, 101).
        if code_first.isdigit() and len(code_first) < 3:
            continue
        if len(code_first) < 2:
            continue
        span = f"{brand} {code}"
        _add(span, match.start(), match.end())
        if len(candidates) >= max_candidates:
            return candidates

    for match in _NL_STANDALONE_CODE_RE.finditer(query_text):
        start, end = match.start(), match.end()
        if any(s <= start and end <= e for s, e in covered_spans):
            continue
        tok = match.group(1)
        if len(tok) < 4 or _is_noise_code_token(tok):
            continue
        # Standalone OCR-brand-only tokens without a grade code are skipped here.
        if _BRAND_OCR_TOKEN_RE.fullmatch(tok) and not any(ch.isdigit() for ch in tok):
            continue
        if not (any(ch.isdigit() for ch in tok) and any(ch.isalpha() for ch in tok)):
            continue
        # Require at least 2 digits or length >= 5 for standalone codes to avoid noise (e.g. "p10", "v2", "T10").
        digit_count = sum(ch.isdigit() for ch in tok)
        if digit_count < 2 and len(tok) < 5:
            continue
        _add(tok, start, end)
        if len(candidates) >= max_candidates:
            return candidates

    return candidates


def _has_entity_alias_scope_column(conn: Any) -> bool:
    """Safely detect ``entity_aliases.scope_tag`` without leaving IDLE connections open."""

    if not callable(getattr(conn, "execute", None)):
        return False
    info = getattr(conn, "info", None)
    tx_status = getattr(info, "transaction_status", None)
    autocommit = bool(getattr(conn, "autocommit", False))
    status_name = (
        str(getattr(tx_status, "name", tx_status)).upper()
        if tx_status is not None
        else ""
    )
    was_idle = status_name == "IDLE"
    use_sp = status_name == "INTRANS"
    savepoint = "_polymer_kb_ea_scope_sp"
    try:
        if use_sp:
            conn.execute(f"SAVEPOINT {savepoint}")
        cur = conn.execute(_EA_SCOPE_COL_SQL)
        row = cur.fetchone() if cur is not None and callable(getattr(cur, "fetchone", None)) else None
        raw: Any = None
        if isinstance(row, Mapping):
            if "has_col" in row:
                raw = row["has_col"]
            elif "exists" in row:
                raw = row["exists"]
        elif isinstance(row, (tuple, list)) and row:
            raw = row[0]
        exists = raw if isinstance(raw, bool) else False
        if use_sp:
            with suppress(Exception):
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return exists
    except Exception:  # noqa: BLE001 - safe fallback to pre-009 compatibility
        if use_sp:
            with suppress(Exception):
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return False


def _has_exact_scoped_grade(
    conn: Any,
    candidate: str,
    *,
    scope_tag: str,
    has_experiment_runs: bool,
    has_alias_scope: bool = False,
) -> bool:
    """Return True iff ``candidate`` exactly matches an in-scope grade or approved alias."""

    alias_scope_clause = " AND ea.scope_tag = %(scope_tag)s" if has_alias_scope else ""
    er_clause = ""
    if has_experiment_runs:
        er_clause = (
            "OR EXISTS ("
            "SELECT 1 FROM experiment_runs er "
            "JOIN raw_documents rd ON rd.doc_id = er.doc_id "
            "WHERE er.grade_id = mg.grade_id AND rd.scope_tag = %(scope_tag)s"
            ")"
        )
    sql = _EXACT_GRADE_SQL.format(
        alias_scope_clause=alias_scope_clause,
        er_clause=er_clause,
    )
    use_sp = False
    try:
        conn.execute(f"SAVEPOINT {_EXACT_SAVEPOINT}")
        use_sp = True
    except (psycopg.OperationalError, psycopg.ProgrammingError, AttributeError):
        use_sp = False
    try:
        row = conn.execute(sql, {"cand": candidate, "scope_tag": scope_tag}).fetchone()
        found = row is not None
    except Exception as exc:  # noqa: BLE001 - safe degradation with savepoint rollback
        if use_sp:
            with suppress(Exception):
                conn.execute(f"ROLLBACK TO SAVEPOINT {_EXACT_SAVEPOINT}")
                conn.execute(f"RELEASE SAVEPOINT {_EXACT_SAVEPOINT}")
        logger.debug("exact scoped grade check skipped: %s", exc)
        return False
    if use_sp:
        with suppress(Exception):
            conn.execute(f"RELEASE SAVEPOINT {_EXACT_SAVEPOINT}")
    return found


def _has_experiment_runs_table(conn: Any) -> bool:
    """Safely detect ``experiment_runs`` without leaving IDLE connections open."""

    if not callable(getattr(conn, "execute", None)):
        return False
    info = getattr(conn, "info", None)
    tx_status = getattr(info, "transaction_status", None)
    autocommit = bool(getattr(conn, "autocommit", False))
    status_name = (
        str(getattr(tx_status, "name", tx_status)).upper()
        if tx_status is not None
        else ""
    )
    was_idle = status_name == "IDLE"
    use_sp = status_name == "INTRANS"
    savepoint = "_polymer_kb_has_er_sp"
    try:
        if use_sp:
            conn.execute(f"SAVEPOINT {savepoint}")
        cur = conn.execute("SELECT to_regclass('experiment_runs') IS NOT NULL")
        row = cur.fetchone() if cur is not None and callable(getattr(cur, "fetchone", None)) else None
        raw: Any = None
        if isinstance(row, Mapping):
            raw = next(iter(row.values()), None)
        elif isinstance(row, (tuple, list)) and row:
            raw = row[0]
        exists = bool(raw)
        if use_sp:
            with suppress(Exception):
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return exists
    except Exception:  # noqa: BLE001 - treat missing metadata as False
        if use_sp:
            with suppress(Exception):
                conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        elif was_idle and not autocommit:
            with suppress(Exception):
                conn.rollback()
        return False


def _resolve_on_conn(
    conn: Any,
    query_text: str,
    candidates: list[str],
    *,
    scope_tag: str,
    limit: int,
    min_similarity: float,
) -> list[dict[str, Any]]:
    has_exp_runs = _has_experiment_runs_table(conn)
    has_alias_scope = _has_entity_alias_scope_column(conn)
    best_by_id: dict[str, dict[str, Any]] = {}
    for span in candidates:
        if _has_exact_scoped_grade(
            conn,
            span,
            scope_tag=scope_tag,
            has_experiment_runs=has_exp_runs,
            has_alias_scope=has_alias_scope,
        ):
            continue
        rows = safe_trgm_fallback(
            conn,
            span,
            scope_tag=scope_tag,
            limit=max(limit, 5),
            min_similarity=min_similarity,
        )
        for row in rows:
            gid = str(row.get("grade_id") or "")
            canonical = str(row.get("canonical_grade") or "")
            matched_text = str(row.get("matched_text") or canonical)
            if not gid or not canonical:
                continue
            if not trgm_candidate_is_safe(
                span,
                canonical,
                matched_text,
                require_brand_match=True,
            ):
                continue
            sim = float(row.get("similarity") or 0.0)
            prev = best_by_id.get(gid)
            if prev is None or sim > float(prev.get("similarity") or 0.0):
                best_by_id[gid] = {
                    **row,
                    "source_span": span,
                }
    ordered = sorted(
        best_by_id.values(),
        key=lambda item: (
            -float(item.get("similarity") or 0.0),
            str(item.get("canonical_grade") or ""),
            str(item.get("grade_id") or ""),
        ),
    )
    return ordered[:limit]


def resolve_natural_language_grades(
    query_text: str,
    *,
    conn: Any = None,
    database_url: str | None = None,
    scope_tag: str = "public",
    limit: int = 3,
    min_similarity: float = 0.45,
) -> list[dict[str, Any]]:
    """Resolve typo/OCR grade mentions in a natural-language query via ``pg_trgm``.

    Strict invariants:
    - Never runs when ``query_text`` has no suspected grade token(s).
    - Never runs ``pg_trgm`` for a span that already matches an exact in-scope
      canonical grade or approved alias.
    - Strictly enforces ``scope_tag`` isolation and numeric-code conservation.
    - Silently degrades to ``[]`` if DB/extension is unavailable or fails.
    """

    if not scope_tag or limit < 1:
        return []
    candidates = extract_grade_query_candidates(query_text)
    if not candidates:
        return []
    if conn is None and not database_url:
        return []
    try:
        if conn is not None:
            if not callable(getattr(conn, "execute", None)):
                return []
            return _resolve_on_conn(
                conn,
                query_text,
                candidates,
                scope_tag=scope_tag,
                limit=limit,
                min_similarity=min_similarity,
            )
        with connect(database_url) as managed_conn:
            return _resolve_on_conn(
                managed_conn,
                query_text,
                candidates,
                scope_tag=scope_tag,
                limit=limit,
                min_similarity=min_similarity,
            )
    except Exception as exc:  # noqa: BLE001 - NL fuzzy hint must never break retrieval
        logger.debug("natural-language trgm grade resolution skipped: %s", exc)
        return []


__all__ = [
    "extract_grade_query_candidates",
    "resolve_natural_language_grades",
    "safe_trgm_fallback",
    "trgm_candidate_is_safe",
]
