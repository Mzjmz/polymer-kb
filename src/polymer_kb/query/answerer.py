"""Grounded answer synthesis over a routed ``QueryResponse``.

Mode A renders gated facts with no model call. Mode B asks a synthesizer for
literature text and keeps only citations that match retrieved passages.
Mode C keeps the two sections in separate fields and in the rendered text.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.query.models import ConditionEcho, GatedPropertyFact, GatedQueryResult
from polymer_kb.query.retriever import EvidenceItem, QueryResponse
from polymer_kb.query.router import RouteDecision

ABSTAIN_TEXT = "ABSTAIN: insufficient evidence in provided context"
STRUCTURED_HEADER = "[Verified Structured Properties]"
MECHANISM_HEADER = "[Literature Mechanism Context]"
NO_MECHANISM_NOTE = "No grounded literature mechanism was available."
_NO_MECHANISM_WARNING = "no_grounded_literature_mechanism"
_WARNING_FLAGS = (
    "cross_document_synthesis_warning",
    "multi_condition_bucket_warning",
    "multi_source_values",
)
_CITATION_RE = re.compile(r"\[([^\[\]|]+)\|([^\[\]|]+)\|p\.(\d+)\]")
_SYSTEM_PROMPT = (
    "You are a grounded polymer knowledge assistant. "
    "Write a concise answer in the same language as the question. "
    "State ONLY facts, mechanisms, relationships, and qualifiers explicitly "
    "written in the passages. Never add external textbook chemistry or physics "
    "explanations that are not present in the passages. "
    "Preserve the exact causal direction, scope, and qualifiers. Never strengthen "
    "low shrinkage to no shrinkage, or decreased to significantly decreased, and "
    "never claim an improvement over a baseline unless the passage makes that "
    "comparison. "
    "Keep each mechanism attributed strictly to the exact material, formulation, "
    "or condition stated in its passage. Do not blend or generalize mechanisms "
    "across different materials or regimes. "
    "When the passages address the mechanism or finding, cite each supporting "
    "passage inline as [doc_id|block_id|p.N]. "
    "Cite every sentence that contains a factual or causal claim inline with "
    "[doc_id|block_id|p.N]. Do not add an uncited summary or concluding paragraph. "
    "Copy the exact 3-part coordinate tag [doc_id|block_id|p.N] printed at the "
    "start of each passage; never omit doc_id. "
    f"When the passages do not address the topic, material, or mechanism at all, "
    f"reply with exactly this text and nothing else: {ABSTAIN_TEXT}. "
    "Never invent facts, numbers, grades, or citations. "
    "Never promote numbers from a raw_table_context passage as verified structured facts. "
    "Use only the passages provided."
)
_VERIFIER_SYSTEM_PROMPT = (
    "You audit a Draft Answer sentence by sentence against Passages only. "
    "The Question sets the output language. "
    "Verify every causal direction (increase versus decrease, screw speed versus "
    "feed rate, positive versus negative correlation) against the exact passage "
    "wording. Fix or delete any inverted or unstated causal link. "
    "Verify every comparative ranking, superlative, or degree qualifier "
    "(primarily, most, second, smallest, no shrinkage, significantly, superior) "
    "is explicitly written in the passage. Remove or tone down any unstated "
    "ranking or qualifier. "
    "Attribute every mechanism or property ONLY to the exact material, parameter, "
    "or regime stated in the passage. Never extend a mechanism from one material "
    "to another. Never turn a standalone property value such as Td5% into an "
    "unstated interfacial mechanism. "
    "Remove any sentence, bullet, or clause that is not directly supported by "
    "Passages, and remove any uncited summary or concluding sentence. "
    "Preserve every valid inline 3-part citation tag [doc_id|block_id|p.N] "
    "exactly as printed on Passages. Never invent a new tag. "
    "Output ONLY the verified or corrected answer text. No audit commentary and "
    "no markdown wrapper. "
    "If no factual claim remains supported, output exactly this text and nothing "
    f"else: {ABSTAIN_TEXT}."
)

SynthesizeFn = Callable[[str, Sequence[Mapping[str, Any]]], str]
VerifyAnswerFn = Callable[[str, Sequence[Mapping[str, Any]], str], str]


@dataclass(frozen=True, slots=True)
class AnswerCitation:
    """One coordinate cited by a grounded answer."""

    doc_id: str
    block_id: str
    page_no: int
    evidence_role: str
    verified: bool = True


@dataclass(frozen=True, slots=True)
class GroundedAnswer:
    """Synthesized answer. Structured facts and literature stay apart."""

    query: str
    route: RouteDecision
    abstained: bool
    abstention_reason: str | None
    answer_text: str
    query_response: QueryResponse
    citations: list[AnswerCitation]
    warnings: list[str]
    structured_answer_text: str | None = None
    mechanism_answer_text: str | None = None


@dataclass(frozen=True, slots=True)
class _MechanismSynthesis:
    abstained: bool
    reason: str | None
    text: str | None
    citations: list[AnswerCitation]


def render_gated_facts_answer(
    gated: GatedQueryResult,
) -> tuple[str, list[AnswerCitation], list[str]]:
    """Render gated buckets deterministically. This function never calls a model."""

    lines: list[str] = []
    citations: list[AnswerCitation] = []
    grades: list[str] = []
    for bucket in gated.buckets:
        if bucket.canonical_grade not in grades:
            grades.append(bucket.canonical_grade)
    if len(grades) > 1:
        lines.append("comparison_grades=" + " | ".join(grades))
    for bucket in gated.buckets:
        lines.append(
            f"grade={bucket.canonical_grade} property_name_std={bucket.property_name_std}"
        )
        for fact in bucket.facts:
            citation = _cell_citation(fact)
            lines.append(
                " ".join(
                    (
                        f"raw_value_str={_fmt(fact.raw_value_str)}",
                        f"raw_unit={_fmt(fact.raw_unit)}",
                        _si_summary(fact),
                        f"value_role={_fmt(fact.value_role)}",
                        f"trust_level={_fmt(fact.trust_level)}",
                        f"doc_revision={_fmt(fact.doc_revision)}",
                        _condition_summary(fact.conditions),
                        citation,
                    )
                )
            )
            citations.append(
                AnswerCitation(
                    doc_id=fact.citation.doc_id,
                    block_id=fact.citation.block_id,
                    page_no=int(fact.citation.evidence_page or 0),
                    evidence_role="gated_structured_fact",
                    verified=True,
                )
            )
    warnings = _warning_names(gated)
    for warning in warnings:
        lines.append(f"NOTE: {warning}")
    return "\n".join(lines), citations, warnings


def dashscope_answer_synthesizer(
    client: DashScopeClient,
    *,
    model_id: str = "qwen-plus",
    prompt_version: str = "answer-v3",
) -> SynthesizeFn:
    """Build a temperature-0 synthesizer cached by the query and passages."""

    def synthesize(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
        content_hash = _answer_content_hash(query, passages)
        messages = (
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": _user_prompt(query, passages)},
        )
        response = client.extract_structured(
            content_hash,
            messages,
            model_id,
            prompt_version,
            prompt_version,
            temperature=0.0,
        )
        return response.content

    return synthesize


def dashscope_answer_verifier(
    client: DashScopeClient,
    *,
    model_id: str = "qwen-plus",
    prompt_version: str = "answer-verify-v1",
) -> VerifyAnswerFn:
    """Build a temperature-0 verifier cached by the draft, passages, and query."""

    def verify(query: str, passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        content_hash = _verifier_content_hash(query, passages, draft)
        messages = (
            {"role": "system", "content": _VERIFIER_SYSTEM_PROMPT},
            {"role": "user", "content": _verifier_user_prompt(query, passages, draft)},
        )
        response = client.extract_structured(
            content_hash,
            messages,
            model_id,
            prompt_version,
            prompt_version,
            temperature=0.0,
        )
        return response.content

    return verify


def synthesize_grounded_answer(
    response: QueryResponse,
    *,
    synthesize_fn: SynthesizeFn | None = None,
    verify_fn: VerifyAnswerFn | None = None,
) -> GroundedAnswer:
    """Synthesize Mode A, B, or C. A failed gate never calls ``synthesize_fn``.

    ``verify_fn`` defaults to ``None``. Mode A never calls it. Mode B and Mode C
    call it only after a non-abstained literature draft.
    """

    mode = response.route.mode
    if mode == "A":
        return _mode_a(response)
    if mode == "B":
        return _mode_b(response, synthesize_fn, verify_fn)
    if mode == "C":
        return _mode_c(response, synthesize_fn, verify_fn)
    raise ValueError(f"unsupported route mode: {mode!r}")


def _mode_a(response: QueryResponse) -> GroundedAnswer:
    gated = response.gated_structured_facts
    if response.abstained or gated is None or gated.abstained:
        return _abstained(response, reason=_abstain_reason(response))
    text, citations, warnings = render_gated_facts_answer(gated)
    return GroundedAnswer(
        query=response.query,
        route=response.route,
        abstained=False,
        abstention_reason=None,
        answer_text=text,
        query_response=response,
        citations=citations,
        warnings=warnings,
        structured_answer_text=text,
        mechanism_answer_text=None,
    )


def _mode_b(
    response: QueryResponse,
    synthesize_fn: SynthesizeFn | None,
    verify_fn: VerifyAnswerFn | None = None,
) -> GroundedAnswer:
    if response.abstained or not response.mechanism_context:
        return _abstained(response, reason=_abstain_reason(response))
    mechanism = _synthesize_mechanism(response, synthesize_fn, verify_fn)
    if mechanism.abstained:
        return _abstained(response, reason=mechanism.reason, citations=mechanism.citations)
    return GroundedAnswer(
        query=response.query,
        route=response.route,
        abstained=False,
        abstention_reason=None,
        answer_text=mechanism.text or "",
        query_response=response,
        citations=mechanism.citations,
        warnings=[],
        structured_answer_text=None,
        mechanism_answer_text=mechanism.text,
    )


def _mode_c(
    response: QueryResponse,
    synthesize_fn: SynthesizeFn | None,
    verify_fn: VerifyAnswerFn | None = None,
) -> GroundedAnswer:
    gated = response.gated_structured_facts
    if response.abstained or gated is None or gated.abstained:
        return _abstained(response, reason=_abstain_reason(response))
    structured, citations, warnings = render_gated_facts_answer(gated)
    mechanism_text: str | None = None
    mechanism_missing = True
    if response.mechanism_context and synthesize_fn is not None:
        mechanism = _synthesize_mechanism(response, synthesize_fn, verify_fn)
        if not mechanism.abstained:
            mechanism_text = mechanism.text
            citations = [*citations, *mechanism.citations]
            mechanism_missing = False
    if mechanism_missing:
        warnings = [*warnings, _NO_MECHANISM_WARNING]
    answer_text = _join_sections(structured, mechanism_text)
    return GroundedAnswer(
        query=response.query,
        route=response.route,
        abstained=False,
        abstention_reason=None,
        answer_text=answer_text,
        query_response=response,
        citations=citations,
        warnings=warnings,
        structured_answer_text=structured,
        mechanism_answer_text=mechanism_text,
    )


def _synthesize_mechanism(
    response: QueryResponse,
    synthesize_fn: SynthesizeFn | None,
    verify_fn: VerifyAnswerFn | None = None,
) -> _MechanismSynthesis:
    if synthesize_fn is None:
        raise RuntimeError("synthesize_fn is required for Mode B/C grounded answers")
    passages = [_passage(item) for item in response.mechanism_context]
    raw_answer = synthesize_fn(response.query, passages)
    if not isinstance(raw_answer, str):
        raw_answer = str(raw_answer)
    if ABSTAIN_TEXT in raw_answer or not raw_answer.strip():
        return _MechanismSynthesis(
            abstained=True,
            reason="insufficient_evidence",
            text=None,
            citations=[],
        )
    stage1_citations = _verify_citations(raw_answer, response.mechanism_context)
    if stage1_citations and not any(item.verified for item in stage1_citations):
        return _MechanismSynthesis(
            abstained=True,
            reason="unverified_citations",
            text=None,
            citations=stage1_citations,
        )
    if verify_fn is None:
        return _MechanismSynthesis(
            abstained=False,
            reason=None,
            text=raw_answer,
            citations=stage1_citations,
        )
    repaired = _repair_answer(verify_fn, response.query, passages, raw_answer)
    if repaired is None:
        return _MechanismSynthesis(
            abstained=False,
            reason=None,
            text=raw_answer,
            citations=stage1_citations,
        )
    if ABSTAIN_TEXT in repaired or not repaired.strip():
        return _MechanismSynthesis(
            abstained=True,
            reason="insufficient_evidence",
            text=None,
            citations=[],
        )
    verified_citations = _verify_citations(repaired, response.mechanism_context)
    repaired_keeps_support = any(item.verified for item in verified_citations)
    # A verifier that strips every previously valid tag must not replace Stage 1.
    if repaired_keeps_support or not stage1_citations:
        text, citations = repaired, verified_citations
    else:
        text, citations = raw_answer, stage1_citations
    return _MechanismSynthesis(
        abstained=False,
        reason=None,
        text=text,
        citations=citations,
    )


def _repair_answer(
    verify_fn: VerifyAnswerFn,
    query: str,
    passages: Sequence[Mapping[str, Any]],
    raw_answer: str,
) -> str | None:
    """Return repaired text, or ``None`` when the verifier itself fails."""

    try:
        repaired = verify_fn(query, passages, raw_answer)
    except Exception:  # noqa: BLE001 - a verifier glitch must not fail the answer
        return None
    if not isinstance(repaired, str):
        repaired = str(repaired)
    return repaired


def _verify_citations(raw_answer: str, items: Sequence[EvidenceItem]) -> list[AnswerCitation]:
    citations: list[AnswerCitation] = []
    for match in _CITATION_RE.finditer(raw_answer):
        doc_id, block_id, page_text = match.groups()
        page_no = int(page_text)
        matched = _matching_item(items, doc_id, block_id, page_no)
        if matched is None:
            citations.append(
                AnswerCitation(
                    doc_id=doc_id,
                    block_id=block_id,
                    page_no=page_no,
                    evidence_role="unverified",
                    verified=False,
                )
            )
            continue
        citations.append(
            AnswerCitation(
                doc_id=matched.doc_id,
                block_id=block_id,
                page_no=matched.page_no,
                evidence_role=matched.evidence_role,
                verified=True,
            )
        )
    return citations


def _matching_item(
    items: Sequence[EvidenceItem],
    doc_id: str,
    block_id: str,
    page_no: int,
) -> EvidenceItem | None:
    for item in items:
        if item.doc_id != doc_id or item.page_no != page_no:
            continue
        if item.block_id == block_id:
            return item
        if item.chunk_kind == "property_card" and item.chunk_id == block_id:
            return item
    return None


def _passage(item: EvidenceItem) -> dict[str, Any]:
    block_or_chunk_id = item.block_id or item.chunk_id
    return {
        "doc_id": item.doc_id,
        "block_id": item.block_id,
        "chunk_id": item.chunk_id,
        "chunk_kind": item.chunk_kind,
        "page_no": item.page_no,
        "citation_tag": f"[{item.doc_id}|{block_or_chunk_id}|p.{item.page_no}]",
        "evidence_role": item.evidence_role,
        "canonical_grade": item.canonical_grade,
        "header_context": item.header_context,
        "body_text": item.body_text,
        "footnote_text": item.footnote_text,
        "trust_level": item.trust_level,
        "can_promote_numbers_as_verified_fact": item.can_promote_numbers_as_verified_fact,
    }


def _join_sections(structured: str, mechanism: str | None) -> str:
    mechanism_body = mechanism if mechanism else NO_MECHANISM_NOTE
    return f"{STRUCTURED_HEADER}\n{structured}\n\n{MECHANISM_HEADER}\n{mechanism_body}"


def _abstained(
    response: QueryResponse,
    *,
    reason: str | None,
    citations: list[AnswerCitation] | None = None,
) -> GroundedAnswer:
    return GroundedAnswer(
        query=response.query,
        route=response.route,
        abstained=True,
        abstention_reason=reason,
        answer_text=ABSTAIN_TEXT,
        query_response=response,
        citations=list(citations or []),
        warnings=[],
        structured_answer_text=None,
        mechanism_answer_text=None,
    )


def _abstain_reason(response: QueryResponse) -> str | None:
    if response.abstention_reason:
        return response.abstention_reason
    gated = response.gated_structured_facts
    if gated is not None and gated.abstention_reason:
        return gated.abstention_reason
    return "insufficient_evidence"


def _warning_names(gated: GatedQueryResult) -> list[str]:
    flags = {
        "cross_document_synthesis_warning": gated.cross_document_synthesis_warning,
        "multi_condition_bucket_warning": gated.multi_condition_bucket_warning,
        "multi_source_values": gated.multi_source_values,
    }
    return [name for name in _WARNING_FLAGS if flags[name]]


def _cell_citation(fact: GatedPropertyFact) -> str:
    page = fact.citation.evidence_page or 0
    return f"[{fact.citation.doc_id}|{fact.citation.block_id}|p.{page}]"


def _condition_summary(conditions: ConditionEcho) -> str:
    return " ".join(
        (
            f"condition_state={_fmt(conditions.condition_state)}",
            f"test_standard_raw={_fmt(conditions.test_standard_raw)}",
            f"specimen_code={_fmt(conditions.specimen_code)}",
            f"condition_temp_c={_fmt(conditions.condition_temp_c)}",
            f"condition_humidity_pct={_fmt(conditions.condition_humidity_pct)}",
            f"condition_load_mpa={_fmt(conditions.condition_load_mpa)}",
            f"condition_thickness_mm={_fmt(conditions.condition_thickness_mm)}",
            f"condition_frequency_hz={_fmt(conditions.condition_frequency_hz)}",
        )
    )


def _si_summary(fact: GatedPropertyFact) -> str:
    return " ".join(
        (
            f"si_lower={_fmt(fact.si_lower)}",
            f"si_lower_inclusive={_fmt(fact.si_lower_inclusive)}",
            f"si_upper={_fmt(fact.si_upper)}",
            f"si_upper_inclusive={_fmt(fact.si_upper_inclusive)}",
            f"si_unit={_fmt(fact.si_unit)}",
        )
    )


def _fmt(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        if not math.isfinite(value):
            return "null"
        return format(value, ".12g")
    return str(value)


def _answer_content_hash(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
    payload = json.dumps(
        {"passages": [dict(item) for item in passages], "query": query},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _user_prompt(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
    blocks = [_render_passage(passage) for passage in passages]
    context = "\n\n".join(blocks) if blocks else "(no passages)"
    return f"Question:\n{query}\n\nPassages:\n{context}"


def _verifier_user_prompt(
    query: str,
    passages: Sequence[Mapping[str, Any]],
    draft: str,
) -> str:
    return f"{_user_prompt(query, passages)}\n\nDraft Answer:\n{draft}"


def _verifier_content_hash(
    query: str,
    passages: Sequence[Mapping[str, Any]],
    draft: str,
) -> str:
    payload = json.dumps(
        {
            "draft": draft,
            "passages": [dict(item) for item in passages],
            "query": query,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        allow_nan=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _render_passage(passage: Mapping[str, Any]) -> str:
    """Print the 3-part citation tag, or JSON when the coordinate is incomplete."""

    rendered = _format_passage(passage)
    if rendered is not None:
        return rendered
    return json.dumps(
        dict(passage),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        allow_nan=False,
    )


def _format_passage(passage: Mapping[str, Any]) -> str | None:
    doc_id = passage.get("doc_id")
    page_no = passage.get("page_no")
    block_id = passage.get("block_id")
    chunk_id = passage.get("chunk_id")
    middle = block_id if isinstance(block_id, str) and block_id else chunk_id
    if not isinstance(doc_id, str) or not doc_id:
        return None
    if not isinstance(middle, str) or not middle:
        return None
    if isinstance(page_no, bool) or not isinstance(page_no, int):
        return None
    tag = passage.get("citation_tag")
    if not isinstance(tag, str) or not tag:
        tag = f"[{doc_id}|{middle}|p.{page_no}]"
    role = passage.get("evidence_role", "")
    if "can_promote_numbers" in passage:
        promote = _prompt_flag(passage.get("can_promote_numbers"))
    elif "can_promote_numbers_as_verified_fact" in passage:
        promote = _prompt_flag(passage.get("can_promote_numbers_as_verified_fact"))
    else:
        promote = ""
    lines = [f"{tag} role={role} can_promote_numbers={promote}"]
    for label, key in (
        ("header", "header_context"),
        ("body", "body_text"),
        ("footnote", "footnote_text"),
    ):
        if key not in passage or passage[key] in (None, ""):
            continue
        lines.append(f"{label}: {passage[key]}")
    return "\n".join(lines)


def _prompt_flag(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


__all__ = [
    "ABSTAIN_TEXT",
    "AnswerCitation",
    "GroundedAnswer",
    "SynthesizeFn",
    "VerifyAnswerFn",
    "dashscope_answer_synthesizer",
    "dashscope_answer_verifier",
    "render_gated_facts_answer",
    "synthesize_grounded_answer",
]
