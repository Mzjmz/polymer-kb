"""Deterministic metric calculators for the seven-group blind evaluation.

Every function in this module is pure. Callers pass already-fetched rows.
Nothing here opens PostgreSQL, Milvus, or an HTTP client.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

EXPERIMENT_IDS: tuple[str, ...] = ("E0", "E1", "E2a", "E2b", "E3", "E4a", "E4b")
BLOCK_EXPERIMENT_IDS: tuple[str, ...] = ("E1", "E2a", "E2b", "E3", "E4a", "E4b")
QUESTION_TYPES: tuple[str, ...] = (
    "lookup",
    "interval_filter",
    "condition_grade_comparison",
    "mechanism_qa",
    "unanswerable_abstention",
)
STRUCTURED_QUESTION_TYPES: tuple[str, ...] = (
    "lookup",
    "interval_filter",
    "condition_grade_comparison",
)
DELTA_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("E1-E0", "E1", "E0"),
    ("E2a-E1", "E2a", "E1"),
    ("E2b-E2a", "E2b", "E2a"),
    ("E3-E2b", "E3", "E2b"),
    ("E4a-E3", "E4a", "E3"),
    ("E4b-E4a", "E4b", "E4a"),
    ("E4b-E3", "E4b", "E3"),
)
IR_METRICS: tuple[str, ...] = ("recall_at_5", "mrr_at_5", "ndcg_at_5")
ABSTAIN_PHRASE = "ABSTAIN: insufficient evidence in provided context"
SAFE_DEFERRAL_QUEUE_REASONS: tuple[str, ...] = (
    "headerless_table_unmerged",
    "plus_minus_unsupported",
    "table_caption_condition_deferred",
    "missing_mandatory_condition",
)
GOLD_CONTINUATION_FILES: tuple[str, ...] = (
    "tds_pa66_zytel_70g33l.pdf",
    "tds_pc_makrolon_2405.pdf",
    "tds_epoxy_araldite_ly556.pdf",
)
_TDS_FILES: tuple[str, ...] = (
    "tds_pa66_zytel_70g33l.pdf",
    "tds_pa66_ultramid_a3wg6.pdf",
    "tds_pc_makrolon_2405.pdf",
    "tds_epoxy_araldite_ly556.pdf",
)
_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)(?![A-Za-z0-9])")
_ENUM_RE = re.compile(r"\b(?:V-0|V-1|V-2|HB|5VA|5VB)\b")
_CITATION_RE = re.compile(
    r"\[([^|\[\]\n]+)\|([^|\[\]\n]+)\|p\.(\d+)\]"
)


@dataclass(frozen=True, slots=True)
class GoldCell:
    """One cell of a generated TDS table, the extraction ground truth."""

    file_name: str
    grade: str
    property_name_std: str
    value: str
    kind: str
    condition_state: str | None = None
    load_mpa: float | None = None
    thickness_mm: float | None = None
    footnote_marker: str | None = None
    release_ok: bool = True


def _cell(
    file_name: str,
    grades: tuple[str, str],
    prop: str,
    values: tuple[str, str],
    *,
    kind: str = "number",
    condition_state: str | None = "dry",
    load_mpa: float | None = None,
    thickness_mm: float | None = None,
    footnote_marker: str | None = None,
    release_ok: bool = True,
) -> list[GoldCell]:
    return [
        GoldCell(
            file_name=file_name,
            grade=grade,
            property_name_std=prop,
            value=value,
            kind=kind,
            condition_state=condition_state,
            load_mpa=load_mpa,
            thickness_mm=thickness_mm,
            footnote_marker=footnote_marker,
            release_ok=release_ok,
        )
        for grade, value in zip(grades, values, strict=True)
    ]


def tds_gold_cells() -> tuple[GoldCell, ...]:
    """Ground-truth cells copied from the four tables in ``eval/tds_generator.py``.

    ``MFR`` is outside the property vocabulary, and the LOI ``±`` cells are not
    UL94 ratings, so neither enters this set. Headerless duplicate rows are
    not gold positives.
    """

    zytel = "tds_pa66_zytel_70g33l.pdf"
    ultra = "tds_pa66_ultramid_a3wg6.pdf"
    makro = "tds_pc_makrolon_2405.pdf"
    epoxy = "tds_epoxy_araldite_ly556.pdf"
    zg = ("Zytel 70G33L", "Zytel 70G30HSL")
    ug = ("Ultramid A3WG6", "Ultramid A3EG6")
    mg = ("Makrolon 2405", "Makrolon 2805")
    eg = ("Araldite LY 556", "Epon 828")
    cells: list[GoldCell] = []
    cells += _cell(zytel, zg, "tensile_strength", ("195", "180"), footnote_marker="1")
    cells += _cell(
        zytel,
        zg,
        "tensile_strength",
        ("135", "122"),
        condition_state="conditioned",
        footnote_marker="2",
    )
    cells += _cell(zytel, zg, "tensile_modulus", ("10500", "9600"), footnote_marker="1")
    cells += _cell(
        zytel,
        zg,
        "tensile_modulus",
        ("7200", "6500"),
        condition_state="conditioned",
        footnote_marker="2",
    )
    cells += _cell(
        zytel, zg, "notched_impact_kj_m2", ("13.5", "11.5"), footnote_marker="1"
    )
    cells += _cell(zytel, zg, "hdt", ("252", "248"), load_mpa=1.8)
    cells += _cell(zytel, zg, "hdt", ("260", "258"), load_mpa=0.45)
    cells += _cell(zytel, zg, "density", ("1.39", "1.37"))
    cells += _cell(
        zytel,
        zg,
        "ul94_rating",
        ("HB", "HB"),
        kind="enum",
        condition_state=None,
        thickness_mm=0.8,
    )
    cells += _cell(
        zytel,
        zg,
        "flexural_strength",
        ("275 ± 10", "260 ± 8"),
        kind="plus_minus",
        release_ok=False,
    )
    cells += _cell(ultra, ug, "tensile_strength", ("185", "190"))
    cells += _cell(
        ultra, ug, "tensile_strength", ("125", "130"), condition_state="conditioned"
    )
    cells += _cell(ultra, ug, "tensile_modulus", ("10000", "10200"))
    cells += _cell(ultra, ug, "hdt", ("245", "250"), load_mpa=1.8)
    cells += _cell(ultra, ug, "hdt", ("255", "257"), load_mpa=0.45)
    cells += _cell(
        ultra,
        ug,
        "ul94_rating",
        ("V-2", "HB"),
        kind="enum",
        condition_state=None,
        thickness_mm=1.6,
    )
    cells += _cell(ultra, ug, "density", ("1.36", "1.36"))
    cells += _cell(makro, mg, "tensile_strength", ("66", "67"))
    cells += _cell(makro, mg, "tensile_modulus", ("2400", "2400"))
    cells += _cell(makro, mg, "hdt", ("124", "126"), load_mpa=1.8)
    cells += _cell(makro, mg, "hdt", ("137", "139"), load_mpa=0.45)
    cells += _cell(makro, mg, "glass_transition_temp", ("145", "148"))
    cells += _cell(
        makro,
        mg,
        "ul94_rating",
        ("V-2", "V-2"),
        kind="enum",
        condition_state=None,
        thickness_mm=0.8,
    )
    cells += _cell(
        makro,
        mg,
        "ul94_rating",
        ("V-0", "V-0"),
        kind="enum",
        condition_state=None,
        thickness_mm=3.0,
    )
    cells += _cell(
        makro,
        mg,
        "ul94_rating",
        ("V-2", "V-0"),
        kind="enum",
        condition_state=None,
        thickness_mm=1.6,
    )
    cells += _cell(makro, mg, "density", ("1.20", "1.20"))
    cells.append(
        GoldCell(
            file_name=makro,
            grade="Makrolon 2405 NC010",
            property_name_std="density",
            value="1.20",
            kind="number",
            condition_state="dry",
        )
    )
    cells += _cell(epoxy, eg, "tensile_strength", ("85", "72"))
    cells += _cell(epoxy, eg, "tensile_modulus", ("3100", "2800"))
    cells += _cell(epoxy, eg, "flexural_strength", ("125", "110"))
    cells += _cell(epoxy, eg, "glass_transition_temp", ("142", "128"))
    cells += _cell(epoxy, eg, "hdt", ("135", "118"), load_mpa=1.8)
    cells += _cell(
        epoxy,
        eg,
        "ul94_rating",
        ("V-0", "HB"),
        kind="enum",
        condition_state=None,
        thickness_mm=1.6,
    )
    cells += _cell(epoxy, eg, "density", ("1.18", "1.16"))
    return tuple(cells)


def recall_at_k(
    expected_ids: Sequence[str],
    ranked_ids: Sequence[str],
    k: int = 5,
) -> float | None:
    """Fraction of unique expected ids present in the first ``k`` ranks."""

    expected = _unique(expected_ids)
    if not expected:
        return None
    top = set(_as_list(ranked_ids)[:k])
    return sum(1 for item in expected if item in top) / len(expected)


def mrr_at_k(
    expected_ids: Sequence[str],
    ranked_ids: Sequence[str],
    k: int = 5,
) -> float | None:
    """Reciprocal rank of the first expected id inside the cutoff. Misses are 0."""

    expected = set(_unique(expected_ids))
    if not expected:
        return None
    for index, item in enumerate(_as_list(ranked_ids)[:k], start=1):
        if item in expected:
            return 1.0 / index
    return 0.0


def ndcg_at_k(
    expected_ids: Sequence[str],
    ranked_ids: Sequence[str],
    k: int = 5,
) -> float | None:
    """Binary NDCG. Gain at rank ``i`` (1-based) is ``1 / log2(i + 1)``."""

    expected = set(_unique(expected_ids))
    if not expected:
        return None
    dcg = 0.0
    for index, item in enumerate(_as_list(ranked_ids)[:k], start=1):
        if item in expected:
            dcg += 1.0 / math.log2(index + 1)
    ideal = min(k, len(expected))
    idcg = sum(1.0 / math.log2(index + 1) for index in range(1, ideal + 1))
    if idcg == 0.0:
        return 0.0
    return dcg / idcg


def in_ir_denominator(item: Mapping[str, Any]) -> bool:
    """Layer 2 drops review-blocked items and items that should abstain."""

    return not bool(item.get("blocked_by_review")) and not bool(item.get("should_abstain"))


def is_answerable_question(item: Mapping[str, Any]) -> bool:
    """Answerable coverage uses question type, not the abstain flag.

    The two ``BLOCKED_BY_REVIEW`` lookups stay inside the answerable denominator.
    The ten ``unanswerable_abstention`` items do not.
    """

    return str(item.get("question_type")) != "unanswerable_abstention"


def review_gated_coverage(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Released answerable facts over answerable items, plus overall coverage."""

    total = len(items)
    blocked = [item for item in items if item.get("blocked_by_review")]
    answerable = [item for item in items if is_answerable_question(item)]
    released_answerable = [item for item in answerable if not item.get("blocked_by_review")]
    released_overall = [item for item in items if not item.get("blocked_by_review")]
    return {
        "released_answerable": len(released_answerable),
        "total_answerable": len(answerable),
        "answerable_coverage": _ratio(len(released_answerable), len(answerable)),
        "blocked_by_review_count": len(blocked),
        "released_overall": len(released_overall),
        "total": total,
        "overall_coverage": _ratio(len(released_overall), total),
    }


