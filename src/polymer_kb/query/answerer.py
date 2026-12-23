"""Grounded answer synthesis over a routed ``QueryResponse``.

Mode A renders gated facts with no model call. Mode B asks a synthesizer for
literature text and keeps only citations that match retrieved passages.
Mode C keeps the two sections in separate fields and in the rendered text.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.query.models import ConditionEcho, GatedPropertyFact, GatedQueryResult
from polymer_kb.query.retriever import EvidenceItem, QueryResponse, StageCallback, _emit_stage
from polymer_kb.query.router import RouteDecision

ABSTAIN_TEXT = "ABSTAIN: insufficient evidence in provided context"
STRUCTURED_HEADER = "[Verified Structured Properties]"
MECHANISM_HEADER = "[Literature Mechanism Context]"
NO_MECHANISM_NOTE = "No grounded literature mechanism was available."
_NO_MECHANISM_WARNING = "no_grounded_literature_mechanism"
_VERIFICATION_FALLBACK_WARNING = "answer_verification_fallback"
_VERIFICATION_CITATION_GUARD_WARNING = "answer_verification_citation_guard_fallback"
logger = logging.getLogger(__name__)
_WARNING_FLAGS = (
    "cross_document_synthesis_warning",
    "multi_condition_bucket_warning",
    "multi_source_values",
)
_CITATION_RE = re.compile(r"\[([^\[\]|]+)\|([^\[\]|]+)\|p\.(\d+)\]")
_SYSTEM_PROMPT = (
    "You are a grounded polymer knowledge assistant. "
    "Write a concise, high-signal answer in the same language as the question. "
    "Prefer 3-5 concise bullet points (~180-350 Chinese characters or ~120-220 "
    "English words when sufficient), staying close to the passage wording "
    "rather than expanding into textbook phrasing, avoiding repeated points, "
    "and avoiding decorative markdown bloat. "
    "State ONLY facts, mechanisms, relationships, and qualifiers explicitly "
    "written in the passages. Never add external textbook chemistry or physics "
    "explanations that are not present in the passages. "
    "Never add unstated chemical formulas or bond structures (e.g., bond "
    "equations or functional group formulas not present in the passage), "
    "unstated numeric thresholds or illustrative examples (e.g., '>=300 rad/min'), "
    "or unstated contrastive/concessive comparisons (e.g., 'despite ...', "
    "'whereas ...'). "
    "Preserve the exact causal direction, scope, and qualifiers. Never strengthen "
    "low shrinkage to no shrinkage, or decreased to significantly decreased, and "
    "never claim an improvement over a baseline unless the passage makes that "
    "comparison. "
    "When a passage relates multiple variables to an intermediate or final effect "
    "(especially when one variable increases and another decreases to produce the "
    "same outcome), verify each variable's direction (increase/decrease, higher/lower) "
    "independently and preserve each variable's exact verb/direction from the passage. "
    "NEVER combine oppositely-acting variables under a single verb (e.g., do not "
    "write 'increasing A or B raises Y' when the passage states 'increasing A and "
    "decreasing B raises Y'), NEVER invent parenthetical numeric examples "
    "(e.g., '（如 400 ...）') not printed in the passage, and check that your own "
    "clauses do not contradict each other. "
    "Keep each mechanism attributed strictly to the exact material, formulation, "
    "or condition stated in its passage. Do not blend or generalize mechanisms "
    "across different materials or regimes. "
    "When the passages address the mechanism or finding, cite each supporting "
    "passage inline as [doc_id|block_id|p.N]. "
    "Cite every sentence that contains a factual or causal claim inline with "
    "[doc_id|block_id|p.N]. Do not add an uncited summary or concluding paragraph. "
    "Copy the exact 3-part coordinate tag [doc_id|block_id|p.N] printed at the "
    "start of each passage; never omit doc_id. "
    f"ONLY output {ABSTAIN_TEXT} as the entire standalone response when NONE of "
    "the passages address the topic, material, or mechanism at all. NEVER append "
    f"{ABSTAIN_TEXT} or a 'no passage describes / missing details' disclaimer "
    "bullet to an answer that already has supported points. "
    "Never invent facts, numbers, grades, or citations. "
    "Never promote numbers from a raw_table_context passage as verified structured facts. "
    "Use only the passages provided."
)
_DIFF_VERIFIER_SYSTEM_PROMPT = (
    "You audit numbered Draft Answer segments (S1, S2, ...) against Passages only. "
    "The Question sets the output language for any replacement text. "
    "First inspect EVERY segment S1..Sn carefully against Passages and list any "
    'actual factual defects in "issues" (empty [] if none). '
    'Keep EACH string in "issues" ultra-brief (at most 12 English words or 20 '
    "Chinese characters, e.g., 'S2: inverted feed rate'); NEVER write "
    'multi-sentence explanations in "issues", and NEVER nitpick harmless synonym '
    "wording (e.g., '良好尺寸稳定性' vs '能很好地保持尺寸稳定性'). "
    "Check specifically for these defects: "
    "(i) causal direction inversions AND multi-variable sign conflation "
    "(增大 vs 减小, 加料量 vs 转速, screw speed versus feed rate, increase versus "
    "decrease, positive versus negative correlation): for ANY segment mentioning "
    "two or more input variables affecting an intermediate or final outcome "
    "(e.g., 'A or B increases Y', '提高 A 或增大 B 可提升 Y'), check EACH variable's "
    "sign (+ / -) independently against BOTH intermediate and final outcomes in "
    "the cited Passage; if the passage specifies opposite directions (e.g., "
    "increasing A and decreasing B raises Y), merging them under one verb or "
    "flipping an intermediate sign inside a long bullet is a CRITICAL factual defect "
    "that MUST be patched! Also check for intra-sentence self-contradictions (e.g., "
    "first claiming increasing B raises Y, then claiming high B lowers Y); "
    "(ii) degree or scope upgrades (e.g., 良好 upgraded to 最优, >90% plus oligomers "
    "upgraded to 完全转化为单体, ordinary step upgraded to 关键步骤, 'primarily' when "
    "passage does not say primarily, most, second, smallest, no shrinkage, "
    "significantly, superior); "
    "(iii) unstated chemical formulas or bond structures, or unstated numeric "
    "thresholds or parenthetical illustrative examples (e.g., '（如400 ...）' or "
    "'(e.g., 5 ...)' not printed in Passages); "
    "(iv) overstating or extending a mechanism or property change to a component, "
    "material, or regime whose passage does not specify it (e.g., claiming 'both "
    "materials increase X' or '均增大' when passage only states A > B, or turning "
    "a standalone property value such as Td5% into an unstated interfacial mechanism); "
    "(v) unstated contrastive/concessive clauses ('despite', 'whereas'), uncited "
    "summary/concluding lines, or 'No passage describes...' / missing-details "
    "disclaimers (drop them). "
    "STRICT NO STYLISTIC REWRITES: DO NOT rephrase, polish, reorder, or copyedit "
    "segments that are already factually supported by Passages and validly cited. "
    'ONLY emit "edits" for segments with a real defect listed in "issues". '
    "Leave every defect-free segment untouched. "
    "STRICT NO AUDIT META-COMMENTARY: NEVER include audit commentary, explanations, "
    "or notes such as '原文未明确指出...' or 'the passage does not state...' "
    'inside "edits[].text". Put brief audit notes ONLY inside "issues", and keep '
    '"edits[].text" clean final answer prose only (delete unsupported clauses or '
    "drop the segment). "
    "Drop a pure heading segment if all bullets under it are dropped. "
    "Every replacement text MUST preserve valid inline 3-part citation tags "
    "[doc_id|block_id|p.N] exactly as printed on Passages. Never invent a tag. "
    "Output compact JSON ONLY with issues-first key order: "
    'if every segment is faithfully supported, return {"issues":[],"verdict":"pass","edits":[]}; '
    "if real factual defects exist, return "
    '{"issues":["S2: concise defect"],"verdict":"patch","edits":[{"id":"S2","action":"replace","text":"..."},'
    '{"id":"S4","action":"drop"}]}; '
    'if no factual claim remains supported, return {"issues":["no supported claims"],"verdict":"abstain","edits":[]}.'
)
_VERIFIER_SYSTEM_PROMPT = _DIFF_VERIFIER_SYSTEM_PROMPT
_LINE_PREFIX_RE = re.compile(r"^[ \t]*(?:[-*+•][ \t]+|\d+[.)][ \t]+)")
_BULLET_MARKER_RE = re.compile(r"(?:[-*+•][ \t]+|\d+[.)][ \t]+)$")
_TRAILING_TAGS_RE = re.compile(r"(?:[ \t]*\[[^\[\]|]+\|[^\[\]|]+\|p\.\d+\])+")
_CODE_FENCE_RE = re.compile(r"^```(?:json)?[ \t]*\r?\n(.*?)\r?\n```$", re.DOTALL | re.IGNORECASE)
_ABBREV_RE = re.compile(
    r"(?:^|[\s(\[])(?:p|e\.g|i\.e|fig|tab|eq|vs|wt|vol|ca|al|dr|mr|ms|no|st|ref)\.$",
    re.IGNORECASE,
)
_CITATION_TOKEN_SPLIT_RE = re.compile(r"(\[[^\[\]|]+\|[^\[\]|]+\|p\.\d+\])")
_ORPHAN_PUNCT_LINE_RE = re.compile(
    r"^[ \t]*(?:(?:[-*+•][ \t]+|\d+[.)][ \t]+))?[ \t。；;，,、：:.\-—–]+[ \t]*$"
)
_ORPHAN_CITATION_LINE_RE = re.compile(
    r"^[ \t]*(?:(?:[-*+•][ \t]+|\d+[.)][ \t]+))?"
    r"[ \t。；;，,、：:.\-—–]*"
    r"(?:\[[^\[\]|]+\|[^\[\]|]+\|p\.\d+\][ \t。；;，,、：:.\-—–]*)+$"
)
_LEADING_ORPHAN_PUNCT_RE = re.compile(
    r"^([ \t]*(?:[-*+•][ \t]+|\d+[.)][ \t]+)?)[；;，,、：:]+[ \t]*"
)
_PAIRED_ZH_PUNCT_RE = re.compile(r"[；;，,、：:][ \t]*([。！？])")
_PAIRED_EN_PUNCT_RE = re.compile(r"[；;，,、][ \t]*([.!?])")
_REPEATED_ZH_PUNCT_RE = re.compile(r"([。！？；])[ \t]*\1+")
_ZH_SENT_END = frozenset("。！？；")
_EN_SENT_END = frozenset(".!?")
_ZH_CLOSERS = frozenset("”」』’）】》)")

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
class _DraftSegment:
    """One addressable sentence/line unit inside a draft for diff verification."""

    seg_id: str
    leading: str
    text: str
    trailing: str


@dataclass(frozen=True, slots=True)
class _MechanismSynthesis:
    abstained: bool
    reason: str | None
    text: str | None
    citations: list[AnswerCitation]
    warnings: tuple[str, ...] = ()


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
    prompt_version: str = "answer-v6",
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
    prompt_version: str = "answer-verify-v6",
) -> VerifyAnswerFn:
    """Build a temperature-0 diff-based verifier cached by draft, passages, and query."""

    fallback_local = threading.local()

    def verify(query: str, passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        fallback_local.used_fallback = False
        if not draft.strip() or draft.strip() == ABSTAIN_TEXT:
            return ABSTAIN_TEXT
        segments = segment_draft_for_verification(draft)
        if not segments:
            return ABSTAIN_TEXT
        content_hash = _verifier_content_hash(query, passages, draft)
        messages = (
            {"role": "system", "content": _DIFF_VERIFIER_SYSTEM_PROMPT},
            {"role": "user", "content": _verifier_user_prompt(query, passages, draft, segments)},
        )
        response = client.extract_structured(
            content_hash,
            messages,
            model_id,
            prompt_version,
            prompt_version,
            temperature=0.0,
            response_format={"type": "json_object"},
            max_tokens=1024,
        )
        payload = _parse_verifier_payload(response)
        if payload is None:
            raw_content = getattr(response, "content", "")
            if isinstance(raw_content, str) and ABSTAIN_TEXT in raw_content:
                return ABSTAIN_TEXT
            fallback_local.used_fallback = True
            logger.warning(
                "answer verifier returned unparseable payload; falling back to Stage-1 draft"
            )
            return draft
        applied = apply_verification_diff(draft, segments, payload)
        if applied is None:
            fallback_local.used_fallback = True
            logger.warning(
                "answer verifier returned unrecognized verdict; falling back to Stage-1 draft"
            )
            return draft
        return applied

    verify._fallback_local = fallback_local  # type: ignore[attr-defined]
    return verify


def segment_draft_for_verification(draft: str) -> list[_DraftSegment]:
    """Split ``draft`` into numbered units with lossless roundtrip separators."""

    if not draft:
        return []
    segments: list[_DraftSegment] = []
    pending_leading = ""
    for raw_line in draft.splitlines(keepends=True):
        body, newline = _split_newline(raw_line)
        if not body.strip():
            if segments:
                last = segments[-1]
                segments[-1] = _DraftSegment(
                    seg_id=last.seg_id,
                    leading=last.leading,
                    text=last.text,
                    trailing=last.trailing + raw_line,
                )
            else:
                pending_leading += raw_line
            continue
        prefix_match = _LINE_PREFIX_RE.match(body)
        if prefix_match is not None:
            line_leading = prefix_match.group(0)
            content = body[prefix_match.end() :]
        else:
            lead_len = len(body) - len(body.lstrip(" \t"))
            line_leading = body[:lead_len]
            content = body[lead_len:]
        if not content.strip():
            if segments:
                last = segments[-1]
                segments[-1] = _DraftSegment(
                    seg_id=last.seg_id,
                    leading=last.leading,
                    text=last.text,
                    trailing=last.trailing + raw_line,
                )
            else:
                pending_leading += raw_line
            continue
        pieces = _split_sentences_lossless(content)
        for idx, (seg_text, seg_trail) in enumerate(pieces):
            leading = (pending_leading + line_leading) if idx == 0 else ""
            pending_leading = ""
            trailing = seg_trail + (newline if idx == len(pieces) - 1 else "")
            segments.append(
                _DraftSegment(
                    seg_id=f"S{len(segments) + 1}",
                    leading=leading,
                    text=seg_text,
                    trailing=trailing,
                )
            )
    return segments


def apply_verification_diff(
    draft: str,
    segments: Sequence[_DraftSegment],
    payload: Mapping[str, Any],
) -> str | None:
    """Apply a diff verifier JSON payload to ``segments``.

    Returns ``None`` when the verdict is unrecognized or invalid so callers can
    conservatively fall back to ``draft``.
    """

    verdict = payload.get("verdict")
    if not isinstance(verdict, str):
        return None
    verdict = verdict.strip().lower()
    if verdict == "pass":
        return draft
    if verdict == "abstain":
        return ABSTAIN_TEXT
    if verdict != "patch":
        return None
    raw_edits = payload.get("edits")
    if not isinstance(raw_edits, list):
        return draft
    known_ids = {seg.seg_id for seg in segments}
    actions: dict[str, tuple[str, str | None]] = {}
    for entry in raw_edits:
        if not isinstance(entry, Mapping):
            continue
        seg_id = entry.get("id")
        action = entry.get("action")
        if not isinstance(seg_id, str) or seg_id not in known_ids:
            continue
        if not isinstance(action, str):
            continue
        normalized_action = action.strip().lower()
        if normalized_action == "drop":
            actions[seg_id] = ("drop", None)
        elif normalized_action == "replace":
            text = entry.get("text")
            if isinstance(text, str) and text.strip():
                actions[seg_id] = ("replace", text.strip())
    if not actions:
        return draft
    parts: list[str] = []
    carry_prefix = ""
    carry_newline = False
    for seg in segments:
        op = actions.get(seg.seg_id)
        if op is not None and op[0] == "drop":
            if "\n" in seg.trailing or "\r" in seg.trailing:
                carry_prefix = ""
                carry_newline = True
            elif _BULLET_MARKER_RE.search(seg.leading):
                carry_prefix = seg.leading
            continue
        leading = seg.leading
        if carry_prefix:
            if not leading:
                leading = carry_prefix
            carry_prefix = ""
        if carry_newline:
            if (
                parts
                and not parts[-1].endswith(("\n", "\r"))
                and not leading.startswith(("\n", "\r"))
            ):
                parts.append("\n")
            carry_newline = False
        if op is not None and op[0] == "replace" and op[1] is not None:
            replacement = _strip_duplicate_bullet(leading, op[1])
            parts.append(f"{leading}{replacement}{seg.trailing}")
        else:
            parts.append(f"{leading}{seg.text}{seg.trailing}")
    patched = _clean_dropped_punctuation("".join(parts))
    if not patched:
        return ABSTAIN_TEXT
    return patched


def synthesize_grounded_answer(
    response: QueryResponse,
    *,
    synthesize_fn: SynthesizeFn | None = None,
    verify_fn: VerifyAnswerFn | None = None,
    on_stage: StageCallback | None = None,
) -> GroundedAnswer:
    """Synthesize Mode A, B, or C. A failed gate never calls ``synthesize_fn``.

    ``verify_fn`` defaults to ``None``. Mode A never calls it. Mode B and Mode C
    call it only after a non-abstained literature draft.
    """

    mode = response.route.mode
    if mode == "A":
        return _mode_a(response)
    if mode == "B":
        return _mode_b(response, synthesize_fn, verify_fn, on_stage=on_stage)
    if mode == "C":
        return _mode_c(response, synthesize_fn, verify_fn, on_stage=on_stage)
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
    *,
    on_stage: StageCallback | None = None,
) -> GroundedAnswer:
    if response.abstained or not response.mechanism_context:
        return _abstained(response, reason=_abstain_reason(response))
    mechanism = _synthesize_mechanism(response, synthesize_fn, verify_fn, on_stage=on_stage)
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
        warnings=list(mechanism.warnings),
        structured_answer_text=None,
        mechanism_answer_text=mechanism.text,
    )


def _mode_c(
    response: QueryResponse,
    synthesize_fn: SynthesizeFn | None,
    verify_fn: VerifyAnswerFn | None = None,
    *,
    on_stage: StageCallback | None = None,
) -> GroundedAnswer:
    gated = response.gated_structured_facts
    if response.abstained or gated is None or gated.abstained:
        return _abstained(response, reason=_abstain_reason(response))
    structured, citations, warnings = render_gated_facts_answer(gated)
    mechanism_text: str | None = None
    mechanism_missing = True
    if response.mechanism_context and synthesize_fn is not None:
        mechanism = _synthesize_mechanism(response, synthesize_fn, verify_fn, on_stage=on_stage)
        if not mechanism.abstained:
            mechanism_text = mechanism.text
            citations = [*citations, *mechanism.citations]
            warnings = [*warnings, *mechanism.warnings]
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
    *,
    on_stage: StageCallback | None = None,
) -> _MechanismSynthesis:
    if synthesize_fn is None:
        raise RuntimeError("synthesize_fn is required for Mode B/C grounded answers")
    passages = [_passage(item) for item in response.mechanism_context]
    _emit_stage(
        on_stage,
        "synthesizing",
        {"passages": len(passages), "mode": response.route.mode},
    )
    raw_answer = synthesize_fn(response.query, passages)
    if not isinstance(raw_answer, str):
        raw_answer = str(raw_answer)
    cleaned_raw = _strip_trailing_abstain_disclaimer(raw_answer, response.mechanism_context)
    if cleaned_raw is None or not cleaned_raw.strip():
        return _MechanismSynthesis(
            abstained=True,
            reason="insufficient_evidence",
            text=None,
            citations=[],
        )
    raw_answer = cleaned_raw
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
    _emit_stage(on_stage, "verifying", {"passages": len(passages)})
    repaired, verifier_fallback = _repair_answer(
        verify_fn, response.query, passages, raw_answer
    )
    if repaired is None:
        return _MechanismSynthesis(
            abstained=False,
            reason=None,
            text=raw_answer,
            citations=stage1_citations,
            warnings=(_VERIFICATION_FALLBACK_WARNING,),
        )
    fallback_warnings = (_VERIFICATION_FALLBACK_WARNING,) if verifier_fallback else ()
    cleaned_repaired = _strip_trailing_abstain_disclaimer(repaired, response.mechanism_context)
    if cleaned_repaired is None or not cleaned_repaired.strip():
        return _MechanismSynthesis(
            abstained=True,
            reason="insufficient_evidence",
            text=None,
            citations=[],
        )
    repaired = cleaned_repaired
    verified_citations = _verify_citations(repaired, response.mechanism_context)
    repaired_keeps_support = any(item.verified for item in verified_citations)
    # A verifier that strips every previously valid tag must not replace Stage 1.
    if repaired_keeps_support or not stage1_citations:
        return _MechanismSynthesis(
            abstained=False,
            reason=None,
            text=repaired,
            citations=verified_citations,
            warnings=fallback_warnings,
        )
    return _MechanismSynthesis(
        abstained=False,
        reason=None,
        text=raw_answer,
        citations=stage1_citations,
        warnings=(*fallback_warnings, _VERIFICATION_CITATION_GUARD_WARNING),
    )


def _strip_trailing_abstain_disclaimer(
    text: str,
    items: Sequence[EvidenceItem],
) -> str | None:
    """Drop disclaimer lines containing ``ABSTAIN_TEXT`` when valid cited lines remain."""

    stripped = text.strip()
    if stripped == ABSTAIN_TEXT:
        return None
    if ABSTAIN_TEXT not in text:
        return text
    kept_lines = [line for line in text.splitlines() if ABSTAIN_TEXT not in line]
    remaining = re.sub(r"(?:\r?\n){3,}", "\n\n", "\n".join(kept_lines)).strip()
    if not remaining:
        return None
    citations = _verify_citations(remaining, items)
    if not any(item.verified for item in citations):
        return None
    return remaining


def _repair_answer(
    verify_fn: VerifyAnswerFn,
    query: str,
    passages: Sequence[Mapping[str, Any]],
    raw_answer: str,
) -> tuple[str | None, bool]:
    """Return ``(repaired_text, used_fallback)``.

    Returns ``(None, True)`` when the verifier itself fails with an exception.
    Reports ``used_fallback=True`` when ``dashscope_answer_verifier`` falls
    back to the Stage-1 draft via its thread-local marker.
    """

    fallback_local = getattr(verify_fn, "_fallback_local", None)
    if fallback_local is not None:
        fallback_local.used_fallback = False
    try:
        repaired = verify_fn(query, passages, raw_answer)
    except Exception:  # noqa: BLE001 - a verifier glitch must not fail the answer
        return None, True
    used_fallback = (
        bool(getattr(fallback_local, "used_fallback", False))
        if fallback_local is not None
        else False
    )
    if not isinstance(repaired, str):
        repaired = str(repaired)
    return repaired, used_fallback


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
    segments: Sequence[_DraftSegment] | None = None,
) -> str:
    if segments:
        numbered = "\n".join(f"{seg.seg_id}: {seg.text}" for seg in segments)
    else:
        numbered = draft
    return f"{_user_prompt(query, passages)}\n\nDraft Answer:\n{numbered}"


def _parse_verifier_payload(response: Any) -> Mapping[str, Any] | None:
    parsed = getattr(response, "parsed_json", None)
    if isinstance(parsed, Mapping):
        return parsed
    content = getattr(response, "content", None)
    if not isinstance(content, str):
        return None
    stripped = content.strip()
    if not stripped:
        return None
    fence_match = _CODE_FENCE_RE.match(stripped)
    if fence_match is not None:
        stripped = fence_match.group(1).strip()
    try:
        loaded = json.loads(stripped)
    except json.JSONDecodeError:
        return None
    return loaded if isinstance(loaded, Mapping) else None


def _split_newline(raw_line: str) -> tuple[str, str]:
    if raw_line.endswith("\r\n"):
        return raw_line[:-2], "\r\n"
    if raw_line.endswith(("\n", "\r")):
        return raw_line[:-1], raw_line[-1]
    return raw_line, ""


def _split_sentences_lossless(content: str) -> list[tuple[str, str]]:
    """Split a single line's content into ``(text, trailing_ws)`` pairs."""

    pieces: list[tuple[str, str]] = []
    n = len(content)
    start = 0
    bracket_depth = 0
    i = 0
    while i < n:
        ch = content[i]
        if ch == "[":
            bracket_depth += 1
            i += 1
            continue
        if ch == "]":
            if bracket_depth > 0:
                bracket_depth -= 1
            i += 1
            continue
        if bracket_depth == 0:
            end_idx: int | None = None
            if ch in _ZH_SENT_END:
                end_idx = i + 1
                while end_idx < n and content[end_idx] in _ZH_CLOSERS:
                    end_idx += 1
            elif ch in _EN_SENT_END:
                next_idx = i + 1
                while next_idx < n and content[next_idx] in _ZH_CLOSERS:
                    next_idx += 1
                if next_idx < n and content[next_idx] in " \t":
                    prefix = content[start : i + 1]
                    if ch != "." or not _ABBREV_RE.search(prefix):
                        end_idx = next_idx
            if end_idx is not None:
                tag_match = _TRAILING_TAGS_RE.match(content, end_idx)
                if tag_match is not None:
                    end_idx = tag_match.end()
                ws_end = end_idx
                while ws_end < n and content[ws_end] in " \t":
                    ws_end += 1
                if ws_end < n:
                    pieces.append((content[start:end_idx], content[end_idx:ws_end]))
                    start = ws_end
                    i = ws_end
                    continue
                tail_start = len(content.rstrip(" \t"))
                pieces.append((content[start:tail_start], content[tail_start:]))
                return pieces
        i += 1
    if start < n:
        tail_start = len(content.rstrip(" \t"))
        if tail_start > start:
            pieces.append((content[start:tail_start], content[tail_start:]))
        elif pieces:
            prev_text, prev_ws = pieces[-1]
            pieces[-1] = (prev_text, prev_ws + content[start:])
        else:
            pieces.append((content[start:], ""))
    return pieces


