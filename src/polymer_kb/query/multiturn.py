"""Deterministic, zero-LLM multi-turn coreference resolution for Polymer-KB.

Resolves elliptical and anaphoric follow-up questions (pronouns, condition
pivots, property pivots, mechanism follow-ups, and constraint relaxations)
into clean standalone natural-language queries that ``route_query()`` parses
directly without introducing synthetic bracket tags or cross-topic pollution.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.query.router import (
    _FAMILY_SPECS,
    _UNSUPPORTED_FAMILY_RE,
    _find_families,
    _find_grades,
    _find_properties,
    _has_mechanism,
    _prepare,
)

_MAX_SUMMARY_CHARS = 300

_EXTRA_PROPERTY_SPECS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"熔融指数|熔体流动速率|熔指|(?<![A-Za-z0-9])(?:MFR|MFI)(?![A-Za-z0-9])", re.IGNORECASE), "mfr"),
    (re.compile(r"阻燃性|阻燃|(?<![A-Za-z0-9])flame\s+retard\w*(?![A-Za-z0-9])", re.IGNORECASE), "ul94_rating"),
)

_PROPERTY_LABELS: dict[str, tuple[str, str]] = {
    "tensile_strength": ("拉伸强度", "tensile strength"),
    "tensile_modulus": ("拉伸模量", "tensile modulus"),
    "flexural_strength": ("弯曲强度", "flexural strength"),
    "flexural_modulus": ("弯曲模量", "flexural modulus"),
    "impact": ("缺口冲击强度", "impact strength"),
    "notched_impact_kj_m2": ("缺口冲击强度", "notched impact strength"),
    "notched_impact_j_m": ("缺口冲击强度", "notched impact strength"),
    "elongation_at_break": ("断裂伸长率", "elongation at break"),
    "hdt": ("热变形温度", "HDT"),
    "glass_transition_temp": ("玻璃化转变温度", "Tg"),
    "melting_temp": ("熔融温度", "melting point"),
    "density": ("密度", "density"),
    "water_absorption_24h": ("吸水率", "water absorption"),
    "mold_shrinkage": ("成型收缩率", "mold shrinkage"),
    "volume_resistivity": ("体积电阻率", "volume resistivity"),
    "dielectric_constant": ("介电常数", "dielectric constant"),
    "cte": ("线膨胀系数", "CTE"),
    "ul94_rating": ("阻燃等级", "UL94 rating"),
    "mfr": ("熔融指数", "MFR"),
}

_UNIT_PROPERTY_HINTS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"GPa|MPa|psi", re.IGNORECASE), ("tensile_strength", "flexural_strength", "tensile_modulus", "flexural_modulus")),
    (re.compile(r"°C|℃|°F|℉|(?<![A-Za-z0-9])K(?![A-Za-z])"), ("hdt", "glass_transition_temp", "melting_temp")),
    (re.compile(r"kJ/m²|kJ/m2|kJ/m\^2|J/m²|J/m2|J/m", re.IGNORECASE), ("notched_impact_kj_m2", "notched_impact_j_m", "impact")),
    (re.compile(r"g/cm³|g/cm3", re.IGNORECASE), ("density",)),
    (re.compile(r"%", re.IGNORECASE), ("elongation_at_break", "water_absorption_24h", "mold_shrinkage")),
    (re.compile(r"V-[012]|5V[AB]|(?<![A-Za-z0-9\-@/])HB(?![A-Za-z0-9\-@/])", re.IGNORECASE), ("ul94_rating",)),
)

_DRY_COND_RE = re.compile(
    r"干态|干性|dry\s+as\s+molded|(?<![A-Za-z0-9])DAM(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])dry(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_WET_COND_RE = re.compile(
    r"湿态|调节态|调湿态|50\s*%\s*RH|(?<![A-Za-z0-9])conditioned(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])cond\.?(?![A-Za-z0-9])",
    re.IGNORECASE,
)

_CJK_RE = re.compile(r"[\u4e00-\u9fff]")

_CN_PLURAL_PRONOUN_RE = re.compile(r"它们的|它们")
_CN_FORMER_LATTER_RE = re.compile(r"前者的|前者|后者的|后者")
_CN_SINGULAR_PRONOUN_RE = re.compile(
    r"它的|该牌号的|这个牌号的|那个牌号的|该材料的|这个材料的|那个材料的|"
    r"该牌号|这个牌号|那个牌号|该材料|这个材料|那个材料|上述|(?<!其)它"
)
_EN_PLURAL_PRONOUN_RE = re.compile(r"\b(?:their|they|them)\b", re.IGNORECASE)
_EN_SINGULAR_PRONOUN_RE = re.compile(
    r"\b(?:this|that|same)\s+grade\b|\bits\b|\bit\b",
    re.IGNORECASE,
)
_DUMMY_IT_RE = re.compile(
    r"\b(?:is|was|would|will|can|could|may|might)\s+it\s+"
    r"(?:possible|necessary|important|safe|hard|easy|better|best|"
    r"recommended|common|useful|true|clear|feasible|worth)\b|"
    r"\bif\s+it\s+(?:is|were)\b|"
    r"\bmake\s+it\b",
    re.IGNORECASE,
)
_ANY_PRONOUN_RE = re.compile(
    r"它们|该牌号|这个牌号|那个牌号|该材料|这个材料|那个材料|上述|前者|后者|(?<!其)它|"
    r"\b(?:this|that|same)\s+grade\b|\b(?:it|its|they|them|their)\b",
    re.IGNORECASE,
)

_COMPARATOR_TOKEN_RE = re.compile(
    r">=|<=|≥|≤|(?<![<>=])>(?!=)|(?<![<>=])<(?!=)|"
    r"大于等于|小于等于|不低于|不少于|不超过|高于|大于|低于|小于|至少|至多|"
    r"\bgreater\s+than\s+or\s+equal\s+to\b|\bless\s+than\s+or\s+equal\s+to\b|"
    r"\bgreater\s+than\b|\bless\s+than\b|\bat\s+least\b|\bat\s+most\b|"
    r"\babove\b|\bbelow\b|\bexceed(?:s|ed|ing)?\b",
    re.IGNORECASE,
)
_COMPARATOR_TO_SYMBOL: dict[str, str] = {
    ">=": ">=",
    "≥": ">=",
    "大于等于": ">=",
    "不低于": ">=",
    "不少于": ">=",
    "至少": ">=",
    "at least": ">=",
    "greater than or equal to": ">=",
    "<=": "<=",
    "≤": "<=",
    "小于等于": "<=",
    "不超过": "<=",
    "至多": "<=",
    "at most": "<=",
    "less than or equal to": "<=",
    ">": ">",
    "高于": ">",
    "大于": ">",
    "greater than": ">",
    "above": ">",
    "exceed": ">",
    "exceeds": ">",
    "exceeded": ">",
    "exceeding": ">",
    "<": "<",
    "低于": "<",
    "小于": "<",
    "less than": "<",
    "below": "<",
}

_CONSTRAINT_QTY_RE = re.compile(
    r"(?:>=|<=|≥|≤|>|<|不低于|不少于|不超过|高于|大于等于|大于|小于等于|小于|低于|至少|至多|"
    r"\bat\s+least\b|\bat\s+most\b|\bgreater\s+than(?:\s+or\s+equal\s+to)?\b|"
    r"\bless\s+than(?:\s+or\s+equal\s+to)?\b|\babove\b|\bbelow\b|\bexceed\w*\b)?\s*"
    r"\d+(?:\.\d+)?\s*(?:GPa|MPa|psi|kJ/m²|kJ/m2|kJ/m\^2|J/m²|J/m2|J/m|ppm/K|"
    r"g/cm³|g/cm3|Ω·cm|Ohm\*cm|°C|℃|°F|℉|K|GHz|MHz|kHz|Hz|mm|%)",
    re.IGNORECASE,
)
_CONSTRAINT_TRIGGER_RE = re.compile(
    r">=|<=|≥|≤|>|<|不低于|不少于|不超过|高于|大于等于|大于|小于等于|小于|低于|至少|至多|"
    r"放宽到|改成|改为|提高到|降低到|调整到|换成|\bwhat\s+if\b|\brelax\s+to\b|\bchange\s+to\b|"
    r"\bat\s+least\b|\bat\s+most\b|\bgreater\s+than\b|\bless\s+than\b|\babove\b|\bbelow\b",
    re.IGNORECASE,
)
_RELAX_VERB_RE = re.compile(r"如果|若|放宽到|改成|改为|调整到|提高到|降低到|换成|what\s+if|relax", re.IGNORECASE)

_LEADING_CONNECTOR_CN_RE = re.compile(r"^(?:那|那么|还有|以及|另外|再问一下|顺便问一下|再看一下|请问)\s*")
_LEADING_CONNECTOR_EN_RE = re.compile(r"^(?:and\s+|also\s+|then\s+|what\s+about\s+|how\s+about\s+)", re.IGNORECASE)

_DEFINITION_GUARD_RE = re.compile(
    r"什么是|是什么(?:意思|定义)?|定义是什么|如何测试|怎么测|\bwhat\s+is\s+(?:a|an|the\s+definition)\b|\bhow\s+to\s+measure\b",
    re.IGNORECASE,
)
_CONCEPTUAL_GUARD_RE = re.compile(
    r"为什么|为何|谁更重要|重要|作用|区别|差异|原理|意义|影响|比较|对比|哪个更|"
    r"\b(?:effect|storage|important|importance|why|how|difference|compare|comparison|vs\.?|versus|meaning|purpose|role)\b",
    re.IGNORECASE,
)
_OTHER_MATERIAL_GUARD_RE = re.compile(
    r"其[它他]|别的|另一种|\bother\s+(?:material|polymer|grade|resin)s?\b",
    re.IGNORECASE,
)
_ELLIPTICAL_CN_SUFFIX_RE = re.compile(r"(?:呢|吗|是多少|数值|参数|表现如何|怎么样)[？?。!！]*$")
_SHORT_ELLIPTICAL_CN_MARKER_RE = re.compile(r"(?:呢|吗)[？?。!！]*$")
_ELLIPTICAL_EN_PREFIX_RE = re.compile(r"^(?:what\s+about|how\s+about|and|also|check)\b", re.IGNORECASE)
_SHORT_ELLIPTICAL_EN_MARKER_RE = re.compile(r"^(?:what\s+about|how\s+about|and|also)\b", re.IGNORECASE)
_CN_COND_PIVOT_RE = re.compile(
    r"^(?:那|那么|还有|另外|再看一下|再问一下|请问)?\s*"
    r"(?:它们的?|(?<!其)它的?|该牌号的?|这个牌号的?|那个牌号的?|该材料的?|这个材料的?|那个材料的?)?\s*"
    r"(?:在|如果是|换成|改成|那)?\s*"
    r"(?:干态|干性|湿态|调节态|调湿态|50\s*%\s*RH)"
    r"(?:下|时|的时候|状态|条件|环境下|条件下|测试)?\s*"
    r"(?:呢|吗|怎么样|如何|是多少|数值|参数)?[？?。!！]*$"
)
_EN_COND_PIVOT_RE = re.compile(
    r"^(?:(?:what|how)\s+about|and|also|then|check)?\s*"
    r"(?:if\s+)?(?:(?:it|they)(?:\s+is|\s+are)?\s+)?"
    r"(?:in|under|at|for)?\s*(?:the|a)?\s*"
    r"(?:dry\s+as\s+molded|DAM|dry|conditioned|cond\.?|50\s*%\s*RH)"
    r"(?:\s+(?:state|condition|conditions))?[?.!]*$",
    re.IGNORECASE,
)

_SHORT_MECHANISM_CN_RE = re.compile(
    r"^(?:那|那么|这是|这|它)?\s*"
    r"(?:为什么|为何|原因(?:是什么|呢)?|机理(?:是什么|呢)?|机制(?:是什么|呢)?|"
    r"原理(?:是什么|呢)?|(?:能|可以)?解释(?:一下)?(?:原因|机理|机制|吗)?)"
    r"[？?。!！]*$"
)
_SHORT_MECHANISM_EN_RE = re.compile(
    r"^(?:and\s+|then\s+)?(?:"
    r"why(?:\s+is\s+that|\s+so|\s+does\s+(?:it|that)\s+happen)?|"
    r"explain(?:\s+the\s+mechanism|\s+why|\s+it|\s+this)?|"
    r"what(?:'s|\s+is)\s+the\s+(?:reason|mechanism)"
    r")[?.!]*$",
    re.IGNORECASE,
)
_UL94_ENUM_RE = re.compile(r"(?<![A-Za-z0-9])(V-[012]|5V[AB])(?![A-Za-z0-9])|(?<![A-Za-z0-9\-@/])(HB)(?![A-Za-z0-9\-@/])", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ConversationTurn:
    """Compact structured memory for one completed Q&A turn."""

    query: str
    answer_summary: str = ""
    mode: str | None = None
    grades: tuple[str, ...] = ()
    polymer_families: tuple[str, ...] = ()
    properties: tuple[str, ...] = ()
    condition_state: str | None = None


@dataclass(frozen=True, slots=True)
class RewriteResult:
    """Result of deterministic follow-up query coreference resolution."""

    original_query: str
    resolved_query: str
    rewritten: bool
    inherited_entities: tuple[str, ...] = ()
    inherited_condition: str | None = None
    reason: str | None = None


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _dedupe(items: Sequence[str]) -> tuple[str, ...]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(cleaned)
    return tuple(out)


def _has_cjk(text: str) -> bool:
    return _CJK_RE.search(text) is not None


def _extract_grades_from_text(text: str) -> list[str]:
    return _find_grades(_prepare(text), None)


def _extract_families_from_text(text: str) -> list[str]:
    prepared = _prepare(text)
    families = _find_families(prepared)
    if not families:
        for pattern, family in _FAMILY_SPECS:
            if pattern.search(prepared):
                families.append(family)
    return [fam for fam in families if fam in POLYMER_FAMILIES]


def _extract_properties_from_text(text: str) -> list[str]:
    prepared = _prepare(text)
    props = [prop.name for prop in _find_properties(prepared)]
    for pattern, name in _EXTRA_PROPERTY_SPECS:
        if pattern.search(prepared) and name not in props:
            props.append(name)
    # Also ensure canonical property names mentioned literally are captured.
    for std_name in _PROPERTY_LABELS:
        if std_name in prepared.lower() and std_name not in props:
            props.append(std_name)
    return props


def _extract_condition_state(text: str) -> str | None:
    dry = _DRY_COND_RE.search(text) is not None
    wet = _WET_COND_RE.search(text) is not None
    if dry and wet:
        return None
    if wet:
        return "conditioned"
    if dry:
        return "dry"
    return None


def _extract_from_response(
    response: Any,
) -> tuple[str | None, str, list[str], list[str], list[str], str | None]:
    mode: str | None = None
    route = _get_field(response, "route")
    raw_mode = _get_field(route, "mode") or _get_field(response, "mode")
    if isinstance(raw_mode, str) and raw_mode.strip():
        mode = raw_mode.strip()

    summary_src = (
        _get_field(response, "answer_text")
        or _get_field(response, "structured_answer_text")
        or _get_field(response, "mechanism_answer_text")
        or ""
    )
    summary = " ".join(str(summary_src).split())[:_MAX_SUMMARY_CHARS]

    grades: list[str] = []
    families: list[str] = []
    properties: list[str] = []
    cond_states: set[str] = set()

    query_resp = _get_field(response, "query_response") or response
    gated = _get_field(query_resp, "gated_structured_facts")
    if gated is not None:
        rows = _get_field(gated, "rows") or ()
        for row in rows:
            grade = _get_field(row, "canonical_grade")
            if isinstance(grade, str) and grade.strip():
                grades.append(grade.strip())
            fam = _get_field(row, "polymer_family")
            if isinstance(fam, str) and fam.strip() in POLYMER_FAMILIES:
                families.append(fam.strip())
            prop = _get_field(row, "property_name_std")
            if isinstance(prop, str) and prop.strip():
                properties.append(prop.strip())
            cond = _get_field(row, "conditions")
            state = _get_field(cond, "condition_state")
            if isinstance(state, str) and state in {"dry", "conditioned"}:
                cond_states.add(state)

        buckets = _get_field(gated, "buckets") or ()
        for bucket in buckets:
            grade = _get_field(bucket, "canonical_grade")
            if isinstance(grade, str) and grade.strip():
                grades.append(grade.strip())
            prop = _get_field(bucket, "property_name_std")
            if isinstance(prop, str) and prop.strip():
                properties.append(prop.strip())
            for fact in _get_field(bucket, "facts") or ():
                fam = _get_field(fact, "polymer_family")
                if isinstance(fam, str) and fam.strip() in POLYMER_FAMILIES:
                    families.append(fam.strip())
                cond = _get_field(fact, "conditions")
                state = _get_field(cond, "condition_state")
                if isinstance(state, str) and state in {"dry", "conditioned"}:
                    cond_states.add(state)

    inferred_cond: str | None = None
    if len(cond_states) == 1:
        inferred_cond = next(iter(cond_states))

    return mode, summary, grades, families, properties, inferred_cond


def extract_turn_context(query: str, response: Any | None = None) -> ConversationTurn:
    """Extract canonical entities, properties, and condition state from a turn."""

    raw_query = query if isinstance(query, str) else str(query or "")
    q_grades = _extract_grades_from_text(raw_query)
    q_families = _extract_families_from_text(raw_query)
    q_props = _extract_properties_from_text(raw_query)
    q_cond = _extract_condition_state(raw_query)

    mode: str | None = None
    summary = ""
    r_grades: list[str] = []
    r_families: list[str] = []
    r_props: list[str] = []
    r_cond: str | None = None
    if response is not None:
        mode, summary, r_grades, r_families, r_props, r_cond = _extract_from_response(response)

    # Prefer canonical response entities first, then explicit tokens from query.
    grades = _dedupe([*r_grades, *q_grades])
    families = _dedupe([*r_families, *q_families])
    properties = _dedupe([*r_props, *q_props])
    condition_state = q_cond or r_cond

    return ConversationTurn(
        query=raw_query,
        answer_summary=summary,
        mode=mode,
        grades=grades,
        polymer_families=families,
        properties=properties,
        condition_state=condition_state,
    )


def _normalize_history(
    history: Sequence[ConversationTurn | Mapping[str, Any]],
) -> list[ConversationTurn]:
    turns: list[ConversationTurn] = []
    for entry in history:
        if isinstance(entry, ConversationTurn):
            turns.append(entry)
            continue
        if not isinstance(entry, Mapping):
            continue
        q = entry.get("query")
        if not isinstance(q, str) or not q.strip():
            continue
        summary = str(entry.get("answer_summary") or "")[:_MAX_SUMMARY_CHARS]
        mode_val = entry.get("mode")
        mode = mode_val.strip() if isinstance(mode_val, str) and mode_val.strip() else None
        raw_grades = entry.get("grades") or ()
        raw_fams = entry.get("polymer_families") or ()
        raw_props = entry.get("properties") or ()
        cond_val = entry.get("condition_state")
        cond = cond_val if cond_val in {"dry", "conditioned"} else None

        # Backfill missing structured slots from historical query text deterministically.
        grades = _dedupe(list(raw_grades) if isinstance(raw_grades, (list, tuple)) else [])
        families = _dedupe(
            [f for f in (raw_fams if isinstance(raw_fams, (list, tuple)) else ()) if isinstance(f, str) and f in POLYMER_FAMILIES]
        )
        properties = _dedupe(list(raw_props) if isinstance(raw_props, (list, tuple)) else [])
        if not grades:
            grades = _dedupe(_extract_grades_from_text(q))
        if not families:
            families = _dedupe(_extract_families_from_text(q))
        if not properties:
            properties = _dedupe(_extract_properties_from_text(q))
        if cond is None:
            cond = _extract_condition_state(q)

        turns.append(
            ConversationTurn(
                query=q,
                answer_summary=summary,
                mode=mode,
                grades=grades,
                polymer_families=families,
                properties=properties,
                condition_state=cond,
            )
        )
    return turns


def _find_anchors(
    turns: Sequence[ConversationTurn],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], str | None]:
    grades: tuple[str, ...] = ()
    families: tuple[str, ...] = ()
    properties: tuple[str, ...] = ()
    condition_state: str | None = None
    for turn in reversed(turns):
        if not grades and turn.grades:
            grades = turn.grades
        if not families and turn.polymer_families:
            families = turn.polymer_families
        if not properties and turn.properties:
            properties = turn.properties
        if condition_state is None and turn.condition_state in {"dry", "conditioned"}:
            condition_state = turn.condition_state
        if grades and families and properties and condition_state is not None:
            break
    return grades, families, properties, condition_state


def _property_label(prop_name: str, *, chinese: bool) -> str:
    pair = _PROPERTY_LABELS.get(prop_name)
    if pair is None:
        return prop_name.replace("_", " ")
    return pair[0] if chinese else pair[1]


def _dummy_it_spans(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _DUMMY_IT_RE.finditer(text)]


def _in_spans(start: int, end: int, spans: Sequence[tuple[int, int]]) -> bool:
    return any(not (end <= s or start >= e) for s, e in spans)


def _has_anaphoric_pronoun(text: str) -> bool:
    if (
        _CN_PLURAL_PRONOUN_RE.search(text) is not None
        or _CN_FORMER_LATTER_RE.search(text) is not None
        or _CN_SINGULAR_PRONOUN_RE.search(text) is not None
        or _EN_PLURAL_PRONOUN_RE.search(text) is not None
    ):
        return True
    dummy_spans = _dummy_it_spans(text)
    for match in _EN_SINGULAR_PRONOUN_RE.finditer(text):
        if match.group(0).lower() == "it" and _in_spans(match.start(), match.end(), dummy_spans):
            continue
        return True
    return False


def _is_elliptical_condition_pivot(text: str, *, chinese: bool) -> bool:
    if _has_mechanism(text):
        return False
    if _CONCEPTUAL_GUARD_RE.search(text) is not None:
        return False
    if _OTHER_MATERIAL_GUARD_RE.search(text) is not None:
        return False
    if _DEFINITION_GUARD_RE.search(text) is not None:
        return False
    if chinese:
        return _CN_COND_PIVOT_RE.match(text) is not None
    return _EN_COND_PIVOT_RE.match(text) is not None


def _normalize_comparator_symbol(raw: str) -> str | None:
    key = " ".join(raw.lower().split())
    return _COMPARATOR_TO_SYMBOL.get(key)


def _infer_prior_comparator(turns: Sequence[ConversationTurn]) -> str | None:
    for turn in reversed(turns):
        match = _COMPARATOR_TOKEN_RE.search(turn.query)
        if match is not None:
            symbol = _normalize_comparator_symbol(match.group(0))
            if symbol is not None:
                return symbol
    return None


def _pick_property_for_constraint(
    constraint_text: str,
    anchor_props: Sequence[str],
    query_text: str = "",
) -> str | None:
    for pattern, candidates in _UNIT_PROPERTY_HINTS:
        if pattern.search(constraint_text):
            for prop in anchor_props:
                if prop in candidates:
                    return prop
            if "hdt" in candidates and (
                "温度" in query_text
                or re.search(r"\btemp(?:erature)?\b", query_text, re.IGNORECASE)
            ):
                return "hdt"
            # Do not fall back to an anchor property whose unit contradicts the constraint.
            return None
    return anchor_props[0] if anchor_props else None


def _substitute_pronouns(
    query: str,
    *,
    singular_anchor: str,
    plural_anchor: str,
    ordered_anchors: Sequence[str],
    chinese: bool,
) -> tuple[str, bool]:
    updated = query
    changed = False

    def _cn_former_latter(match: re.Match[str]) -> str:
        nonlocal changed
        token = match.group(0)
        is_poss = token.endswith("的")
        if token.startswith("前者"):
            if not ordered_anchors:
                return token
            changed = True
            target = ordered_anchors[0]
            return f"{target}的" if is_poss else target
        if len(ordered_anchors) < 2:
            return token
        changed = True
        target = ordered_anchors[1]
        return f"{target}的" if is_poss else target

    def _cn_plural(match: re.Match[str]) -> str:
        nonlocal changed
        changed = True
        token = match.group(0)
        return f"{plural_anchor}的" if token.endswith("的") else plural_anchor

    def _cn_singular(match: re.Match[str]) -> str:
        nonlocal changed
        changed = True
        token = match.group(0)
        return f"{singular_anchor}的" if token.endswith("的") else singular_anchor

    def _en_plural(match: re.Match[str]) -> str:
        nonlocal changed
        changed = True
        token = match.group(0).lower()
        if token == "their":
            return f"{plural_anchor}'s"
        return plural_anchor

    def _en_singular_replace(text: str) -> str:
        nonlocal changed
        dummy_spans = _dummy_it_spans(text)

        def _repl(match: re.Match[str]) -> str:
            nonlocal changed
            token = match.group(0).lower()
            if token == "it" and _in_spans(match.start(), match.end(), dummy_spans):
                return match.group(0)
            changed = True
            if token == "its":
                return f"{singular_anchor}'s"
            return singular_anchor

        return _EN_SINGULAR_PRONOUN_RE.sub(_repl, text)

    if chinese:
        updated = _CN_FORMER_LATTER_RE.sub(_cn_former_latter, updated)
        updated = _CN_PLURAL_PRONOUN_RE.sub(_cn_plural, updated)
        updated = _CN_SINGULAR_PRONOUN_RE.sub(_cn_singular, updated)
    # Run English rules as well in case of mixed-language queries.
    updated = _EN_PLURAL_PRONOUN_RE.sub(_en_plural, updated)
    updated = _en_singular_replace(updated)
    return " ".join(updated.split()), changed


def _extract_constraint_snippet(query: str) -> str | None:
    qty_match = _CONSTRAINT_QTY_RE.search(query)
    if qty_match is not None:
        snippet = qty_match.group(0).strip()
        # Normalize leading "放宽到" style phrases that aren't part of the comparator.
        return " ".join(snippet.split())
    enum_match = _UL94_ENUM_RE.search(query)
    if enum_match is not None:
        token = (enum_match.group(1) or enum_match.group(2)).upper()
        return f"UL94 {token}"
    return None


def resolve_followup_query(
    query: str,
    history: Sequence[ConversationTurn | Mapping[str, Any]],
) -> RewriteResult:
    """Resolve an elliptical/anaphoric follow-up query against prior turns.

    Guarantees zero pollution on empty history and on self-contained queries
    that already name a concrete grade or polymer family without pronouns.
    """

    original = query if isinstance(query, str) else str(query or "")
    stripped = original.strip()
    if not stripped or not history:
        return RewriteResult(
            original_query=original,
            resolved_query=original,
            rewritten=False,
        )

    turns = _normalize_history(history)
    if not turns:
        return RewriteResult(
            original_query=original,
            resolved_query=original,
            rewritten=False,
        )

    cur_grades = _extract_grades_from_text(stripped)
    cur_families = _extract_families_from_text(stripped)
    has_unsupported_family = _UNSUPPORTED_FAMILY_RE.search(_prepare(stripped)) is not None
    has_pronoun = _has_anaphoric_pronoun(stripped)

    # Strict non-pollution guard: self-contained queries are never rewritten.
    if (cur_grades or cur_families or has_unsupported_family) and not has_pronoun:
        return RewriteResult(
            original_query=original,
            resolved_query=original,
            rewritten=False,
        )

    anchor_grades, anchor_families, anchor_props, _anchor_cond = _find_anchors(turns)
    if not anchor_grades and not anchor_families:
        return RewriteResult(
            original_query=original,
            resolved_query=original,
            rewritten=False,
        )

    chinese = _has_cjk(stripped)
    singular_anchor = anchor_grades[0] if anchor_grades else anchor_families[0]
    if len(anchor_grades) >= 2:
        joiner = " 和 " if chinese else " and "
        plural_anchor = joiner.join(anchor_grades[:2])
        ordered_anchors: tuple[str, ...] = anchor_grades[:2]
        inherited_entities: tuple[str, ...] = anchor_grades[:2]
    elif anchor_grades:
        plural_anchor = anchor_grades[0]
        ordered_anchors = (anchor_grades[0],)
        inherited_entities = (anchor_grades[0],)
    elif len(anchor_families) >= 2:
        joiner = " 和 " if chinese else " and "
        plural_anchor = joiner.join(anchor_families[:2])
        ordered_anchors = anchor_families[:2]
        inherited_entities = anchor_families[:2]
    else:
        plural_anchor = anchor_families[0]
        ordered_anchors = (anchor_families[0],)
        inherited_entities = (anchor_families[0],)

    cur_props = _extract_properties_from_text(stripped)
    cur_cond = _extract_condition_state(stripped)
    constraint_snippet = _extract_constraint_snippet(stripped)
    has_constraint_trigger = _CONSTRAINT_TRIGGER_RE.search(stripped) is not None

    # Pattern 2: Elliptical condition pivot (prior grade+prop, follow-up changes dry/conditioned).
    if (
        cur_cond is not None
        and not cur_props
        and constraint_snippet is None
        and _is_elliptical_condition_pivot(stripped, chinese=chinese)
    ):
        cond_zh = "湿态" if cur_cond == "conditioned" else "干态"
        cond_en = "conditioned" if cur_cond == "conditioned" else "dry"
        prop_name = anchor_props[0] if anchor_props else None
        if chinese:
            prop_zh = _property_label(prop_name, chinese=True) if prop_name else "物性"
            resolved = f"{singular_anchor} 的{cond_zh}{prop_zh}是多少？"
        else:
            prop_en = _property_label(prop_name, chinese=False) if prop_name else "properties"
            resolved = f"What is {singular_anchor} {prop_en} {cond_en}?"
        return RewriteResult(
            original_query=original,
            resolved_query=resolved,
            rewritten=True,
            inherited_entities=inherited_entities,
            inherited_condition=cur_cond,
            reason="condition_pivot",
        )

    # Pattern 5: Threshold / constraint relaxation follow-up.
    if (
        constraint_snippet is not None
        and (has_constraint_trigger or _RELAX_VERB_RE.search(stripped) is not None)
        and not cur_grades
        and not cur_families
    ):
        target = anchor_families[0] if anchor_families else anchor_grades[0]
        target_entities = (target,)
        is_ul94 = constraint_snippet.upper().startswith("UL94 ")
        if is_ul94:
            # Emit only "UL94 <rating>" so parse_structured_query gets one predicate.
            chosen_prop: str | None = None
        else:
            chosen_prop = (
                cur_props[0]
                if cur_props
                else _pick_property_for_constraint(constraint_snippet, anchor_props, stripped)
            )
            if chosen_prop is None and any(pat.search(constraint_snippet) for pat, _ in _UNIT_PROPERTY_HINTS):
                return RewriteResult(
                    original_query=original,
                    resolved_query=original,
                    rewritten=False,
                )
            if _COMPARATOR_TOKEN_RE.match(constraint_snippet) is None:
                prior_comp = _infer_prior_comparator(turns)
                if prior_comp is not None:
                    constraint_snippet = f"{prior_comp} {constraint_snippet}"
        if chinese:
            cond_part = ("湿态" if cur_cond == "conditioned" else "干态") if cur_cond else ""
            prop_zh = _property_label(chosen_prop, chinese=True) if chosen_prop else ""
            middle = f"{cond_part}{prop_zh}".strip()
            if middle:
                resolved = f"筛选 {target} {middle} {constraint_snippet}"
            elif is_ul94:
                resolved = f"筛选 {target} 的 {constraint_snippet}"
            else:
                resolved = f"筛选 {target} {constraint_snippet}"
        else:
            cond_part = f"{'conditioned' if cur_cond == 'conditioned' else 'dry'} " if cur_cond else ""
            prop_en = _property_label(chosen_prop, chinese=False) if chosen_prop else ""
            middle = f"{cond_part}{prop_en}".strip()
            resolved = f"Filter {target} {middle} {constraint_snippet}" if middle else f"Filter {target} {constraint_snippet}"
        return RewriteResult(
            original_query=original,
            resolved_query=" ".join(resolved.split()),
            rewritten=True,
            inherited_entities=target_entities,
            inherited_condition=cur_cond,
            reason="constraint_relaxation",
        )

    # Pattern 1: Explicit pronoun substitution.
    if has_pronoun:
        substituted, changed = _substitute_pronouns(
            stripped,
            singular_anchor=singular_anchor,
            plural_anchor=plural_anchor,
            ordered_anchors=ordered_anchors,
            chinese=chinese,
        )
        if changed:
            return RewriteResult(
                original_query=original,
                resolved_query=substituted,
                rewritten=True,
                inherited_entities=inherited_entities,
                inherited_condition=cur_cond,
                reason="pronoun_substitution",
            )

    # Pattern 4: Short mechanism / why follow-up.
    is_short_mech = (
        _SHORT_MECHANISM_CN_RE.match(stripped) is not None
        or _SHORT_MECHANISM_EN_RE.match(stripped) is not None
    )
    if is_short_mech and _has_mechanism(stripped):
        topic = anchor_props[0] if anchor_props else None
        if chinese:
            if topic:
                resolved = f"关于 {singular_anchor}（{_property_label(topic, chinese=True)}），{stripped}"
            else:
                resolved = f"关于 {singular_anchor}，{stripped}"
        else:
            if topic:
                resolved = f"Regarding {singular_anchor} ({_property_label(topic, chinese=False)}), {stripped}"
            else:
                resolved = f"Regarding {singular_anchor}, {stripped}"
        return RewriteResult(
            original_query=original,
            resolved_query=resolved,
            rewritten=True,
            inherited_entities=inherited_entities,
            inherited_condition=None,
            reason="mechanism_followup",
        )

    # Pattern 3: Elliptical property pivot (no grade/family, asks a property).
    if (
        cur_props
        and not cur_grades
        and not cur_families
        and not has_pronoun
        and constraint_snippet is None
        and not _has_mechanism(stripped)
        and _DEFINITION_GUARD_RE.search(stripped) is None
        and _CONCEPTUAL_GUARD_RE.search(stripped) is None
        and _OTHER_MATERIAL_GUARD_RE.search(stripped) is None
        and _DUMMY_IT_RE.search(stripped) is None
    ):
        multi_prop_ok = len(cur_props) < 2 or (
            _SHORT_ELLIPTICAL_CN_MARKER_RE.search(stripped) is not None
            or _LEADING_CONNECTOR_CN_RE.search(stripped) is not None
            or _SHORT_ELLIPTICAL_EN_MARKER_RE.search(stripped) is not None
        )
        is_elliptical_cn = chinese and multi_prop_ok and (
            _ELLIPTICAL_CN_SUFFIX_RE.search(stripped) is not None
            or _LEADING_CONNECTOR_CN_RE.search(stripped) is not None
            or len(stripped) <= 16
        )
        is_elliptical_en = (not chinese) and multi_prop_ok and (
            _ELLIPTICAL_EN_PREFIX_RE.search(stripped) is not None
            or len(stripped.split()) <= 6
        )
        if is_elliptical_cn:
            body = _LEADING_CONNECTOR_CN_RE.sub("", stripped).strip()
            cond_part = ("湿态" if cur_cond == "conditioned" else "干态") if cur_cond else ""
            if cond_part and (
                cond_part in body
                or (cur_cond == "conditioned" and _WET_COND_RE.search(body) is not None)
                or (cur_cond == "dry" and _DRY_COND_RE.search(body) is not None)
            ):
                cond_part = ""
            resolved = f"{singular_anchor} 的{cond_part}{body}"
            return RewriteResult(
                original_query=original,
                resolved_query=resolved,
                rewritten=True,
                inherited_entities=inherited_entities,
                inherited_condition=cur_cond,
                reason="property_pivot",
            )
        if is_elliptical_en:
            body = _LEADING_CONNECTOR_EN_RE.sub("", stripped).strip().rstrip("?.!")
            prop_en = _property_label(cur_props[0], chinese=False)
            subject = body if body else prop_en
            cond_suffix = f" {'conditioned' if cur_cond == 'conditioned' else 'dry'}" if cur_cond else ""
            resolved = f"What about {singular_anchor}'s {subject}{cond_suffix}?"
            return RewriteResult(
                original_query=original,
                resolved_query=resolved,
                rewritten=True,
                inherited_entities=inherited_entities,
                inherited_condition=cur_cond,
                reason="property_pivot",
            )

    return RewriteResult(
        original_query=original,
        resolved_query=original,
        rewritten=False,
    )


__all__ = [
    "ConversationTurn",
    "RewriteResult",
    "extract_turn_context",
    "resolve_followup_query",
]