def aggregate_ir(
    items: Sequence[Mapping[str, Any]],
    *,
    ranked_field: str,
    expected_field: str,
    k: int = 5,
) -> dict[str, Any]:
    """Macro-average Recall, MRR, and NDCG. Empty expected lists are skipped."""

    eligible = [item for item in items if in_ir_denominator(item)]
    scored: list[Mapping[str, Any]] = []
    skipped_empty = 0
    for item in eligible:
        expected = _unique(item.get(expected_field) or [])
        if not expected:
            skipped_empty += 1
            continue
        scored.append(item)
    metrics = {
        "recall_at_5": _mean(
            recall_at_k(item.get(expected_field) or [], item.get(ranked_field) or [], k)
            for item in scored
        ),
        "mrr_at_5": _mean(
            mrr_at_k(item.get(expected_field) or [], item.get(ranked_field) or [], k)
            for item in scored
        ),
        "ndcg_at_5": _mean(
            ndcg_at_k(item.get(expected_field) or [], item.get(ranked_field) or [], k)
            for item in scored
        ),
        "n": len(scored),
        "excluded_blocked_or_abstain": len(items) - len(eligible),
        "skipped_empty_expected": skipped_empty,
    }
    by_type: dict[str, Any] = {}
    for question_type in QUESTION_TYPES:
        subset = [item for item in scored if item.get("question_type") == question_type]
        by_type[question_type] = {
            "recall_at_5": _mean(
                recall_at_k(item.get(expected_field) or [], item.get(ranked_field) or [], k)
                for item in subset
            ),
            "mrr_at_5": _mean(
                mrr_at_k(item.get(expected_field) or [], item.get(ranked_field) or [], k)
                for item in subset
            ),
            "ndcg_at_5": _mean(
                ndcg_at_k(item.get(expected_field) or [], item.get(ranked_field) or [], k)
                for item in subset
            ),
            "n": len(subset),
        }
    metrics["by_question_type"] = by_type
    return metrics