def _clean_dropped_punctuation(text: str) -> str:
    """Remove orphan punctuation and citation-only lines left after diff drops."""

    cleaned_lines: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip(" \t")
        stripped = line.strip()
        if not stripped:
            cleaned_lines.append("")
            continue
        hr_compact = re.sub(r"\s+", "", stripped)
        is_hr = len(hr_compact) >= 3 and set(hr_compact) <= {"-", "*"}
        if not is_hr and (
            _ORPHAN_PUNCT_LINE_RE.match(line) or _ORPHAN_CITATION_LINE_RE.match(line)
        ):
            continue
        line = _LEADING_ORPHAN_PUNCT_RE.sub(r"\1", line)
        line = _collapse_paired_punctuation(line)
        cleaned_lines.append(line.rstrip(" \t"))
    cleaned = "\n".join(cleaned_lines)
    cleaned = re.sub(r"(?:\r?\n){3,}", "\n\n", cleaned)
    return cleaned.strip()


def _collapse_paired_punctuation(line: str) -> str:
    parts = _CITATION_TOKEN_SPLIT_RE.split(line)
    for idx in range(0, len(parts), 2):
        part = _PAIRED_ZH_PUNCT_RE.sub(r"\1", parts[idx])
        part = _PAIRED_EN_PUNCT_RE.sub(r"\1", part)
        part = _REPEATED_ZH_PUNCT_RE.sub(r"\1", part)
        parts[idx] = part
    return "".join(parts)


def _strip_duplicate_bullet(leading: str, replacement: str) -> str:
    if not _BULLET_MARKER_RE.search(leading):
        return replacement
    match = _LINE_PREFIX_RE.match(replacement)
    if match is None:
        return replacement
    stripped = replacement[match.end() :].lstrip()
    return stripped if stripped else replacement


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
    "apply_verification_diff",
    "dashscope_answer_synthesizer",
    "dashscope_answer_verifier",
    "render_gated_facts_answer",
    "segment_draft_for_verification",
    "synthesize_grounded_answer",
]