def single_variable_deltas(
    by_experiment: Mapping[str, Mapping[str, Any]],
    *,
    metric: str,
) -> dict[str, float | None]:
    """Subtract the baseline group's metric from the treatment group."""

    deltas: dict[str, float | None] = {}
    for label, treatment, baseline in DELTA_PAIRS:
        left = _metric_value(by_experiment.get(treatment), metric)
        right = _metric_value(by_experiment.get(baseline), metric)
        if left is None or right is None:
            deltas[label] = None
        else:
            deltas[label] = left - right
    return deltas


def grade_in_text(grade: str, text: str) -> bool:
    """True when ``grade`` appears as its own phrase, not inside a longer token."""

    if not grade or not text:
        return False
    pattern = re.compile(
        rf"(?<![A-Za-z0-9]){re.escape(grade)}(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    return pattern.search(text) is not None


def retrieval_false_admission(
    item: Mapping[str, Any],
    chunk_texts: Sequence[str],
) -> dict[str, Any]:
    """E0–E4a leakage. Routing is off, so the top chunks are the answer context."""

    texts = [str(text) for text in chunk_texts]
    forbidden = [str(grade) for grade in item.get("forbidden_grades") or []]
    structured = (
        not item.get("blocked_by_review")
        and str(item.get("question_type")) in STRUCTURED_QUESTION_TYPES
    )
    hits: list[dict[str, Any]] = []
    if structured:
        for index, text in enumerate(texts):
            for grade in forbidden:
                if grade_in_text(grade, text):
                    hits.append({"rank": index + 1, "grade": grade})
    mode_a_unanswerable = (
        not item.get("blocked_by_review")
        and str(item.get("question_type")) == "unanswerable_abstention"
        and str(item.get("expected_mode")) == "A"
    )
    failed_abstention = bool(mode_a_unanswerable and texts and not item.get("abstained"))
    return {
        "in_structured_denominator": structured,
        "forbidden_grade_hits": len(hits),
        "leaked_grades": sorted({hit["grade"] for hit in hits}),
        "item_false_admission": bool(hits) or failed_abstention,
        "failed_mode_a_abstention": failed_abstention,
        "hits": hits,
    }


def row_violates_predicate(
    row: Mapping[str, Any],
    item: Mapping[str, Any],
    known_grades: Sequence[str],
) -> bool:
    """A gated row admits a forbidden grade or breaks the item's grade predicate."""

    grade = str(row.get("canonical_grade") or "")
    forbidden = {str(value) for value in item.get("forbidden_grades") or []}
    if grade and grade in forbidden:
        return True
    question_type = str(item.get("question_type"))
    expected = {str(value) for value in item.get("expected_grades") or []}
    if question_type in {"lookup", "interval_filter"} and expected and grade not in expected:
        return True
    if question_type == "condition_grade_comparison":
        allowed = comparison_allowed_grades(item, known_grades)
        if grade and grade not in allowed:
            return True
    return bool(_condition_conflict(str(item.get("query") or ""), row))


def comparison_allowed_grades(
    item: Mapping[str, Any],
    known_grades: Sequence[str],
) -> set[str]:
    """Grades a comparison may admit: expected grades plus grades the text names."""

    text = f"{item.get('query') or ''}\n{item.get('reference_answer') or ''}"
    forbidden = {str(value) for value in item.get("forbidden_grades") or []}
    allowed = {str(value) for value in item.get("expected_grades") or []}
    for grade in known_grades:
        if grade not in forbidden and grade_in_text(str(grade), text):
            allowed.add(str(grade))
    return allowed


def e4b_false_admission(
    item: Mapping[str, Any],
    *,
    abstained: bool,
    abstention_reason: str | None,
    rows: Sequence[Mapping[str, Any]],
    known_grades: Sequence[str],
) -> dict[str, Any]:
    """E4b hard-gate false admissions. Blocked items stay out of the formal count."""

    blocked = bool(item.get("blocked_by_review"))
    admitted = [dict(row) for row in rows]
    violating = [
        row
        for row in admitted
        if row_violates_predicate(row, item, known_grades)
    ]
    mode = str(item.get("expected_mode") or "")
    structured = (
        not blocked
        and mode in {"A", "C"}
        and not item.get("should_abstain")
        and str(item.get("question_type")) in STRUCTURED_QUESTION_TYPES
    )
    mode_a_unanswerable = (
        not blocked
        and mode == "A"
        and bool(item.get("should_abstain"))
    )
    unanswerable_rows = admitted if mode_a_unanswerable and not abstained else []
    formal_hit = bool(structured and violating) or bool(unanswerable_rows)
    deferral_ok = blocked and abstained and not admitted
    return {
        "blocked_by_review": blocked,
        "in_formal_denominator": structured or mode_a_unanswerable,
        "structured_denominator": structured,
        "mode_a_unanswerable_denominator": mode_a_unanswerable,
        "violating_rows": len(violating),
        "unanswerable_admitted_rows": len(unanswerable_rows),
        "false_admission": formal_hit,
        "abstained": abstained,
        "abstention_reason": abstention_reason,
        "deferral_holds": deferral_ok if blocked else None,
        "admitted_rows": len(admitted),
    }


def summarize_false_admissions(
    per_item: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Roll per-item E4b decisions into the redline counters."""

    formal = [item for item in per_item if item.get("in_formal_denominator")]
    hits = [item for item in formal if item.get("false_admission")]
    blocked = [item for item in per_item if item.get("blocked_by_review")]
    return {
        "formal_items": len(formal),
        "false_admission_items": len(hits),
        "false_admission_rows": sum(int(item.get("violating_rows") or 0) for item in formal)
        + sum(int(item.get("unanswerable_admitted_rows") or 0) for item in formal),
        "blocked_items": len(blocked),
        "blocked_deferral_holds": sum(1 for item in blocked if item.get("deferral_holds")),
        "blocked_with_facts": sum(
            1 for item in blocked if int(item.get("admitted_rows") or 0) > 0
        ),
    }


def summarize_retrieval_false_admissions(
    per_item: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Roll E0–E4a chunk leakage into item counts and hit counts."""

    structured = [item for item in per_item if item.get("in_structured_denominator")]
    leaked_items = [item for item in structured if int(item.get("forbidden_grade_hits") or 0) > 0]
    abstain = [item for item in per_item if item.get("failed_mode_a_abstention")]
    return {
        "structured_items": len(structured),
        "items_with_forbidden_grade": len(leaked_items),
        "forbidden_grade_hits": sum(int(item.get("forbidden_grade_hits") or 0) for item in structured),
        "mode_a_unanswerable_failed": len(abstain),
        "item_false_admissions": sum(1 for item in per_item if item.get("item_false_admission")),
    }


def citation_validity(citations: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """``valid / total`` over cited ``(doc_id, block_id, page_no)`` triples."""

    total = len(citations)
    valid = sum(1 for citation in citations if citation.get("valid"))
    return {"valid": valid, "total": total, "rate": _ratio(valid, total)}


def parse_answer_citations(answer: str) -> list[dict[str, Any]]:
    """Pull ``[doc_id|block_id|p.N]`` markers out of a generated answer."""

    found: list[dict[str, Any]] = []
    for match in _CITATION_RE.finditer(answer or ""):
        found.append(
            {
                "doc_id": match.group(1).strip(),
                "block_id": match.group(2).strip(),
                "page_no": int(match.group(3)),
                "source": "answer",
            }
        )
    return found


def answer_abstains(text: str) -> bool:
    """True only for the grounded generator's required abstention sentence."""

    return ABSTAIN_PHRASE in (text or "")


def answer_numbers(query: str, reference_answer: str) -> list[str]:
    """Measurement numbers that appear in the reference and not in the question."""

    query_values = {_number_key(value) for value in _NUMBER_RE.findall(query or "")}
    found: list[str] = []
    seen: set[str] = set()
    for value in _NUMBER_RE.findall(reference_answer or ""):
        key = _number_key(value)
        if key in query_values or key in seen:
            continue
        seen.add(key)
        found.append(value)
    return found


def _mention_spans(text: str, grades: Sequence[str]) -> list[tuple[int, int, str]]:
    """Non-overlapping grade mentions, longest grade first."""

    spans: list[tuple[int, int, str]] = []
    ordered = sorted({str(grade) for grade in grades if str(grade).strip()}, key=len, reverse=True)
    for grade in ordered:
        pattern = re.compile(
            rf"(?<![A-Za-z0-9]){re.escape(grade)}(?![A-Za-z0-9])",
            re.IGNORECASE,
        )
        for match in pattern.finditer(text):
            start, end = match.start(), match.end()
            if any(start < span_end and end > span_start for span_start, span_end, _ in spans):
                continue
            spans.append((start, end, grade))
    return spans


def _nearest_grade(
    start: int,
    end: int,
    spans: Sequence[tuple[int, int, str]],
) -> str | None:
    """Grade mention closest to a measurement span."""

    best: tuple[int, int, str] | None = None
    for span_start, span_end, grade in spans:
        if end <= span_start:
            distance = span_start - end
        elif start >= span_end:
            distance = start - span_end
        else:
            distance = 0
        candidate = (distance, span_start, grade)
        if best is None or candidate < best:
            best = candidate
    if best is None:
        return None
    return best[2]


def _required_measurements(
    item: Mapping[str, Any],
    known_grades: Sequence[str] = (),
) -> tuple[list[str], list[str]]:
    """Values the admitted rows must contain.

    A number or UL94 token is required when it is in the reference, absent from
    the question, and not attached to a grade outside ``expected_grades``.
    Counterexample values named next to a forbidden grade are not required.
    """

    reference = str(item.get("reference_answer") or "")
    query = str(item.get("query") or "")
    expected = {str(value) for value in item.get("expected_grades") or []}
    catalog = [str(value) for value in known_grades]
    catalog.extend(expected)
    catalog.extend(str(value) for value in item.get("forbidden_grades") or [])
    query_numbers = {_number_key(value) for value in _NUMBER_RE.findall(query)}
    query_enums = set(_ENUM_RE.findall(query))
    numbers: list[str] = []
    seen_numbers: set[str] = set()
    enums: list[str] = []
    sentences = [part for part in re.split(r"[。；;]", reference) if part.strip()]
    sub_split = re.compile(r"\band\b|和", re.IGNORECASE)
    for sentence in sentences or [reference]:
        inherited_grade: str | None = None
        subclauses = [part for part in sub_split.split(sentence) if part.strip()]
        for clause in subclauses or [sentence]:
            spans = _mention_spans(clause, catalog)
            if spans:
                inherited_grade = max(spans, key=lambda item: item[1])[2]
            for match in _NUMBER_RE.finditer(clause):
                if _span_overlaps(match.start(), match.end(), spans):
                    continue
                number = match.group(1)
                key = _number_key(number)
                if key in query_numbers or key in seen_numbers:
                    continue
                grade = (
                    _nearest_grade(match.start(), match.end(), spans)
                    if spans
                    else inherited_grade
                )
                if grade is not None and expected and grade not in expected:
                    continue
                seen_numbers.add(key)
                numbers.append(number)
            for match in _ENUM_RE.finditer(clause):
                if _span_overlaps(match.start(), match.end(), spans):
                    continue
                enum_value = match.group(0)
                if enum_value in query_enums or enum_value in enums:
                    continue
                grade = (
                    _nearest_grade(match.start(), match.end(), spans)
                    if spans
                    else inherited_grade
                )
                if grade is not None and expected and grade not in expected:
                    continue
                enums.append(enum_value)
    return numbers, enums


def _span_overlaps(
    start: int,
    end: int,
    spans: Sequence[tuple[int, int, str]],
) -> bool:
    """True when a measurement sits inside a grade mention such as ``LY 556``."""

    return any(start < span_end and end > span_start for span_start, span_end, _grade in spans)


def answer_enums(query: str, reference_answer: str) -> list[str]:
    """UL94 tokens that the reference adds beyond the question."""

    query_values = set(_ENUM_RE.findall(query or ""))
    found: list[str] = []
    for value in _ENUM_RE.findall(reference_answer or ""):
        if value not in query_values and value not in found:
            found.append(value)
    return found


def number_in_text(number: str, text: str) -> bool:
    """Numeric equality with a small absolute tolerance, not a raw substring."""

    try:
        target = float(number)
    except ValueError:
        return False
    for found in _NUMBER_RE.findall(text or ""):
        if abs(float(found) - target) <= 1e-3:
            return True
    return False


def structured_exact_from_rows(
    item: Mapping[str, Any],
    rows: Sequence[Mapping[str, Any]],
    known_grades: Sequence[str],
) -> bool | None:
    """Item-level exact match for one non-blocked structured question.

    ``None`` means the item is outside the precision denominator.
    """

    if not _structured_precision_item(item):
        return None
    expected = {str(value) for value in item.get("expected_grades") or []}
    admitted = {str(row.get("canonical_grade") or "") for row in rows}
    if expected and not expected.issubset(admitted):
        return False
    if any(row_violates_predicate(row, item, known_grades) for row in rows):
        return False
    blob = "\n".join(_row_blob(row) for row in rows)
    return _values_supported(item, blob, known_grades)


def structured_exact_from_text(
    item: Mapping[str, Any],
    text: str,
    known_grades: Sequence[str] = (),
) -> bool | None:
    """E0–E4a exactness from retrieved chunk text or property cards."""

    if not _structured_precision_item(item):
        return None
    for grade in item.get("expected_grades") or []:
        if not grade_in_text(str(grade), text):
            return False
    return _values_supported(item, text, known_grades)


def exact_precision(flags: Sequence[bool | None]) -> dict[str, Any]:
    """Fraction of denominator items whose flag is true."""

    scored = [flag for flag in flags if flag is not None]
    exact = sum(1 for flag in scored if flag)
    return {"exact": exact, "n": len(scored), "rate": _ratio(exact, len(scored))}


def abstention_scores(items: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Retrieval and end-to-end abstention on ``unanswerable_abstention`` items."""

    subset = [
        item
        for item in items
        if item.get("question_type") == "unanswerable_abstention" and item.get("should_abstain")
    ]
    return {
        "n": len(subset),
        "retrieval": _abstain_split(subset, "retrieval_abstained"),
        "end_to_end": _abstain_split(subset, "e2e_abstained"),
    }


def select_audit_sample(
    items: Sequence[Mapping[str, Any]],
    *,
    k: int = 3,
) -> list[Mapping[str, Any]]:
    """Deterministic stratified sample of mechanism items, Chinese and English."""

    mechanism = sorted(
        (item for item in items if item.get("question_type") == "mechanism_qa"),
        key=lambda item: str(item.get("item_id") or ""),
    )
    chinese = [item for item in mechanism if item.get("language") == "zh"]
    english = [item for item in mechanism if item.get("language") == "en"]
    sample: list[Mapping[str, Any]] = []
    seen: set[str] = set()

    def take(group: Sequence[Mapping[str, Any]]) -> None:
        for item in group:
            item_id = str(item.get("item_id") or "")
            if item_id in seen:
                continue
            sample.append(item)
            seen.add(item_id)
            if len(sample) >= k:
                return

    if chinese:
        take(chinese[:1])
    if english and len(sample) < k:
        take(english[:1])
    if len(sample) < k:
        take(chinese[1:])
    if len(sample) < k:
        take(english[1:])
    if len(sample) < k:
        take(mechanism)
    return sample


def continued_table_merge_scores(
    tables: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Precision and recall of cross-page merges against the four TDS originals.

    A positive prediction is an active TDS table with ``is_cross_page_merged``.
    Gold positives are the three generator tables that carry a continuation.
    Precision is null when the frozen parse emitted no positive prediction.
    """

    tds_tables = [table for table in tables if table.get("file_name") in _TDS_FILES]
    predicted = [table for table in tds_tables if table.get("is_cross_page_merged")]
    gold = set(GOLD_CONTINUATION_FILES)
    tp_files: set[str] = set()
    fp = 0
    for table in predicted:
        file_name = str(table.get("file_name"))
        reason = str((table.get("merge_audit") or {}).get("reason") or "")
        headerless = str(table.get("has_valid_header")).lower() == "false"
        if file_name in gold and reason != "headerless_table_merge" and not headerless:
            tp_files.add(file_name)
        else:
            fp += 1
    # A gold file that also produced a bad extra merge still counts once as TP,
    # and the extra table remains an FP.
    fn = sorted(gold - tp_files)
    corpus_predicted = [table for table in tables if table.get("is_cross_page_merged")]
    reasons: dict[str, int] = {}
    for table in corpus_predicted:
        reason = str((table.get("merge_audit") or {}).get("reason") or "missing")
        reasons[reason] = reasons.get(reason, 0) + 1
    return {
        "gold_continuations": len(gold),
        "true_positive_files": len(tp_files),
        "false_positives": fp,
        "false_negatives": len(fn),
        "false_negative_files": fn,
        "predicted_tds_merges": len(predicted),
        "precision": _ratio(len(tp_files), len(predicted)) if predicted else None,
        "recall": _ratio(len(tp_files), len(gold)),
        "corpus_merged_tables": len(corpus_predicted),
        "corpus_merge_reasons": reasons,
    }


def footnote_binding_scores(
    tables: Sequence[Mapping[str, Any]],
    property_rows: Sequence[Mapping[str, Any]],
    gold: Sequence[GoldCell] = (),
) -> dict[str, Any]:
    """Table-level ``linked_footnote_text`` rate and cell-level marker binding."""

    noted = [table for table in tables if _footnote_map(table)]
    linked = [table for table in noted if str(table.get("linked_footnote_text") or "").strip()]
    marker_cells = [cell for cell in (gold or tds_gold_cells()) if cell.footnote_marker]
    bound = 0
    for cell in marker_cells:
        for row in property_rows:
            if not _row_matches_cell(row, cell):
                continue
            markers = row.get("bound_footnote_markers") or []
            blob = " ".join(str(marker) for marker in markers)
            if cell.footnote_marker and cell.footnote_marker in blob:
                bound += 1
                break
    return {
        "tables_with_footnote_map": len(noted),
        "tables_with_linked_footnote_text": len(linked),
        "table_link_rate": _ratio(len(linked), len(noted)),
        "gold_marker_cells": len(marker_cells),
        "gold_marker_cells_bound": bound,
        "cell_binding_rate": _ratio(bound, len(marker_cells)),
        "properties_with_bound_markers": sum(
            1 for row in property_rows if row.get("bound_footnote_markers")
        ),
    }


def cell_header_role_f1(
    property_rows: Sequence[Mapping[str, Any]],
    gold: Sequence[GoldCell] | None = None,
) -> dict[str, Any]:
    """Micro F1 of extracted TDS cells against the generator ground truth."""

    cells = list(gold if gold is not None else tds_gold_cells())
    remaining = [dict(row) for row in property_rows if row.get("file_name") in _TDS_FILES]
    matched_gold: list[GoldCell] = []
    for cell in cells:
        for index, row in enumerate(remaining):
            if _row_matches_cell(row, cell):
                matched_gold.append(cell)
                remaining.pop(index)
                break
    true_positive = len(matched_gold)
    false_negative = len(cells) - true_positive
    false_positive = len(remaining)
    precision = _ratio(true_positive, true_positive + false_positive)
    recall = _ratio(true_positive, true_positive + false_negative)
    f1 = None
    if precision is not None and recall is not None and precision + recall > 0:
        f1 = 2 * precision * recall / (precision + recall)
    return {
        "true_positive": true_positive,
        "false_positive": false_positive,
        "false_negative": false_negative,
        "gold": len(cells),
        "predictions": true_positive + false_positive,
        "precision": precision,
        "recall": recall,
        "f1": f1,
    }


def false_auto_approval_rate(
    property_rows: Sequence[Mapping[str, Any]],
    gold: Sequence[GoldCell] | None = None,
) -> dict[str, Any]:
    """Auto-approved TDS rows that contradict the generator ground truth."""

    cells = [cell for cell in (gold or tds_gold_cells()) if cell.release_ok and cell.kind != "plus_minus"]
    approved = [
        row
        for row in property_rows
        if row.get("file_name") in _TDS_FILES and row.get("review_status") == "auto_approved"
    ]
    false_rows = 0
    for row in approved:
        relation = str(row.get("value_relation") or "")
        if relation in {"plus_minus_unsupported", "bounded_open_unsupported"}:
            false_rows += 1
            continue
        if not any(_row_matches_cell(row, cell) for cell in cells):
            false_rows += 1
    return {
        "false_auto_approved": false_rows,
        "auto_approved": len(approved),
        "rate": _ratio(false_rows, len(approved)),
    }


def auto_approval_rate(property_groups: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Latest property rows released as ``auto_approved`` over all latest rows."""

    total = sum(int(row.get("count") or 0) for row in property_groups)
    approved = sum(
        int(row.get("count") or 0)
        for row in property_groups
        if row.get("review_status") == "auto_approved"
    )
    pending = sum(
        int(row.get("count") or 0)
        for row in property_groups
        if row.get("review_status") == "pending_review"
    )
    conflict = sum(
        int(row.get("count") or 0)
        for row in property_groups
        if row.get("review_status") == "conflict"
    )
    plus_minus = sum(
        int(row.get("count") or 0)
        for row in property_groups
        if row.get("value_relation") == "plus_minus_unsupported"
    )
    return {
        "auto_approved": approved,
        "pending_review": pending,
        "conflict": conflict,
        "plus_minus_unsupported": plus_minus,
        "latest_rows": total,
        "rate": _ratio(approved, total),
    }


def safe_deferral_summary(
    property_groups: Sequence[Mapping[str, Any]],
    queue_rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Safe deferrals separated from extraction failures.

    Headerless tables are block-level reviews and are not property rows.
    ``plus_minus_unsupported`` rows and open missing-condition or caption
    reviews are property decisions already inside ``pending_review``. The rate
    puts those three, plus headerless tables, in the numerator, and leaves
    every other pending or conflict row as an extraction failure.
    """

    approval = auto_approval_rate(property_groups)
    headerless = _queue_count(queue_rows, "headerless_table_unmerged")
    caption = _queue_count(queue_rows, "table_caption_condition_deferred")
    missing = _queue_count(queue_rows, "missing_mandatory_condition")
    plus_minus = int(approval["plus_minus_unsupported"])
    pending = int(approval["pending_review"])
    accounted = plus_minus + missing + caption
    other_pending = pending - accounted
    unreconciled = 0
    if other_pending < 0:
        unreconciled = -other_pending
        other_pending = 0
    extraction_failures = other_pending + int(approval["conflict"])
    safe_total = plus_minus + headerless + caption + missing
    released = int(approval["auto_approved"])
    denominator = safe_total + extraction_failures + released
    return {
        "headerless_unmerged_tables": headerless,
        "plus_minus_unsupported": plus_minus,
        "caption_condition_deferrals": caption,
        "missing_condition_deferrals": missing,
        "safe_deferral_total": safe_total,
        "extraction_failures": extraction_failures,
        "auto_approved": released,
        "denominator": denominator,
        "rate": _ratio(safe_total, denominator),
        "unreconciled_overlap": unreconciled,
        "queue_open_by_reason": _open_reason_counts(queue_rows),
    }


def layer1_metrics(
    *,
    tables: Sequence[Mapping[str, Any]],
    property_rows: Sequence[Mapping[str, Any]],
    property_groups: Sequence[Mapping[str, Any]],
    queue_rows: Sequence[Mapping[str, Any]],
    continuation_marker_blocks: int,
) -> dict[str, Any]:
    """Assemble every Layer 1 number from already-fetched frozen-corpus rows."""

    merge = continued_table_merge_scores(tables)
    merge["continuation_marker_blocks"] = int(continuation_marker_blocks)
    return {
        "continued_table_merge": merge,
        "footnote_binding": footnote_binding_scores(tables, property_rows),
        "cell_header_role": cell_header_role_f1(property_rows),
        "auto_approval": auto_approval_rate(property_groups),
        "safe_deferral": safe_deferral_summary(property_groups, queue_rows),
        "false_auto_approval": false_auto_approval_rate(property_rows),
    }


def unique_preserve(values: Sequence[str]) -> list[str]:
    """Drop blanks and repeats, keeping the first occurrence."""

    return _unique(values)


def rank_doc_and_block_ids(
    *,
    gated_rows: Sequence[Mapping[str, Any]] | None = None,
    allowed_block_ids: Sequence[str] | None = None,
    chunks: Sequence[Mapping[str, Any]] | None = None,
    card_blocks: Mapping[tuple[str, str], Sequence[str]] | None = None,
) -> tuple[list[str], list[str]]:
    """Doc ids and block ids with gated facts ahead of retrieved chunks.

    A ``property_card`` chunk expands to the searchable ``block_id`` values for
    its ``(doc_id, canonical_grade)``. Those ids keep the card's rank and sit
    ahead of later chunks.
    """

    docs: list[str] = []
    blocks: list[str] = []
    for row in gated_rows or []:
        docs.append(str(row.get("doc_id") or ""))
        blocks.append(str(row.get("block_id") or ""))
    blocks.extend(str(block_id) for block_id in (allowed_block_ids or []))
    cards = card_blocks or {}
    for chunk in chunks or []:
        docs.append(str(chunk.get("doc_id") or ""))
        kind = str(chunk.get("chunk_kind") or "")
        if kind == "property_card":
            key = (str(chunk.get("doc_id") or ""), str(chunk.get("canonical_grade") or ""))
            blocks.extend(str(block_id) for block_id in cards.get(key, ()))
            continue
        blocks.append(str(chunk.get("block_id") or ""))
    return _unique(docs), _unique(blocks)


def format_rate(numerator: int, denominator: int, *, digits: int = 1) -> str:
    """Render ``n/d = p%``. A zero denominator is ``n/a``, never a rounded 100."""

    if denominator <= 0:
        return "n/a"
    percent = (numerator / denominator) * 100
    return f"{numerator}/{denominator} = {percent:.{digits}f}%"


def format_optional_percent(rate: float | None, *, digits: int = 1) -> str:
    """Render a fraction in ``[0, 1]`` as a percent, or ``n/a``."""

    if rate is None:
        return "n/a"
    return f"{rate * 100:.{digits}f}%"


def _structured_precision_item(item: Mapping[str, Any]) -> bool:
    return (
        not item.get("blocked_by_review")
        and not item.get("should_abstain")
        and str(item.get("question_type")) in STRUCTURED_QUESTION_TYPES
    )


def _values_supported(
    item: Mapping[str, Any],
    text: str,
    known_grades: Sequence[str] = (),
) -> bool:
    numbers, enums = _required_measurements(item, known_grades)
    for number in numbers:
        if not number_in_text(number, text):
            return False
    for enum_value in enums:
        if enum_value not in text:
            return False
    return True


def _row_blob(row: Mapping[str, Any]) -> str:
    parts = [
        str(row.get("canonical_grade") or ""),
        str(row.get("raw_value_str") or ""),
        str(row.get("enum_value_std") or ""),
        str(row.get("si_unit") or ""),
    ]
    if row.get("si_lower") is not None:
        parts.append(str(row.get("si_lower")))
    if row.get("si_upper") is not None:
        parts.append(str(row.get("si_upper")))
    return " ".join(parts)


def _row_matches_cell(row: Mapping[str, Any], cell: GoldCell) -> bool:
    if str(row.get("file_name") or "") != cell.file_name:
        return False
    if str(row.get("canonical_grade") or "") != cell.grade:
        return False
    if str(row.get("property_name_std") or "") != cell.property_name_std:
        return False
    if str(row.get("value_role") or "") != "typical":
        return False
    header = str(row.get("bound_col_header") or "")
    if cell.grade.lower() not in header.lower():
        return False
    if cell.condition_state is not None and str(row.get("condition_state") or "") != cell.condition_state:
        return False
    if cell.load_mpa is not None and not _close(row.get("condition_load_mpa"), cell.load_mpa):
        return False
    if cell.thickness_mm is not None and not _close(
        row.get("condition_thickness_mm"), cell.thickness_mm
    ):
        return False
    if cell.kind == "enum":
        observed = str(row.get("enum_value_std") or row.get("raw_value_str") or "")
        return observed == cell.value
    if cell.kind == "plus_minus":
        if str(row.get("value_relation") or "") != "plus_minus_unsupported":
            return False
        raw = str(row.get("raw_value_str") or "")
        numbers = _NUMBER_RE.findall(cell.value)
        return bool(numbers) and all(number_in_text(number, raw) for number in numbers)
    if str(row.get("value_relation") or "") in {
        "plus_minus_unsupported",
        "bounded_open_unsupported",
    }:
        return False
    raw = str(row.get("raw_value_str") or "")
    if row.get("si_lower") is not None:
        raw = f"{raw} {row.get('si_lower')}"
    return number_in_text(cell.value, raw)


def _condition_conflict(query: str, row: Mapping[str, Any]) -> bool:
    lowered = query.lower()
    state = str(row.get("condition_state") or "").lower()
    asks_dry = "dry" in lowered or "干态" in query
    asks_conditioned = "conditioned" in lowered or "湿态" in query or "调湿" in query
    if asks_dry and not asks_conditioned and state == "conditioned":
        return True
    return bool(asks_conditioned and not asks_dry and state == "dry")


def _footnote_map(table: Mapping[str, Any]) -> Mapping[str, Any]:
    raw = table.get("footnote_map") or {}
    if isinstance(raw, Mapping):
        return raw
    return {}


def _queue_count(rows: Sequence[Mapping[str, Any]], reason: str) -> int:
    return sum(
        int(row.get("count") or 0)
        for row in rows
        if row.get("status") == "open" and row.get("reason_code") == reason
    )


def _open_reason_counts(rows: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows:
        if row.get("status") != "open":
            continue
        reason = str(row.get("reason_code") or "")
        counts[reason] = counts.get(reason, 0) + int(row.get("count") or 0)
    return counts


def _abstain_split(items: Sequence[Mapping[str, Any]], field: str) -> dict[str, Any]:
    hits = sum(1 for item in items if item.get(field))
    by_mode: dict[str, Any] = {}
    for mode in ("A", "B", "C"):
        subset = [item for item in items if item.get("expected_mode") == mode]
        mode_hits = sum(1 for item in subset if item.get(field))
        by_mode[mode] = {
            "hits": mode_hits,
            "n": len(subset),
            "rate": _ratio(mode_hits, len(subset)),
        }
    return {"hits": hits, "n": len(items), "rate": _ratio(hits, len(items)), "by_mode": by_mode}


def _metric_value(group: Mapping[str, Any] | None, metric: str) -> float | None:
    if not group:
        return None
    value = group.get(metric)
    if value is None:
        return None
    return float(value)


def _mean(values: Any) -> float | None:
    scored = [float(value) for value in values if value is not None]
    if not scored:
        return None
    return sum(scored) / len(scored)


def _ratio(numerator: int, denominator: int) -> float | None:
    if denominator <= 0:
        return None
    return numerator / denominator


def _close(left: Any, right: float) -> bool:
    if left is None:
        return False
    try:
        return abs(float(left) - float(right)) <= 1e-3
    except (TypeError, ValueError):
        return False


def _number_key(value: str) -> str:
    return f"{float(value):.6f}"


def _unique(values: Sequence[str] | None) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        text = str(value).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        found.append(text)
    return found


def _as_list(values: Sequence[str] | None) -> list[str]:
    if values is None:
        return []
    return [str(value) for value in values]


__all__ = [
    "ABSTAIN_PHRASE",
    "BLOCK_EXPERIMENT_IDS",
    "DELTA_PAIRS",
    "EXPERIMENT_IDS",
    "GOLD_CONTINUATION_FILES",
    "QUESTION_TYPES",
    "STRUCTURED_QUESTION_TYPES",
    "GoldCell",
    "abstention_scores",
    "aggregate_ir",
    "answer_abstains",
    "answer_enums",
    "answer_numbers",
    "auto_approval_rate",
    "cell_header_role_f1",
    "citation_validity",
    "comparison_allowed_grades",
    "continued_table_merge_scores",
    "e4b_false_admission",
    "exact_precision",
    "false_auto_approval_rate",
    "footnote_binding_scores",
    "format_optional_percent",
    "format_rate",
    "grade_in_text",
    "in_ir_denominator",
    "is_answerable_question",
    "layer1_metrics",
    "mrr_at_k",
    "ndcg_at_k",
    "number_in_text",
    "parse_answer_citations",
    "rank_doc_and_block_ids",
    "recall_at_k",
    "retrieval_false_admission",
    "review_gated_coverage",
    "row_violates_predicate",
    "safe_deferral_summary",
    "select_audit_sample",
    "single_variable_deltas",
    "structured_exact_from_rows",
    "structured_exact_from_text",
    "summarize_false_admissions",
    "summarize_retrieval_false_admissions",
    "tds_gold_cells",
    "unique_preserve",
]
