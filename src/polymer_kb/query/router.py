"""Precise 3-mode query router and deterministic structured parser (PRD §4.4).

Mode A fires only for a comparator/range, a number with a unit or a UL94
rating, or an explicit grade screen / concrete grade lookup. A property name
by itself stays on Mode B. ``E0``–``E4a`` pass ``enable_mode_a_routing=False``
and return Mode B before any trigger is recorded, so an unparseable numeric
question is not refused as ``structured_parse_failed``.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import math
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import ValidationError

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.domain.identity import extract_exact_tokens
from polymer_kb.domain.intervals import InvalidIntervalError, parse_value_expression
from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    UnsupportedUnitError,
    canonicalize_ul94_rating,
    normalize_property_value,
    ul94_min_rating_set,
)
from polymer_kb.domain.standards import normalize_test_standard
from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate

RouteMode = Literal["A", "B", "C"]
TrustLevel = Literal["model_extracted", "expert_verified"]
QueryIntent = Literal["mechanism", "comparison", "screening", "hybrid", "lookup"]
LLMParser = Callable[[str], MultiPropertyFilterQuery | None]

_PARSE_FAILED = "structured_parse_failed"

_TRIGGER_COMPARATOR = re.compile(
    r">=|<=|≥|≤|>|<|"
    r"不低于|不少于|不超过|高于|大于|低于|小于|至少|至多|范围|区间|"
    r"\bbetween\b|\bat\s+least\b|\bat\s+most\b|\bgreater\s+than\b|\bless\s+than\b|"
    r"\babove\b|\bbelow\b|\bexceed\w*\b|\bwithin\b",
    re.IGNORECASE,
)
_SCI_EXP_SUP_SRC = r"[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+"
_POW10_SRC = rf"10(?:\^(?:\{{[+\-−]?\d+\}}|[+\-−]?\d+)|{_SCI_EXP_SUP_SRC})"
_NUM_SRC = (
    rf"(?:(?:\d+(?:\.\d+)?\s*[×xX*·⋅]\s*)?{_POW10_SRC}"
    rf"|\d+(?:\.\d+)?[eE][+\-−]?\d+"
    rf"|\d+(?:\.\d+)?)"
)
_UNIT_SRC = (
    r"GPa|MPa|psi|kJ/m²|kJ/m2|kJ/m\^2|kJ\s+m-2|mJ/mm²|mJ/mm2|J/m²|J/m2|J/cm|ft[·⋅*\-]?lbf?/in|kgf[·⋅*\-]?cm/cm|J/m|ppm/K|"
    r"kg/m³|kg/m3|g/cm³|g/cm3|g/cc|g/10\s*min|dg/min|vol%|volts?|"
    r"[TGMkm](?:Ω|Ω|ω|Ohm)[·⋅*\-]?cm|[TGMkm](?:Ω|Ω|ω|Ohm)[·⋅*\-]?m|"
    r"(?:Ω|Ω|ω|Ohm)[·⋅*\-]?cm|(?:Ω|Ω|ω|Ohm)[·⋅*\-]?m|"
    r"[TGMkm](?:Ω|Ω|ω|Ohm)/(?:sq|□)|(?:Ω|Ω|ω|Ohm)/(?:sq|□)|"
    r"kV/mm|kV\s*mm-1|MV/m|V/mil|kV/cm|V/mm|"
    r"W/\(m[·⋅*\s]*(?:K|°C)\)|W/m[·⋅*]?(?:K|°C)|W\s*m-1\s*K-1|BTU[·⋅*]?in/\(h[·⋅*]?ft[2²][·⋅*]?°?F\)|"
    r"Shore\s*[DA]|Scale\s*[DA]|(?-i:H[DA])|"
    r"°C|℃|°F|℉|GHz|MHz|kHz|Hz|mm|%"
)
_QTY_RE = re.compile(
    rf"(?<![A-Za-z0-9.])({_NUM_SRC})\s*({_UNIT_SRC})(?![A-Za-z0-9%²³^])",
    re.IGNORECASE,
)
# Case-sensitive bare 'V' prevents colliding with lowercase prose or UL94 'V-0' / '5VA'.
_VOLT_RE = re.compile(
    rf"(?<![A-Za-z0-9.])({_NUM_SRC})\s*(V)(?![A-Za-z0-9%²³^]|-[012])"
)
_KELVIN_RE = re.compile(
    rf"(?<![A-Za-z0-9.])({_NUM_SRC})\s*K"
    r"(?![A-Za-z]|\s*/\s*(?:min|s|sec|h|hr)\b|\s*[·⋅*]?\s*(?:min|s|sec|h|hr)\s*(?:⁻[¹1]|\^-1|-1))"
)
_VOLT_UNIT_SRC = r"(?-i:V)(?![A-Za-z0-9%²³^]|-[012])"
_QTY_UNIT_WITH_VOLT_SRC = rf"(?:{_UNIT_SRC}|{_VOLT_UNIT_SRC})"
_BETWEEN_RE = re.compile(
    rf"\bbetween\s+({_NUM_SRC})\s+and\s+({_NUM_SRC})\s*({_QTY_UNIT_WITH_VOLT_SRC})",
    re.IGNORECASE,
)
_RANGE_RE = re.compile(
    rf"(?<![A-Za-z0-9.])({_NUM_SRC})\s*(?:({_QTY_UNIT_WITH_VOLT_SRC})\s*)?(?:~|～|至|到)\s*({_NUM_SRC})\s*({_QTY_UNIT_WITH_VOLT_SRC})",
    re.IGNORECASE,
)
_COMPOUND_UNIT_OR_SCI_RE = re.compile(
    rf"^(?:{_UNIT_SRC}|"
    r"(?:k|m|u)?g/(?:cm[23]?|m[23]?|l|ml|cc|10\s*min|10|24h)|"
    r"cm[23]/(?:10\s*min|10|s)|m[23]/(?:10\s*min|10|h|hr|s|min)|ml/(?:10\s*min|10|min|h|hr)|"
    r"mj/mm2|j/cm|kgf[·*\-]?cm/cm|kgf/cm2|lb/ft3|"
    r"k?v/(?:mm|cm|m|mil)|kv\s*mm-1|mv/m|mm/(?:min|s|mm)|cm/(?:min|s)|m/(?:min|s)|"
    r"w/(?:m-?k|m-?c|m2-?k)|w/\(m[·*]?k\)|k?n/(?:mm2?|cm|m)|"
    r"shore\s*[da]|scale\s*[da]|"
    r"ppm/(?:k|c|degc)|(?:10-\d+|1?e[+\-−]?\d+)/(?:k|c|degc|s|min|h|hr)|"
    r"(?:[tgmk]?ohm|pa|mpa|kpa)-?(?:cm|m|s)|(?:[tgmk]?ohm)/(?:sq|□|cm|m)|"
    r"\d+(?:\.\d+)?e[+\-−]?\d+)$",
    re.IGNORECASE,
)
_UL_RE = re.compile(r"(?<![A-Za-z0-9])UL\s*-?\s*94(?![A-Za-z0-9])", re.IGNORECASE)
# V-0 / 5VA stay case-insensitive. HB is strictly uppercase and must not sit
# next to "-", "@", "/", or an alphanumeric, so "Hb-Si@MAH" is not UL94 HB.
_FLAME_RE = re.compile(
    r"(?<![A-Za-z0-9])((?i:V-[012]|5V[AB]))(?![A-Za-z0-9])"
    r"|"
    r"(?<![A-Za-z0-9\-@/])(HB)(?![A-Za-z0-9\-@/])"
)
_MECH_CN = (
    "为什么",
    "为何",
    "如何影响",
    "如何改善",
    "如何提高",
    "如何降低",
    "如何调控",
    "如何形成",
    "如何进行",
    "如何改变",
    "如何实现",
    "如何决定",
    "如何提升",
    "如何增强",
    "怎样影响",
    "如何作用",
    "影响规律",
    "作用机理",
    "增韧机理",
    "阻燃机理",
    "变化规律",
    "机理",
    "机制",
    "原因",
    "原理",
    "趋势",
    "解释",
    "阐明",
    "如何区分",
    "单位是什么",
    "以什么单位表征",
    "有何影响",
)
_MECH_CN_RE = re.compile(r"如何随.{0,32}变化")
_TRADEOFF_EN_RE = re.compile(r"\btrade[\s-]?off\b", re.IGNORECASE)
_MECH_BETWEEN_RE = re.compile(
    r"\b(?:trade[\s-]?off|relationship|difference|differences|balance|correlation|interaction|synergy)\s+between\b",
    re.IGNORECASE,
)
_MECH_EN = re.compile(
    r"\bwhy\b|\bmechanism\b|\bexplain\w*\b|"
    r"\bhow\s+(?:do|does|can|did|is|are)\b|"
    r"\breason\b|\bcauses?\b|\beffect\s+of\b|\brole\s+of\b",
    re.IGNORECASE,
)
_DISJUNCTION_COMPARATOR_RE = re.compile(
    r">=|<=|≥|≤|>|<|=|＝|≠|"
    r"不低于|不少于|不超过|高于|大于|低于|小于|至少|至多|以上|以下|等于|范围|区间|"
    r"\bbetween\b|\bat\s+least\b|\bat\s+most\b|\bgreater\s+than\b|\bless\s+than\b|"
    r"\babove\b|\bbelow\b|\bover\b|\bunder\b|\bequals?\b|\bno\s+less\b|\bno\s+more\b|"
    r"\bexceed\w*\b|\bwithin\b",
    re.IGNORECASE,
)
_DISJUNCTION_SCREEN_RE = re.compile(
    r"筛选|寻找|找出|推荐|列出|排行|排名|最高|最低|"
    r"\b(?:filter|find|recommend|screen|list|rank|show|top\s*\d+|highest|lowest|best)\b",
    re.IGNORECASE,
)
_DISJUNCTION_AND_RE = re.compile(r"并且|以及|且|和|\band\b", re.IGNORECASE)
_DISJUNCTION_OR_RE = re.compile(r"或者|或|\bor\b", re.IGNORECASE)
_SCREEN_CN = re.compile(r"(?:筛选|推荐|找出|列出)[\s\S]{0,80}?(?:牌号|材料)")
_SCREEN_EN = re.compile(
    r"\b(?:filter|recommend|find|screen|list|show|rank)\b[\s\S]{0,80}?\bgrades?\b",
    re.IGNORECASE,
)
_GRADE_SELECTION_NOUN_RE = re.compile(r"牌号|\bgrades?\b", re.IGNORECASE)
_TOP_N_RE = re.compile(
    r"前\s*(\d{1,3}|[一二两三四五六七八九十]{1,3})\s*(?:个|款|种|名)|"
    r"\b(?:top|bottom)\s*(\d{1,3})\b",
    re.IGNORECASE,
)
_CN_INT_MAP: dict[str, int] = {
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
    "十": 10,
}
_SUPERLATIVE_DESC_RE = re.compile(
    r"最高|最大|最强|\bhighest\b|\bmax(?:imum)?\b|\bdescending\b|\bdesc\b|\btop\s*\d+\b",
    re.IGNORECASE,
)
_SUPERLATIVE_ASC_RE = re.compile(
    r"最低|最小|最轻|最弱|\blowest\b|\bmin(?:imum)?\b|\bascending\b|\basc\b|\bbottom\s*\d+\b",
    re.IGNORECASE,
)
_PARETO_CUE_RE = re.compile(
    r"帕累托|pareto|兼顾|综合最优|权衡|trade[-\s]?off",
    re.IGNORECASE,
)
_SORT_BY_EN_RE = re.compile(r"\b(?:sorted\s+by|ordered\s+by|order\s+by|by)\b", re.IGNORECASE)
_SCREEN_VERB_RE = re.compile(
    r"筛选|推荐|列出|\b(?:filter|recommend|screen)\b",
    re.IGNORECASE,
)
_EXP_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9])EXP:[A-Za-z0-9_-]+:[A-Za-z0-9_-]+",
    re.IGNORECASE,
)
_PROJECT_CONTEXT_PREFIX_RE = re.compile(r"(?i)(?:项目|project)\s+$")


def _project_scope_code(caller_scope_filter: str | None) -> str | None:
    if not caller_scope_filter:
        return None
    text = str(caller_scope_filter).strip()
    if text.casefold().startswith("project:"):
        code = text.split(":", 1)[1].strip()
        return code or None
    return None
_UNIT_INQUIRY_RE = re.compile(
    r"单位是什么|什么单位|以什么单位(?:表征|报告|表示|计量)?|计量单位|"
    r"单位(?:为|是)(?:什么|哪个|哪些)|"
    r"\bwhat\s+units?\b|\bwhich\s+units?\b|\bin\s+what\s+units?\b|"
    r"\breport\s+(?:the\s+)?(?:[A-Za-z0-9\-]+\s+){0,6}units?\s+(?:for|of)\b|"
    r"\bunits?\s+(?:for|of|used\s+for|reported\s+for)\b",
    re.IGNORECASE,
)
_STANDARD_ALLOY_OR_GF_PART_RE = re.compile(
    r"^(?:PA66|PA6|PA46|PA12|PA11|PA612|PA610|PA9T|PA10T|PBT|PET|PC|ABS|POM|PP|PE|"
    r"HDPE|LDPE|PPO|PPE|PPA|PPS|LCP|PEI|PES|PSU|PPSU|PEEK|PTFE|PVDF|TPU|PMMA|PLA|"
    r"PBAT|ASA|SAN|GF\d{1,2}|CF\d{1,2}|MD\d{1,2}|GB\d{1,2}|MF\d{1,2}|TD\d{1,2})$",
    re.IGNORECASE,
)
_LAB_SAMPLE_CONTEXT_RE = re.compile(
    r"样品|试样|改性的|改性后|自制|制备|\bcomposites?\b|\bsamples?\b|\bspecimens?\b",
    re.IGNORECASE,
)
_LOOKUP_RE = re.compile(r"是多少|多少|数值|物性|参数|\bwhat\s+is\b|\bvalue\s+of\b", re.IGNORECASE)
_CLAUSE_SPLIT = re.compile(
    r"，并解释|,并解释|并解释|"
    r"，(?:并|解释|阐明|为什么|为何)|,(?:并|解释|阐明|为什么|为何)|"
    r"\s*,\s*(?=(?:explain|why|how)\b)|"
    r"并且|且|；|;|？|\?|\band\b",
    re.IGNORECASE,
)
_MODE_C_FILTER_FIRST_SPLIT = re.compile(
    r"[，,；;]\s*(?:(?:并|且|同时)\s*)?(?:请\s*)?(?:解释|阐明|为什么|为何|如何)|"
    r"[，,；;]\s*(?:(?:并|且|同时)\s*(?:请\s*)?|请\s*)说明|"
    r"(?:(?:并|且|同时)\s*(?:请\s*)?|请\s*)(?:解释|说明|阐明)|"
    r"[。？?]\s*(?:(?:并|且|同时)\s*)?(?:请\s*)?(?:解释|说明|阐明|为什么|为何|如何)|"
    r"[,;]\s*and\s+(?:please\s+)?(?:explain|describe|clarify|discuss|why|how)\b|"
    r"\s+and\s+(?:please\s+)?(?:explain|describe|clarify|discuss|why|how)\b|"
    r"[,;]\s*(?:please\s+)?(?:explain|describe|clarify|discuss|why|how|what\s+causes)\b|"
    r"\s+please\s+(?:explain|describe|clarify|discuss)\b|"
    r"[.?]\s+(?:please\s+)?(?:explain|describe|clarify|discuss|why|how|what\s+causes)\b",
    re.IGNORECASE,
)
_MODE_C_PURE_MECH_START = re.compile(
    r"^\s*(?:请问\s*|请\s*)?"
    r"(?:为什么|为何|解释|阐明|说明|如何|why\b|how\b|explain\b|describe\b|clarify\b|discuss\b)",
    re.IGNORECASE,
)
_MODE_C_MECH_FIRST_ZH = re.compile(
    r"(?:[，,；;。？?]\s*(?:(?:并且?|同时|再|然后)\s*)?|(?:并|同时))"
    r"(?=(?:请\s*)?(?:筛选|推荐|找出|列出))"
)
_MODE_C_MECH_FIRST_EN = re.compile(
    r"(?:[,;.?]\s+(?:and\s+(?:also\s+)?)?)"
    r"(?=(?:please\s+)?(?:filter|recommend|find|screen)\b)",
    re.IGNORECASE,
)
_TEMP_COND_CUE_RE = re.compile(
    r"温度|测试温度|在|于|条件下|\bat\b|@",
    re.IGNORECASE,
)
_LOAD_COND_CUE_RE = re.compile(
    r"载荷|负荷|负载|弯曲载荷|\bload\b",
    re.IGNORECASE,
)
_ORPHAN_COND_NEG_PREFIX_RE = re.compile(
    r"!=|≠|不等于|非|不为|不是|除了|高于|低于|大于|小于|超过|不低于|不超过|至少|至多|"
    r"\b(?:above|below|over|under|not\s+equal|except)\b",
    re.IGNORECASE,
)
_ORPHAN_COND_BAD_SUFFIX_RE = re.compile(
    r"^\s*(?:以上|以下|及以上|及以下|以内|以外|左右|上下|起|"
    r"(?:or\s+more|or\s+less|and\s+above|and\s+below)\b)",
    re.IGNORECASE,
)
_THICKNESS_COND_CUE_RE = re.compile(
    r"厚度|试样厚度|壁厚|薄壁|\bthickness\b|\bwall\b",
    re.IGNORECASE,
)
_LENGTH_CONFLICT_CUE_RE = re.compile(
    r"长度|纤维长度|直径|粒径|宽度|高度|间距|长径比|"
    r"\b(?:length|diameter|width|height|size|radius)\b",
    re.IGNORECASE,
)
_FREQ_COND_CUE_RE = re.compile(
    r"频率|测试频率|\bfrequency\b|\bfreq\b",
    re.IGNORECASE,
)
_FREQ_COND_PREFIX_CUE_RE = re.compile(
    r"在|于|\bat\b|@",
    re.IGNORECASE,
)
_FREQ_CONFLICT_CUE_RE = re.compile(
    r"转速|搅拌|超声|振动|旋转|\b(?:rpm|stir\w*|ultrason\w*|oscillat\w*|rotat\w*|spin\w*)\b",
    re.IGNORECASE,
)
_TEMP_PROCESS_VERB_RE = re.compile(
    r"干燥|烘干|烘烤|退火|固化|烧结|挤出|注塑|模压|加工|预处理|热处理|熔融|"
    r"\b(?:dry|drying|dried|anneal\w*|cur(?:e|ing|ed)|sinter\w*|extrud\w*|"
    r"inject\w*|mold\w*|process\w*|bake|baking)\b",
    re.IGNORECASE,
)
_ORPHAN_PREFERRED_PROPS: dict[str, frozenset[str]] = {
    "stress": frozenset({"hdt"}),
    "length": frozenset(
        {
            "ul94_rating",
            "dielectric_strength",
            "notched_impact_kj_m2",
            "notched_impact_j_m",
            "impact",
        }
    ),
    "freq": frozenset({"dielectric_constant", "dissipation_factor", "dielectric_strength"}),
}
# Optional hyphenated prefixes stay inside the brand, so ``e2e-Zytel 70G33L``
# is one grade. A bare ``Zytel 70G33L`` still matches with zero prefixes.
_BRAND_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"((?:[A-Za-z][A-Za-z0-9]{0,30}-){0,3}[A-Za-z][A-Za-z0-9]{1,30})[ \t]+"
    r"((?=[A-Za-z0-9./+\-]{4,})[A-Za-z0-9./+\-]*\d[A-Za-z0-9./+\-]*)(?![A-Za-z0-9])"
)
# ``Araldite LY 556`` and ``VICTREX PEEK 450G`` keep an uppercase middle token.
# The 4-character code rule above stays in place so ``HDT 220`` is still not a grade.
_BRAND_MIDDLE_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"([A-Za-z][A-Za-z0-9]{2,30})[ \t]+"
    r"([A-Z]{2,5})[ \t]+"
    r"(\d{3,5}|\d{2,5}[A-Z][A-Z0-9]{0,6})(?![A-Za-z0-9])"
)
# Common 3rd-segment commercial color/lot suffix (e.g. ``Delrin 500P NC010``,
# ``Zytel FR50 NC010``, ``Crastin S600F20 NC010``, ``Ultradur B4300G6 Q151``).
# Strictly uppercase so prose words are never swallowed into the grade name.
_GRADE_COLOR_SUFFIX_TAIL_RE = re.compile(
    r"[ \t]+((?:NC|BK|BL|WH|RD|GY|GN|YL|OR|BR|NT|WT|CL)\d{2,6}|Q\d{2,4})(?![A-Za-z0-9])"
)
_GRADE_SUFFIX_TOKEN_RE = re.compile(
    r"^(?:(?:NC|BK|BL|WH|RD|GY|GN|YL|OR|BR|NT|WT|CL)\d{2,6}|Q\d{2,4})$"
)
# ``Epon 828`` is a brand plus a 3-digit code. Longer codes stay on ``_BRAND_RE``.
_BRAND_NUM3_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"([A-Za-z][A-Za-z0-9]{2,30})[ \t]+"
    r"(\d{3})(?![A-Za-z0-9])"
)
_MIDDLE_DENY = frozenset({"iso", "astm", "iec", "din", "jis", "ul", "gb", "en"})
_BRAND_DENY = frozenset(
    {
        "iso",
        "astm",
        "iec",
        "ul",
        "din",
        "en",
        "jis",
        "gb",
        "type",
        "the",
        "of",
        "and",
        "tensile",
        "strength",
        "modulus",
        "hdt",
        "between",
        "flexural",
        "bending",
        "notched",
        "impact",
        "heat",
        "glass",
        "melting",
        "density",
        "water",
        "volume",
        "surface",
        "resistivity",
        "dielectric",
        "dissipation",
        "breakdown",
        "electric",
        "thermal",
        "conductivity",
        "shore",
        "scale",
        "hardness",
        "durometer",
        "unnotched",
        "mfr",
        "mfi",
        "loi",
        "cti",
        "gwit",
        "gwfi",
        "vicat",
        "compressive",
        "flame",
        "what",
        "value",
        "with",
        "from",
        "for",
        "than",
        "less",
        "greater",
        "above",
        "below",
        "least",
        "most",
        "under",
        "over",
        "does",
        "do",
        "did",
        "have",
        "has",
        "why",
        "how",
        "which",
        "list",
        "show",
        "rank",
        "exceeds",
        "per",
        "via",
        "using",
        "after",
        "before",
        "into",
        "within",
        "about",
        "grade",
        "grades",
        "project",
        "material",
        "materials",
        "filter",
        "recommend",
        "find",
        "screen",
        "dry",
        "dam",
        "cond",
        "conditioned",
        "iso527",
    }
)
_NOT_GRADE_TOKENS = frozenset(
    {
        "PA66",
        "PA6",
        "PA46",
        "PA12",
        "PA11",
        "PA612",
        "PA610",
        "PA9T",
        "PA10T",
        "PBT",
        "PET",
        "PC",
        "ABS",
        "POM",
        "PP",
        "PE",
        "HDPE",
        "LDPE",
        "PPO",
        "PPA",
        "PPS",
        "LCP",
        "PEI",
        "PES",
        "PPSU",
        "PTFE",
        "TPU",
        "PVC",
        "PMMA",
        "EPOXY",
        "GF15",
        "GF25",
        "GF30",
        "GF33",
        "GF35",
        "GF50",
        "V-0",
        "V-1",
        "V-2",
        "V0",
        "V1",
        "V2",
        "HB",
        "5VA",
        "5VB",
        "ISO",
        "ASTM",
        "IEC",
        "UL",
        "DIN",
        "JIS",
        "GB",
        "UL94",
    }
)
_DRY_RE = re.compile(
    r"干态|干性|dry\s+as\s+molded|(?<![A-Za-z0-9])DAM(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])dry(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_WET_RE = re.compile(
    r"湿态|(?<![A-Za-z0-9])conditioned(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])cond\.?(?![A-Za-z0-9])",
    re.IGNORECASE,
)


def _family_re(inner: str) -> re.Pattern[str]:
    return re.compile(inner, re.IGNORECASE)


def _bounded_family(inner: str) -> str:
    return rf"(?<![A-Za-z0-9])(?:{inner})(?![A-Za-z0-9])"


_FAMILY_SPECS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        _family_re(
            rf"尼龙\s*6[.,]?12|聚酰胺\s*6[.,]?12|nylon\s*6[.,]?12|polyamide\s*6[.,]?12|{_bounded_family(r'(?-i:PA)\s*6[.,]?12')}"
        ),
        "PA612",
    ),
    (
        _family_re(
            rf"尼龙\s*10T|聚酰胺\s*10T|nylon\s*10T|polyamide\s*10T|{_bounded_family(r'(?-i:PA)\s*10(?-i:T)')}"
        ),
        "PA10T",
    ),
    (
        _family_re(
            rf"尼龙\s*9T|聚酰胺\s*9T|nylon\s*9T|polyamide\s*9T|{_bounded_family(r'(?-i:PA)\s*9(?-i:T)')}"
        ),
        "PA9T",
    ),
    (
        _family_re(
            rf"尼龙\s*6[.,]?6|聚酰胺\s*6[.,]?6|nylon\s*6[.,]?6|polyamide\s*6[.,]?6|{_bounded_family(r'(?-i:PA)\s*6[.,]?6')}"
        ),
        "PA66",
    ),
    (
        _family_re(
            rf"尼龙\s*4[.,]?6|聚酰胺\s*4[.,]?6|nylon\s*4[.,]?6|polyamide\s*4[.,]?6|{_bounded_family(r'(?-i:PA)\s*4[.,]?6')}"
        ),
        "PA46",
    ),
    (
        _family_re(
            rf"尼龙\s*12|聚酰胺\s*12|nylon\s*12|polyamide\s*12|{_bounded_family(r'(?-i:PA)\s*12')}"
        ),
        "PA12",
    ),
    (
        _family_re(
            rf"尼龙\s*11|聚酰胺\s*11|nylon\s*11|polyamide\s*11|{_bounded_family(r'(?-i:PA)\s*11')}"
        ),
        "PA11",
    ),
    (
        _family_re(rf"聚邻苯二甲酰胺|polyphthalamide|{_bounded_family(r'(?-i:PPA)')}"),
        "PPA",
    ),
    (
        _family_re(rf"聚苯砜|polyphenylsulfone|{_bounded_family(r'(?-i:PPSU)')}"),
        "PPSU",
    ),
    (
        _family_re(rf"聚醚砜|polyethersulfone|{_bounded_family(r'(?-i:PES)')}"),
        "PES",
    ),
    (
        _family_re(rf"聚砜|polysulfone|{_bounded_family(r'(?-i:PSU)')}"),
        "PSU",
    ),
    (
        _family_re(
            rf"聚苯硫醚|polyphenylene\s+sulf(?:ide|id)|{_bounded_family(r'(?-i:PPS)')}"
        ),
        "PPS",
    ),
    (
        _family_re(rf"热塑性聚氨酯|thermoplastic\s+polyurethane|{_bounded_family(r'(?-i:TPU)')}"),
        "TPU",
    ),
    (_family_re(rf"聚氨酯|polyurethane|{_bounded_family(r'(?-i:PU)')}"), "PU"),
    (
        _family_re(
            rf"聚对苯二甲酸[-‐‑\s]?己二酸丁二醇酯|polybutylene\s+adipate\s+terephthalate|{_bounded_family(r'(?-i:PBAT)')}"
        ),
        "PBAT",
    ),
    (
        _family_re(
            rf"聚对苯二甲酸丁二醇酯|polybutylene\s+terephthalate|{_bounded_family(r'(?-i:PBT)')}"
        ),
        "PBT",
    ),
    (_family_re(rf"聚乳酸|polylactic\s+acid|{_bounded_family(r'(?-i:PLLA|PDLA|PLA)')}"), "PLA"),
    (_family_re(rf"聚醚醚酮|polyetheretherketone|{_bounded_family(r'(?-i:PEEK)')}"), "PEEK"),
    (_family_re(rf"聚醚酰亚胺|polyetherimide|{_bounded_family(r'(?-i:PEI)')}"), "PEI"),
    (
        _family_re(
            rf"液晶聚合物|液晶高分子|liquid\s+crystal(?:line)?\s+polymer|{_bounded_family(r'(?-i:LCP)')}"
        ),
        "LCP",
    ),
    (
        _family_re(
            rf"丙烯腈[-‐‑\s]?丁二烯[-‐‑\s]?苯乙烯(?:共聚物)?|acrylonitrile[-‐‑\s]+butadiene[-‐‑\s]+styrene|{_bounded_family(r'(?-i:ABS)')}"
        ),
        "ABS",
    ),
    (
        _family_re(rf"聚甲醛|polyoxymethylene|polyacetal|{_bounded_family(r'(?-i:POM)')}"),
        "POM",
    ),
    (
        _family_re(
            rf"聚甲基丙烯酸甲酯|有机玻璃|polymethyl\s+methacrylate|poly\(methyl\s+methacrylate\)|{_bounded_family(r'(?-i:PMMA)')}"
        ),
        "PMMA",
    ),
    (
        _family_re(rf"聚四氟乙烯|polytetrafluoroethylene|{_bounded_family(r'(?-i:PTFE)')}"),
        "PTFE",
    ),
    (_family_re(rf"聚偏氟乙烯|polyvinylidene\s+fluoride|{_bounded_family(r'(?-i:PVDF)')}"), "PVDF"),
    (
        _family_re(
            rf"聚二甲基硅氧烷|硅橡胶|{_bounded_family(r'polydimethylsiloxane|polysiloxane|silicone|(?-i:PDMS)')}"
        ),
        "PDMS",
    ),
    (_family_re(rf"聚酰亚胺|polyimide|{_bounded_family(r'(?-i:PI)')}"), "PI"),
    (
        _family_re(
            rf"聚对苯二甲酸乙二醇酯|polyethylene\s+terephthalate|{_bounded_family(r'(?-i:rPET|PET)')}"
        ),
        "PET",
    ),
    (
        _family_re(
            rf"聚乙烯|polyethylene|{_bounded_family(r'(?-i:LLDPE|UHMWPE|HDPE|LDPE|PE(?!EK|KK|S|T|I))')}"
        ),
        "PE",
    ),
    (_family_re(rf"聚丙烯|polypropylene|{_bounded_family(r'(?-i:PP(?!O|E|S|A))')}"), "PP"),
    (
        _family_re(
            rf"尼龙\s*6(?![.,]?(?:6|12|10)|\d|[A-Za-z])|聚酰胺\s*6(?![.,]?(?:6|12|10)|\d|[A-Za-z])|"
            rf"nylon\s*6(?![.,]?(?:6|12|10)|\d|[A-Za-z])|polyamide\s*6(?![.,]?(?:6|12|10)|\d|[A-Za-z])|"
            rf"{_bounded_family(r'(?-i:PA)\s*6(?![.,]?(?:6|12|10)|\d|[A-Za-z])')}"
        ),
        "PA6",
    ),
    (_family_re(rf"聚碳酸酯|polycarbonate|{_bounded_family(r'(?-i:PC)')}"), "PC"),
    (_family_re(rf"环氧树脂|环氧|epoxy|{_bounded_family(r'(?-i:EPOXY)')}"), "EPOXY"),
)
# Resins outside the 34-family schema remain fail-closed. PS(?!U) must not eat PSU.
_UNSUPPORTED_FAMILY_RE = re.compile(
    r"聚氯乙烯|聚苯乙烯|芳纶|天然橡胶|"
    r"尼龙\s*6[.,]?10|聚酰胺\s*6[.,]?10|尼龙\s*6T|聚酰胺\s*6T|"
    r"(?<![A-Za-z0-9])(?:"
    r"polystyrene|natural\s+rubber|kevlar|aramid|"
    r"nylon\s*6[.,]?10|polyamide\s*6[.,]?10|nylon\s*6T|polyamide\s*6T|"
    r"PA\s*6[.,]?10|PA\s*6T|"
    r"PEKK|PEK|PBI|PETG|"
    r"PHBV|PVC|ASA|SAN|EVOH|PVDC|SBS|SEBS|EPDM|NBR|FKM|SBR|EVA|"
    r"FEP|PFA|ETFE|PCL|PHA|COC|COP|"
    r"PPO|PPE|PBS|"
    r"PS(?!U)"
    r")(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_STANDARD_RES = (
    re.compile(
        r"(?<![A-Za-z0-9])(?:(?-i:DIN)\s+)?(?:(?-i:EN)\s+)?ISO[\s-]*\d+(?:-\d+)*(?:/(?=\d+(?![A-Za-z]))\d+)*"
        r"(?:/[A-Za-z0-9]*[A-Za-z][A-Za-z0-9]*)?"
        r"(?:/\d+(?:\.\d+)?)?"
        r"(?::\d{4})?"
        r"(?:\s*\(\s*[A-Za-z0-9]+\s*\))?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![A-Za-z0-9])(?:(?-i:DIN)\s+)?(?-i:EN)\s*\d+(?:-\d+)*(?::\d{4})?(?:\s*\(\s*[A-Za-z0-9]+\s*\))?",
        re.IGNORECASE,
    ),
    re.compile(r"(?<![A-Za-z0-9])ASTM\s*D\s*\d+(?:\s+Type\s+[A-Za-z0-9]+)?", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])UL\s*-?\s*94(?![A-Za-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9])IEC\s*\d+(?:-\d+)*", re.IGNORECASE),
    re.compile(
        r"(?<![A-Za-z0-9])(?-i:GB)\s*/\s*(?-i:T)\s*\d+(?:\.\d+)?(?:[-:]\d+)*(?:/[A-Za-z0-9]+)?(?:\s*\(\s*[A-Za-z0-9]+\s*\))?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![A-Za-z0-9])(?-i:GB)\s+\d+(?:\.\d+)?(?:[-:]\d+)*(?:\s*\(\s*[A-Za-z0-9]+\s*\))?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![A-Za-z0-9])(?-i:JIS)\s*[A-Z]\s*\d+(?:[-:]\d+)*(?:\s*\(\s*[A-Za-z0-9]+\s*\))?",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?<![A-Za-z0-9])(?-i:DIN)\s*\d+(?:-\d+)*(?::\d{4})?(?:\s*\(\s*[A-Za-z0-9]+\s*\))?",
        re.IGNORECASE,
    ),
)
_FREQ_SCALE = {"hz": 1.0, "khz": 1e3, "mhz": 1e6, "ghz": 1e9}


def _boundary(inner: str) -> str:
    return rf"(?<![A-Za-z0-9])(?:{inner})(?![A-Za-z0-9])"


_PROPERTY_SPECS: tuple[tuple[re.Pattern[str], str, str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), name, kind)
    for pattern, name, kind in (
        (r"悬臂梁无缺口冲击强度", "unnotched_impact", "unnotched_impact"),
        (r"简支梁无缺口冲击强度", "unnotched_impact", "unnotched_impact"),
        (r"无缺口悬臂梁冲击强度", "unnotched_impact", "unnotched_impact"),
        (r"无缺口简支梁冲击强度", "unnotched_impact", "unnotched_impact"),
        (r"无缺口冲击强度", "unnotched_impact", "unnotched_impact"),
        (r"无缺口冲击", "unnotched_impact", "unnotched_impact"),
        (_boundary(r"un-?notched\s+izod\s+impact(?:\s+strength)?"), "unnotched_impact", "unnotched_impact"),
        (_boundary(r"un-?notched\s+charpy\s+impact(?:\s+strength)?"), "unnotched_impact", "unnotched_impact"),
        (_boundary(r"un-?notched\s+impact(?:\s+strength)?"), "unnotched_impact", "unnotched_impact"),
        (r"悬臂梁缺口冲击强度", "impact", "impact"),
        (r"简支梁缺口冲击强度", "impact", "impact"),
        (r"缺口冲击强度", "impact", "impact"),
        (r"缺口冲击", "impact", "impact"),
        (r"冲击强度", "impact", "impact"),
        (_boundary(r"notched\s+izod\s+impact(?:\s+strength)?"), "impact", "impact"),
        (_boundary(r"notched\s+charpy\s+impact(?:\s+strength)?"), "impact", "impact"),
        (_boundary(r"notched\s+impact(?:\s+strength)?"), "impact", "impact"),
        (_boundary(r"izod\s+impact(?:\s+strength)?"), "impact", "impact"),
        (_boundary(r"charpy\s+impact(?:\s+strength)?"), "impact", "impact"),
        (_boundary(r"impact\s+strength"), "impact", "impact"),
        (r"拉伸弹性模量", "tensile_modulus", "stress"),
        (r"拉伸模量", "tensile_modulus", "stress"),
        (_boundary(r"tensile\s+elastic\s+modulus"), "tensile_modulus", "stress"),
        (_boundary(r"tensile\s+modulus"), "tensile_modulus", "stress"),
        (_boundary(r"young'?s\s+modulus"), "tensile_modulus", "stress"),
        (r"弯曲弹性模量", "flexural_modulus", "stress"),
        (r"弯曲模量", "flexural_modulus", "stress"),
        (_boundary(r"flexural\s+modulus"), "flexural_modulus", "stress"),
        (_boundary(r"bending\s+modulus"), "flexural_modulus", "stress"),
        (r"拉伸强度", "tensile_strength", "stress"),
        (r"拉伸应力", "tensile_strength", "stress"),
        (_boundary(r"tensile\s+strength"), "tensile_strength", "stress"),
        (r"弯曲强度", "flexural_strength", "stress"),
        (_boundary(r"flexural\s+strength"), "flexural_strength", "stress"),
        (_boundary(r"bending\s+strength"), "flexural_strength", "stress"),
        (r"断裂伸长率", "elongation_at_break", "percent"),
        (r"伸长率", "elongation_at_break", "percent"),
        (_boundary(r"elongation\s+at\s+break"), "elongation_at_break", "percent"),
        (_boundary(r"elongation"), "elongation_at_break", "percent"),
        (r"热变形温度", "hdt", "temp"),
        (_boundary(r"heat\s+deflection\s+temperature"), "hdt", "temp"),
        (_boundary(r"heat\s+distortion\s+temperature"), "hdt", "temp"),
        (_boundary(r"hdt"), "hdt", "temp"),
        (r"玻璃化转变温度", "glass_transition_temp", "temp"),
        (r"玻璃化温度", "glass_transition_temp", "temp"),
        (
            _boundary(r"glass[-\s]+transition(?:[-\s]+temperature)?"),
            "glass_transition_temp",
            "temp",
        ),
        (_boundary(r"tg"), "glass_transition_temp", "temp"),
        (r"熔融温度", "melting_temp", "temp"),
        (r"熔点", "melting_temp", "temp"),
        (_boundary(r"melting\s+(?:temperature|point)"), "melting_temp", "temp"),
        (_boundary(r"tm"), "melting_temp", "temp"),
        (r"密度", "density", "density"),
        (r"比重", "density", "density"),
        (_boundary(r"specific\s+gravity"), "density", "density"),
        (_boundary(r"density"), "density", "density"),
        (r"吸水率", "water_absorption_24h", "percent"),
        (_boundary(r"water\s+absorption"), "water_absorption_24h", "percent"),
        (r"成型收缩率", "mold_shrinkage", "percent"),
        (r"模具收缩率", "mold_shrinkage", "percent"),
        (r"收缩率", "mold_shrinkage", "percent"),
        (_boundary(r"mold\s+shrinkage"), "mold_shrinkage", "percent"),
        (_boundary(r"mould\s+shrinkage"), "mold_shrinkage", "percent"),
        (r"体积电阻率", "volume_resistivity", "resistivity"),
        (_boundary(r"volume\s+resistivity"), "volume_resistivity", "resistivity"),
        (r"介电常数", "dielectric_constant", "dielectric"),
        (_boundary(r"dielectric\s+constant"), "dielectric_constant", "dielectric"),
        (r"线膨胀系数", "cte", "cte"),
        (r"热膨胀系数", "cte", "cte"),
        (
            _boundary(r"coefficient\s+of\s+(?:linear\s+)?thermal\s+expansion"),
            "cte",
            "cte",
        ),
        (_boundary(r"clte"), "cte", "cte"),
        (_boundary(r"cte"), "cte", "cte"),
        (r"阻燃等级", "ul94_rating", "enum"),
        (r"阻燃要求", "ul94_rating", "enum"),
        (r"阻燃(?=\s*(?:(?i:V-[012]|5V[AB])|HB)(?![A-Za-z0-9]))", "ul94_rating", "enum"),
        (_boundary(r"flame\s+rating"), "ul94_rating", "enum"),
        (r"(?<![A-Za-z0-9])UL\s*-?\s*94(?![A-Za-z0-9])", "ul94_rating", "enum"),
        (r"熔体质量流动速率", "melt_flow_rate", "mfr"),
        (r"熔体流动速率", "melt_flow_rate", "mfr"),
        (r"熔融指数", "melt_flow_rate", "mfr"),
        (r"熔指", "melt_flow_rate", "mfr"),
        (_boundary(r"melt\s+flow\s+(?:rate|index)"), "melt_flow_rate", "mfr"),
        (_boundary(r"mfr"), "melt_flow_rate", "mfr"),
        (_boundary(r"mfi"), "melt_flow_rate", "mfr"),
        (r"极限氧指数", "limiting_oxygen_index", "percent"),
        (r"氧指数", "limiting_oxygen_index", "percent"),
        (_boundary(r"limiting\s+oxygen\s+index"), "limiting_oxygen_index", "percent"),
        (_boundary(r"oxygen\s+index"), "limiting_oxygen_index", "percent"),
        (_boundary(r"loi"), "limiting_oxygen_index", "percent"),
        (r"相比漏电起痕指数", "comparative_tracking_index", "voltage"),
        (r"漏电起痕指数", "comparative_tracking_index", "voltage"),
        (
            _boundary(r"comparative\s+tracking\s+index"),
            "comparative_tracking_index",
            "voltage",
        ),
        (_boundary(r"cti"), "comparative_tracking_index", "voltage"),
        (r"灼热丝起燃温度", "glow_wire_ignition_temp", "temp"),
        (r"灼热丝着火温度", "glow_wire_ignition_temp", "temp"),
        (
            _boundary(r"glow[-\s]+wire\s+ignition\s+temp(?:erature)?"),
            "glow_wire_ignition_temp",
            "temp",
        ),
        (_boundary(r"gwit"), "glow_wire_ignition_temp", "temp"),
        (r"灼热丝可燃性指数", "glow_wire_flammability_index", "temp"),
        (r"灼热丝燃烧指数", "glow_wire_flammability_index", "temp"),
        (
            _boundary(r"glow[-\s]+wire\s+flammability\s+index"),
            "glow_wire_flammability_index",
            "temp",
        ),
        (_boundary(r"gwfi"), "glow_wire_flammability_index", "temp"),
        (r"维卡软化温度", "vicat_softening_temp", "temp"),
        (r"维卡软化点", "vicat_softening_temp", "temp"),
        (
            _boundary(r"vicat\s+softening\s+(?:temperature|point|temp)"),
            "vicat_softening_temp",
            "temp",
        ),
        (_boundary(r"vicat"), "vicat_softening_temp", "temp"),
        (r"弯曲断裂应变", "flexural_strain", "percent"),
        (r"弯曲应变", "flexural_strain", "percent"),
        (_boundary(r"flexural\s+strain(?:\s+at\s+break)?"), "flexural_strain", "percent"),
        (_boundary(r"bending\s+strain"), "flexural_strain", "percent"),
        (r"抗压强度", "compressive_strength", "stress"),
        (r"压缩强度", "compressive_strength", "stress"),
        (_boundary(r"compressive\s+strength"), "compressive_strength", "stress"),
        (_boundary(r"compression\s+strength"), "compressive_strength", "stress"),
        (r"介电损耗角正切", "dissipation_factor", "dielectric"),
        (r"介电损耗因数", "dissipation_factor", "dielectric"),
        (r"介质损耗因数", "dissipation_factor", "dielectric"),
        (r"损耗角正切", "dissipation_factor", "dielectric"),
        (r"介电损耗", "dissipation_factor", "dielectric"),
        (_boundary(r"dissipation\s+factor"), "dissipation_factor", "dielectric"),
        (_boundary(r"loss\s+tangent"), "dissipation_factor", "dielectric"),
        (_boundary(r"tan\s*(?:delta|δ)"), "dissipation_factor", "dielectric"),
        (r"邵氏\s*D\s*硬度", "shore_hardness_d", "shore_d"),
        (r"邵氏硬度\s*D", "shore_hardness_d", "shore_d"),
        (r"肖氏\s*D\s*硬度", "shore_hardness_d", "shore_d"),
        (r"邵氏\s*D", "shore_hardness_d", "shore_d"),
        (r"肖氏\s*D", "shore_hardness_d", "shore_d"),
        (_boundary(r"shore\s+d\s+hardness"), "shore_hardness_d", "shore_d"),
        (_boundary(r"shore\s+hardness\s+d"), "shore_hardness_d", "shore_d"),
        (_boundary(r"shore\s+d"), "shore_hardness_d", "shore_d"),
        (_boundary(r"durometer\s+d"), "shore_hardness_d", "shore_d"),
        (r"邵氏\s*A\s*硬度", "shore_hardness_a", "shore_a"),
        (r"邵氏硬度\s*A", "shore_hardness_a", "shore_a"),
        (r"肖氏\s*A\s*硬度", "shore_hardness_a", "shore_a"),
        (r"邵氏\s*A", "shore_hardness_a", "shore_a"),
        (r"肖氏\s*A", "shore_hardness_a", "shore_a"),
        (_boundary(r"shore\s+a\s+hardness"), "shore_hardness_a", "shore_a"),
        (_boundary(r"shore\s+hardness\s+a"), "shore_hardness_a", "shore_a"),
        (_boundary(r"shore\s+a"), "shore_hardness_a", "shore_a"),
        (_boundary(r"durometer\s+a"), "shore_hardness_a", "shore_a"),
        (r"表面电阻率", "surface_resistivity", "surface_resistivity"),
        (r"表面阻抗率", "surface_resistivity", "surface_resistivity"),
        (_boundary(r"surface\s+resistivity"), "surface_resistivity", "surface_resistivity"),
        (r"介电击穿强度", "dielectric_strength", "dielectric_strength"),
        (r"击穿强度", "dielectric_strength", "dielectric_strength"),
        (r"击穿场强", "dielectric_strength", "dielectric_strength"),
        (r"介电强度", "dielectric_strength", "dielectric_strength"),
        (r"电气强度", "dielectric_strength", "dielectric_strength"),
        (_boundary(r"dielectric\s+strength"), "dielectric_strength", "dielectric_strength"),
        (_boundary(r"breakdown\s+strength"), "dielectric_strength", "dielectric_strength"),
        (_boundary(r"electric\s+strength"), "dielectric_strength", "dielectric_strength"),
        (r"导热系数", "thermal_conductivity", "thermal_conductivity"),
        (r"热导率", "thermal_conductivity", "thermal_conductivity"),
        (r"导热率", "thermal_conductivity", "thermal_conductivity"),
        (_boundary(r"thermal\s+conductivity"), "thermal_conductivity", "thermal_conductivity"),
    )
)
_COMP_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r">="), "gte"),
    (re.compile(r"<="), "lte"),
    (re.compile(r"≥"), "gte"),
    (re.compile(r"≤"), "lte"),
    (re.compile(r"(?<![<>=])>(?!=)"), "gt"),
    (re.compile(r"(?<![<>=])<(?!=)"), "lt"),
    (re.compile(r"大于等于"), "gte"),
    (re.compile(r"小于等于"), "lte"),
    (re.compile(r"不低于"), "gte"),
    (re.compile(r"不少于"), "gte"),
    (re.compile(r"不超过"), "lte"),
    (re.compile(r"高于"), "gt"),
    (re.compile(r"大于"), "gt"),
    (re.compile(r"低于"), "lt"),
    (re.compile(r"小于"), "lt"),
    (re.compile(r"至少"), "gte"),
    (re.compile(r"至多"), "lte"),
    (re.compile(r"\bgreater\s+than\s+or\s+equal\s+to\b", re.IGNORECASE), "gte"),
    (re.compile(r"\bless\s+than\s+or\s+equal\s+to\b", re.IGNORECASE), "lte"),
    (re.compile(r"\bgreater\s+than\b", re.IGNORECASE), "gt"),
    (re.compile(r"\bless\s+than\b", re.IGNORECASE), "lt"),
    (re.compile(r"\bat\s+least\b", re.IGNORECASE), "gte"),
    (re.compile(r"\bat\s+most\b", re.IGNORECASE), "lte"),
    (re.compile(r"\babove\b", re.IGNORECASE), "gt"),
    (re.compile(r"\bbelow\b", re.IGNORECASE), "lt"),
    (re.compile(r"\bexceed(?:s|ed|ing)?\b", re.IGNORECASE), "gt"),
)
_KIND_QTYS = {
    "stress": frozenset({"stress"}),
    "temp": frozenset({"temp"}),
    "percent": frozenset({"percent"}),
    "impact": frozenset({"impact_kj", "impact_j"}),
    "unnotched_impact": frozenset({"impact_kj", "impact_j"}),
    "density": frozenset({"density"}),
    "resistivity": frozenset({"resistivity"}),
    "surface_resistivity": frozenset({"surface_resistivity"}),
    "cte": frozenset({"cte"}),
    "enum": frozenset(),
    "dielectric": frozenset({"dimensionless"}),
    "dielectric_strength": frozenset({"dielectric_strength"}),
    "thermal_conductivity": frozenset({"thermal_conductivity"}),
    "shore_d": frozenset({"shore_d"}),
    "shore_a": frozenset({"shore_a"}),
    "mfr": frozenset({"mfr"}),
    "voltage": frozenset({"voltage"}),
}
# Benign apposition connectors between adjacent bilingual synonyms of the same
# property (never newlines, digits, comparators, clause splitters, or condition states).
_SYNONYM_CONNECTOR_RE = re.compile(r"^(?:[ \t\u3000()（）/:：]|为|是|标准|等级|即)*$")
# Unambiguous single-purpose test standard families to prevent cross-property
# contamination (e.g., UL 94 must never bind to glass_transition_temp).
_STANDARD_PROPERTY_ALLOWLIST: dict[str, frozenset[str]] = {
    "UL 94": frozenset({"ul94_rating"}),
    "ISO 527": frozenset({"tensile_strength", "tensile_modulus", "elongation_at_break"}),
    "ASTM D638": frozenset({"tensile_strength", "tensile_modulus", "elongation_at_break"}),
    "GB/T 1040": frozenset({"tensile_strength", "tensile_modulus", "elongation_at_break"}),
    "JIS K 7161": frozenset({"tensile_strength", "tensile_modulus", "elongation_at_break"}),
    "DIN 53455": frozenset({"tensile_strength", "tensile_modulus", "elongation_at_break"}),
    "ISO 178": frozenset({"flexural_strength", "flexural_modulus", "flexural_strain"}),
    "ASTM D790": frozenset({"flexural_strength", "flexural_modulus", "flexural_strain"}),
    "GB/T 9341": frozenset({"flexural_strength", "flexural_modulus", "flexural_strain"}),
    "JIS K 7171": frozenset({"flexural_strength", "flexural_modulus", "flexural_strain"}),
    "ISO 604": frozenset({"compressive_strength"}),
    "ASTM D695": frozenset({"compressive_strength"}),
    "GB/T 1041": frozenset({"compressive_strength"}),
    "ISO 75": frozenset({"hdt"}),
    "ASTM D648": frozenset({"hdt"}),
    "GB/T 1634": frozenset({"hdt"}),
    "ISO 306": frozenset({"vicat_softening_temp"}),
    "ASTM D1525": frozenset({"vicat_softening_temp"}),
    "GB/T 1633": frozenset({"vicat_softening_temp"}),
    "JIS K 7206": frozenset({"vicat_softening_temp"}),
    "ISO 179": frozenset({"impact", "notched_impact_kj_m2", "notched_impact_j_m", "unnotched_impact", "unnotched_impact_kj_m2", "unnotched_impact_j_m"}),
    "ISO 180": frozenset({"impact", "notched_impact_kj_m2", "notched_impact_j_m", "unnotched_impact", "unnotched_impact_kj_m2", "unnotched_impact_j_m"}),
    "ASTM D256": frozenset({"impact", "notched_impact_kj_m2", "notched_impact_j_m"}),
    "ASTM D4812": frozenset({"unnotched_impact", "unnotched_impact_kj_m2", "unnotched_impact_j_m"}),
    "GB/T 1843": frozenset({"impact", "notched_impact_kj_m2", "notched_impact_j_m", "unnotched_impact", "unnotched_impact_kj_m2", "unnotched_impact_j_m"}),
    "GB/T 1043": frozenset({"impact", "notched_impact_kj_m2", "notched_impact_j_m", "unnotched_impact", "unnotched_impact_kj_m2", "unnotched_impact_j_m"}),
    "ISO 1183": frozenset({"density"}),
    "ASTM D792": frozenset({"density"}),
    "GB/T 1033": frozenset({"density"}),
    "ISO 11357": frozenset({"glass_transition_temp", "melting_temp"}),
    "ASTM D3418": frozenset({"glass_transition_temp", "melting_temp"}),
    "ISO 11359": frozenset({"cte"}),
    "ASTM D696": frozenset({"cte"}),
    "ISO 62": frozenset({"water_absorption_24h"}),
    "ASTM D570": frozenset({"water_absorption_24h"}),
    "ISO 294": frozenset({"mold_shrinkage"}),
    "ASTM D955": frozenset({"mold_shrinkage"}),
    "ISO 1133": frozenset({"melt_flow_rate"}),
    "ISO 1133-1": frozenset({"melt_flow_rate"}),
    "ISO 1133-2": frozenset({"melt_flow_rate"}),
    "ASTM D1238": frozenset({"melt_flow_rate"}),
    "GB/T 3682": frozenset({"melt_flow_rate"}),
    "JIS K 7210": frozenset({"melt_flow_rate"}),
    "ISO 4589": frozenset({"limiting_oxygen_index"}),
    "ASTM D2863": frozenset({"limiting_oxygen_index"}),
    "GB/T 2406": frozenset({"limiting_oxygen_index"}),
    "JIS K 7201": frozenset({"limiting_oxygen_index"}),
    "IEC 60093": frozenset({"volume_resistivity", "surface_resistivity"}),
    "IEC 62631": frozenset({"volume_resistivity", "surface_resistivity"}),
    "IEC 62631-3-2": frozenset({"surface_resistivity"}),
    "ASTM D257": frozenset({"volume_resistivity", "surface_resistivity"}),
    "ASTM D149": frozenset({"dielectric_strength"}),
    "IEC 60243": frozenset({"dielectric_strength"}),
    "ASTM D2240": frozenset({"shore_hardness_d", "shore_hardness_a"}),
    "ISO 868": frozenset({"shore_hardness_d", "shore_hardness_a"}),
    "ISO 22007": frozenset({"thermal_conductivity"}),
    "ASTM E1461": frozenset({"thermal_conductivity"}),
    "ASTM D5470": frozenset({"thermal_conductivity"}),
    "IEC 60112": frozenset({"comparative_tracking_index"}),
    "ASTM D3638": frozenset({"comparative_tracking_index"}),
    "GB/T 4207": frozenset({"comparative_tracking_index"}),
    "IEC 60695": frozenset({"glow_wire_ignition_temp", "glow_wire_flammability_index"}),
    "IEC 60695-2-11": frozenset({"glow_wire_ignition_temp", "glow_wire_flammability_index"}),
    "IEC 60695-2-12": frozenset({"glow_wire_flammability_index"}),
    "IEC 60695-2-13": frozenset({"glow_wire_ignition_temp"}),
    "ISO 60695": frozenset({"glow_wire_ignition_temp", "glow_wire_flammability_index"}),
    "ISO 60695-2-11": frozenset({"glow_wire_ignition_temp", "glow_wire_flammability_index"}),
    "ISO 60695-2-12": frozenset({"glow_wire_flammability_index"}),
    "ISO 60695-2-13": frozenset({"glow_wire_ignition_temp"}),
    "IEC 60250": frozenset({"dielectric_constant", "dissipation_factor"}),
    "ASTM D150": frozenset({"dielectric_constant", "dissipation_factor"}),
}


class StructuredParseError(ValueError):
    """A Mode A/C question did not become a legal structured query."""

    def __init__(self, message: str = _PARSE_FAILED) -> None:
        super().__init__(message)


class _Incomplete(Exception):
    """Deterministic parse hit an ambiguous or dangling constraint."""


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """One 3-mode routing decision.

    ``trigger_reasons`` stays empty when routing is disabled, including for
    questions that would have been Mode A. ``has_mechanism_intent`` is still
    filled so ablation logs can see the wording.
    """

    mode: RouteMode
    triggered_mode_a: bool
    trigger_reasons: tuple[str, ...]
    has_mechanism_intent: bool
    routing_enabled: bool


@dataclass(frozen=True, slots=True)
class QueryIntentSignals:
    """Lightweight intent, comparison, family, and exact-code signals."""

    is_comparison: bool = False
    comparison_targets: tuple[str, ...] = ()
    soft_families: tuple[str, ...] = ()
    has_exact_code: bool = False
    suggested_intent: QueryIntent = "mechanism"


@dataclass(frozen=True, slots=True)
class _Span:
    start: int
    end: int


@dataclass
class _Prop:
    start: int
    end: int
    name: str
    kind: str
    comparator: str | None = None
    value_si: float | None = None
    value_si_min: float | None = None
    value_si_max: float | None = None
    enum_value: str | None = None
    enum_values: list[str] | None = None
    ul94_at_least: bool = False
    valued: bool = False
    condition_state: str | None = None
    load_mpa: float | None = None
    load_kg: float | None = None
    direction: str | None = None
    temp_c: float | None = None
    thickness_mm: float | None = None
    thickness_envelope_max: bool = False
    frequency_hz: float | None = None


@dataclass(frozen=True, slots=True)
class _Qty:
    start: int
    end: int
    number_start: int
    number_text: str
    unit: str
    kind: str
    op: str | None


@dataclass(frozen=True, slots=True)
class _Between:
    start: int
    end: int
    left_text: str
    right_text: str
    unit: str
    kind: str


@dataclass(frozen=True, slots=True)
class _Standard:
    start: int
    end: int
    raw: str
    family: str | None
    specimen_code: str | None


def route_query(
    query_text: str,
    *,
    enable_mode_a_routing: bool = True,
    alias_registry: Mapping[str, Any] | None = None,
    caller_scope_filter: str | None = None,
) -> RouteDecision:
    """Choose Mode A, B, or C. Bare property names never open Mode A.

    ``enable_mode_a_routing=False`` is the ``E0``–``E4a`` switch: the result
    is Mode B with ``triggered_mode_a`` false and no trigger reasons.
    """

    if not isinstance(query_text, str):
        raise TypeError("query_text must be a string")
    mechanism = _has_mechanism(query_text)
    if not enable_mode_a_routing:
        return RouteDecision(
            mode="B",
            triggered_mode_a=False,
            trigger_reasons=(),
            has_mechanism_intent=mechanism,
            routing_enabled=False,
        )
    reasons: list[str] = []
    has_comparator = _TRIGGER_COMPARATOR.search(query_text) is not None
    if (
        has_comparator
        and _BETWEEN_RE.search(query_text) is None
        and _MECH_BETWEEN_RE.search(query_text) is not None
    ):
        # Ignore non-numeric prose "between A and B" (e.g. "trade-off between TS and elongation").
        stripped_between = _MECH_BETWEEN_RE.sub(" ", query_text)
        has_comparator = _TRIGGER_COMPARATOR.search(stripped_between) is not None
    if (
        has_comparator
        and mechanism
        and _RANGE_RE.search(query_text) is None
        and _BETWEEN_RE.search(query_text) is None
        and re.search(
            rf"(?<![A-Za-z0-9.])\d+(?:\.\d+)?\s*[-–—]\s*\d+(?:\.\d+)?\s*(?:{_UNIT_SRC})",
            query_text,
            re.IGNORECASE,
        )
        is None
    ):
        # Ignore bare prose nouns "范围/区间" on pure mechanism questions with no numeric range.
        stripped_range_words = re.sub(r"范围|区间", " ", query_text)
        has_comparator = _TRIGGER_COMPARATOR.search(stripped_range_words) is not None
    has_rating = _FLAME_RE.search(query_text) is not None
    pure_unit_inquiry = _is_pure_unit_inquiry(
        query_text,
        has_comparator=has_comparator,
        has_rating=has_rating,
        alias_registry=alias_registry,
    )
    has_grade = (
        False
        if pure_unit_inquiry
        else _has_grade_filter(
            query_text,
            alias_registry,
            has_comparator=has_comparator,
            has_rating=has_rating,
            caller_scope_filter=caller_scope_filter,
        )
    )
    if (
        not has_grade
        and not pure_unit_inquiry
        and _has_unsupported_family(query_text)
        and _LOOKUP_RE.search(query_text) is not None
        and _find_properties(_prepare(query_text))
    ):
        has_grade = True
    has_ul_enum = has_rating or (
        _UL_RE.search(query_text) is not None
        and (not mechanism or has_comparator or has_grade)
    )
    has_qty = (
        _QTY_RE.search(query_text) is not None
        or _VOLT_RE.search(query_text) is not None
        or _KELVIN_RE.search(query_text) is not None
    )
    if has_comparator:
        reasons.append("comparator_or_range")
    # Incidental process temperatures and percents on a pure mechanism
    # question stay on Mode B. Comparators, UL94 ratings, and grade lookups
    # still open Mode A / Mode C.
    if has_ul_enum or (
        has_qty and (not (mechanism or pure_unit_inquiry) or has_comparator or has_grade)
    ):
        reasons.append("value_with_unit_or_enum")
    if has_grade:
        reasons.append("grade_filter_or_lookup")
    if _is_top_n_ranking_query(query_text) or _is_pareto_ranking_query(query_text):
        reasons.append("ranking_or_pareto")
    triggered = bool(reasons)
    if not triggered:
        mode: RouteMode = "B"
    elif mechanism:
        mode = "C"
    else:
        mode = "A"
    return RouteDecision(
        mode=mode,
        triggered_mode_a=triggered,
        trigger_reasons=tuple(reasons),
        has_mechanism_intent=mechanism,
        routing_enabled=True,
    )


def _has_structured_cue(
    text: str,
    alias_registry: Mapping[str, Any] | None = None,
) -> bool:
    prepared = _prepare(text)
    if _TRIGGER_COMPARATOR.search(prepared) is not None:
        return True
    if _has_value_or_enum(prepared):
        return True
    if _SCREEN_CN.search(prepared) is not None or _SCREEN_EN.search(prepared) is not None:
        return True
    if _find_grade(prepared, alias_registry, exclude_spans=_consumed_value_spans(prepared)) is not None:
        return True
    return bool(_find_properties(prepared))


def _strip_mode_c_filter_first(
    text: str,
    alias_registry: Mapping[str, Any] | None = None,
) -> str | None:
    found = _MODE_C_FILTER_FIRST_SPLIT.search(text)
    if found is None:
        return None
    prefix = text[: found.start()].strip()
    if not prefix:
        return None
    if _MODE_C_PURE_MECH_START.search(prefix) is not None:
        return None
    if not _has_structured_cue(prefix, alias_registry):
        return None
    return prefix


def _extract_structured_filter_prefix(
    query_text: str,
    alias_registry: Mapping[str, Any] | None = None,
) -> str:
    stripped = query_text.strip()
    if not stripped:
        return stripped
    prefix = _strip_mode_c_filter_first(stripped, alias_registry)
    if prefix is not None:
        return prefix
    for pattern in (_MODE_C_MECH_FIRST_ZH, _MODE_C_MECH_FIRST_EN):
        for found in pattern.finditer(stripped):
            lead = stripped[: found.start()].strip()
            if not lead or not _has_mechanism(lead):
                continue
            tail = stripped[found.end() :].strip()
            if not tail:
                continue
            nested = _strip_mode_c_filter_first(tail, alias_registry)
            candidate = nested if nested is not None else tail
            if _MODE_C_PURE_MECH_START.search(candidate) is not None:
                continue
            if _has_structured_cue(candidate, alias_registry):
                return candidate
    return stripped


def extract_structured_filter_prefix(query_text: str) -> str:
    """Isolate the structured filter clause from a compound Mode C query."""

    if not isinstance(query_text, str):
        raise TypeError("query_text must be a string")
    return _extract_structured_filter_prefix(query_text)


def parse_structured_query(
    query_text: str,
    *,
    caller_scope_filter: str = "public",
    allow_cross_doc_join: bool = False,
    min_trust_level: TrustLevel | None = None,
    alias_registry: Mapping[str, Any] | None = None,
    llm_parser: LLMParser | None = None,
) -> MultiPropertyFilterQuery:
    """Parse a Chinese or English polymer constraint into a gate query.

    A deterministic miss, or an ambiguous constraint, calls ``llm_parser``
    when one was supplied. ``None`` or an invalid object raises
    ``StructuredParseError('structured_parse_failed')``.
    """

    if not isinstance(query_text, str):
        raise TypeError("query_text must be a string")
    decision = route_query(
        query_text,
        alias_registry=alias_registry,
        caller_scope_filter=caller_scope_filter,
    )
    candidate = (
        _extract_structured_filter_prefix(query_text, alias_registry=alias_registry)
        if decision.mode == "C"
        else query_text
    )
    prepared = _prepare(candidate)
    if _has_unsupported_family(prepared) and not _find_grades(
        prepared,
        alias_registry,
        exclude_spans=_consumed_value_spans(prepared),
        caller_scope_filter=caller_scope_filter,
    ):
        raise StructuredParseError("unsupported_polymer_family")
    try:
        parsed = _parse_deterministic(
            candidate,
            caller_scope_filter=caller_scope_filter,
            allow_cross_doc_join=allow_cross_doc_join,
            min_trust_level=min_trust_level,
            alias_registry=alias_registry,
        )
    except (_Incomplete, ValidationError, UnsupportedUnitError, InvalidIntervalError, OverflowError):
        parsed = None
    if parsed is not None:
        return _overlay(
            parsed,
            caller_scope_filter=caller_scope_filter,
            allow_cross_doc_join=allow_cross_doc_join,
            min_trust_level=min_trust_level,
        )
    if llm_parser is not None:
        try:
            alternative = llm_parser(candidate)
        except StructuredParseError:
            raise
        except Exception as exc:
            raise StructuredParseError(_PARSE_FAILED) from exc
        if isinstance(alternative, MultiPropertyFilterQuery) and alternative.predicates:
            return _overlay(
                alternative,
                caller_scope_filter=caller_scope_filter,
                allow_cross_doc_join=allow_cross_doc_join,
                min_trust_level=min_trust_level,
            )
    raise StructuredParseError(_PARSE_FAILED)


def _overlay(
    query: MultiPropertyFilterQuery,
    *,
    caller_scope_filter: str,
    allow_cross_doc_join: bool,
    min_trust_level: TrustLevel | None,
) -> MultiPropertyFilterQuery:
    try:
        return query.model_copy(
            update={
                "caller_scope_filter": caller_scope_filter,
                "allow_cross_doc_join": allow_cross_doc_join,
                "min_trust_level": min_trust_level,
            }
        )
    except ValidationError as exc:
        raise StructuredParseError(_PARSE_FAILED) from exc


def _prepare(text: str) -> str:
    return text.replace("®", " ").replace("™", " ").replace("©", " ")


def _has_mechanism(text: str) -> bool:
    if any(term in text for term in _MECH_CN):
        return True
    if _MECH_CN_RE.search(text) is not None:
        return True
    if _MECH_EN.search(text) is not None:
        return True
    is_pareto_or_screen = _is_pareto_ranking_query(text) or (
        _screening(text)
        and re.search(r"最优|最佳|前\s*\d+|牌号|\bgrades?\b", text, re.IGNORECASE) is not None
    )
    return bool(
        not is_pareto_or_screen
        and ("权衡" in text or _TRADEOFF_EN_RE.search(text) is not None)
    )


def _has_value_or_enum(text: str) -> bool:
    if _UL_RE.search(text) or _FLAME_RE.search(text):
        return True
    if _QTY_RE.search(text) or _VOLT_RE.search(text):
        return True
    return _KELVIN_RE.search(text) is not None


def _is_pure_unit_inquiry(
    text: str,
    *,
    has_comparator: bool,
    has_rating: bool,
    alias_registry: Mapping[str, Any] | None = None,
) -> bool:
    if has_comparator or has_rating:
        return False
    if _EXP_PREFIX_RE.search(text) is not None:
        return False
    prepared = _prepare(text)
    if (
        _SCREEN_CN.search(prepared) is not None
        or _SCREEN_EN.search(prepared) is not None
        or _SCREEN_VERB_RE.search(prepared) is not None
    ):
        return False
    if _LOOKUP_RE.search(prepared) is not None:
        return False
    if _UNIT_INQUIRY_RE.search(prepared) is None:
        return False
    if _has_unsupported_family(prepared):
        return False
    return not (
        (_find_properties(prepared) or _UL_RE.search(prepared) is not None)
        and (
            _brand_middle_spans(prepared)
            or _brand_spans(prepared)
            or _brand_num3_spans(prepared)
            or _alias_spans(prepared, alias_registry)
        )
    )


def _is_known_alias_grade(
    candidate: str,
    alias_registry: Mapping[str, Any] | None,
) -> bool:
    if not alias_registry:
        return False
    target = candidate.strip().casefold()
    if not target:
        return False
    try:
        items = list(alias_registry.items())
    except (TypeError, ValueError):
        return False
    for alias, canonicals in items:
        if isinstance(alias, str) and alias.strip().casefold() == target:
            return True
        try:
            surface = _alias_surface(canonicals)
        except TypeError:
            continue
        if surface and surface.casefold() == target:
            return True
    return False


def _is_standard_commercial_blend_token(token: str) -> bool:
    parts = [part.strip() for part in token.split("/")]
    return len(parts) >= 2 and all(
        _STANDARD_ALLOY_OR_GF_PART_RE.fullmatch(part) is not None for part in parts
    )


def _is_academic_lab_sample_token(raw_text: str, candidate: str) -> bool:
    token = candidate.strip()
    if not token:
        return False
    # Lab specimen codes carrying a trailing "#" (e.g. SH-BIO2IT-150-white-0#).
    if (
        re.search(rf"(?<![A-Za-z0-9]){re.escape(token)}#", raw_text, re.IGNORECASE)
        is not None
    ):
        return True
    # Standard commercial blends / GF-reinforced abbreviations (e.g. PA66/GF30, PC/ABS)
    # must never be treated as paper-local modified samples.
    if "/" in token and _is_standard_commercial_blend_token(token):
        return False
    # Slash-delimited composite formulations explicitly labeled as paper/lab samples.
    return "/" in token and _LAB_SAMPLE_CONTEXT_RE.search(raw_text) is not None


def _has_grade_filter(
    text: str,
    alias_registry: Mapping[str, Any] | None,
    *,
    has_comparator: bool = False,
    has_rating: bool = False,
    caller_scope_filter: str | None = None,
) -> bool:
    prepared = _prepare(text)
    screening = _SCREEN_CN.search(prepared) is not None or _SCREEN_EN.search(prepared) is not None
    if screening:
        return True
    grades = _find_grades(
        prepared,
        alias_registry,
        exclude_spans=_consumed_value_spans(prepared),
        caller_scope_filter=caller_scope_filter,
    )
    if not grades:
        return False
    if (
        len(grades) == 1
        and not has_comparator
        and not has_rating
        and _SCREEN_VERB_RE.search(prepared) is None
        and _EXP_PREFIX_RE.search(text) is None
        and not _is_known_alias_grade(grades[0], alias_registry)
        and _is_academic_lab_sample_token(text, grades[0])
    ):
        return False
    if _LOOKUP_RE.search(prepared):
        return True
    return bool(_find_properties(prepared))


def _covered(start: int, end: int, spans: list[_Span]) -> bool:
    return any(not (end <= span.start or start >= span.end) for span in spans)


def _greedy_spans(matches: list[tuple[int, int, Any]]) -> list[tuple[int, int, Any]]:
    ordered = sorted(matches, key=lambda item: (-(item[1] - item[0]), item[0]))
    taken: list[_Span] = []
    chosen: list[tuple[int, int, Any]] = []
    for start, end, payload in ordered:
        if _covered(start, end, taken):
            continue
        taken.append(_Span(start, end))
        chosen.append((start, end, payload))
    chosen.sort(key=lambda item: item[0])
    return chosen


def _merge_adjacent_synonym_props(text: str, props: list[_Prop]) -> list[_Prop]:
    """Collapse adjacent bilingual/apposition synonyms for the same property."""

    if len(props) < 2:
        return props
    merged: list[_Prop] = [props[0]]
    for curr in props[1:]:
        prev = merged[-1]
        if prev.name == curr.name and prev.kind == curr.kind and curr.start >= prev.end:
            between = text[prev.end : curr.start]
            if len(between) <= 8 and _SYNONYM_CONNECTOR_RE.fullmatch(between) is not None:
                merged[-1] = _Prop(
                    start=prev.start,
                    end=curr.end,
                    name=prev.name,
                    kind=prev.kind,
                )
                continue
        merged.append(curr)
    return merged


def _find_properties(text: str) -> list[_Prop]:
    matches: list[tuple[int, int, Any]] = []
    for pattern, name, kind in _PROPERTY_SPECS:
        for found in pattern.finditer(text):
            matches.append((found.start(), found.end(), (name, kind)))
    props = [
        _Prop(start=start, end=end, name=name, kind=kind)
        for start, end, (name, kind) in _greedy_spans(matches)
    ]
    return _merge_adjacent_synonym_props(text, props)


def _unit_key(unit: str) -> str:
    text = (
        unit.strip()
        .replace("℃", "degc")
        .replace("°C", "degc")
        .replace("°c", "degc")
        .replace("°F", "degf")
        .replace("°f", "degf")
        .replace("℉", "degf")
        .replace("Ω", "ohm")
        .replace("Ω", "ohm")
        .replace("ω", "ohm")
        .replace("·", "*")
        .replace("²", "^2")
        .replace("³", "^3")
    )
    return text.lower()


def _kind_of_unit(unit: str) -> str:
    key = re.sub(r"\s+", "", _unit_key(unit)).replace("⋅", "*").replace("−", "-").replace("–", "-").replace("—", "-")
    if key in {"gpa", "mpa", "psi"}:
        return "stress"
    if key in {"degc", "degf", "k"}:
        return "temp"
    if key in {"%", "vol%"}:
        return "percent"
    if key in {"g/10min", "dg/min"}:
        return "mfr"
    if key in {"v", "volt", "volts"}:
        return "voltage"
    if key in {"kj/m^2", "kj/m2", "kjm-2", "kjm^-2", "mj/mm^2", "mj/mm2", "j/m^2", "j/m2"}:
        return "impact_kj"
    if key in {
        "j/m", "j/cm", "ft*lb/in", "ft-lb/in", "ftlb/in",
        "ft*lbf/in", "ft-lbf/in", "ftlbf/in",
        "kgf*cm/cm", "kgf-cm/cm", "kgfcm/cm",
    }:
        return "impact_j"
    if key in {"shored", "shore-d", "scaled", "scale-d", "hd"}:
        return "shore_d"
    if key in {"shorea", "shore-a", "scalea", "scale-a", "ha"}:
        return "shore_a"
    if key in {
        "kv/mm", "kvmm-1", "kvmm^-1", "kv*mm-1", "kv*mm^-1",
        "mv/m", "mvm-1", "mvm^-1", "v/mil", "kv/cm", "v/mm",
    }:
        return "dielectric_strength"
    if key in {
        "w/(m*k)", "w/m*k", "w/mk", "wm-1k-1", "wm^-1k^-1",
        "w*m^-1*k^-1", "w*m-1*k-1", "w/(m*degc)", "w/m*degc", "w/mdegc", "w/m*c",
        "btu*in/(h*ft^2*degf)", "btu*in/(h*ft2*degf)",
        "btu*in/(h*ft^2*f)", "btu*in/(h*ft2*f)",
        "btu*in/(hr*ft^2*degf)", "btu*in/(hr*ft2*degf)",
        "btu*in/(hr*ft^2*f)", "btu*in/(hr*ft2*f)",
    }:
        return "thermal_conductivity"
    if key == "ppm/k":
        return "cte"
    if key in {"g/cm^3", "g/cm3", "g/cc", "kg/m^3", "kg/m3"}:
        return "density"
    if key in {
        "ohm*cm", "ohm-cm", "ohmcm", "ohm*m", "ohm-m", "ohmm",
        "tohm*cm", "tohm-cm", "tohmcm", "gohm*cm", "gohm-cm", "gohmcm",
        "mohm*cm", "mohm-cm", "mohmcm", "kohm*cm", "kohm-cm", "kohmcm",
        "tohm*m", "tohm-m", "tohmm", "gohm*m", "gohm-m", "gohmm",
        "mohm*m", "mohm-m", "mohmm", "kohm*m", "kohm-m", "kohmm",
    }:
        return "resistivity"
    if key in {
        "ohm/sq", "tohm/sq", "gohm/sq", "mohm/sq", "kohm/sq",
        "ohm/□", "tohm/□", "gohm/□", "mohm/□", "kohm/□",
    }:
        return "surface_resistivity"
    if key in _FREQ_SCALE:
        return "freq"
    if key == "mm":
        return "length"
    if key in {"dimensionless", "1"}:
        return "dimensionless"
    return "other"


def _comparator_before(text: str, number_start: int) -> str | None:
    best: tuple[tuple[int, int], str] | None = None
    for pattern, op in _COMP_PATTERNS:
        for found in pattern.finditer(text):
            if found.end() > number_start:
                continue
            if number_start - found.end() > 4:
                continue
            if number_start - found.start() > 40:
                continue
            key = (found.end() - found.start(), found.end())
            if best is None or key > best[0]:
                best = (key, op)
    if best is None:
        return None
    return best[1]


def _find_betweens(text: str) -> list[_Between]:
    matches: list[tuple[int, int, Any]] = []
    for found in _BETWEEN_RE.finditer(text):
        unit = found.group(3)
        matches.append(
            (
                found.start(),
                found.end(),
                _Between(
                    start=found.start(),
                    end=found.end(),
                    left_text=found.group(1),
                    right_text=found.group(2),
                    unit=unit,
                    kind=_kind_of_unit(unit),
                ),
            )
        )
    for found in _RANGE_RE.finditer(text):
        left_unit = found.group(2)
        right_unit = found.group(4)
        if left_unit is not None and _unit_key(left_unit) != _unit_key(right_unit):
            continue
        matches.append(
            (
                found.start(),
                found.end(),
                _Between(
                    start=found.start(),
                    end=found.end(),
                    left_text=found.group(1),
                    right_text=found.group(3),
                    unit=right_unit,
                    kind=_kind_of_unit(right_unit),
                ),
            )
        )
    return [payload for _start, _end, payload in _greedy_spans(matches)]


def _find_quantities(text: str, blocked: list[_Span]) -> list[_Qty]:
    found_qty: list[_Qty] = []
    occupied = list(blocked)
    for found in _QTY_RE.finditer(text):
        if _covered(found.start(), found.end(), occupied):
            continue
        unit = found.group(2)
        found_qty.append(
            _Qty(
                start=found.start(),
                end=found.end(),
                number_start=found.start(1),
                number_text=found.group(1),
                unit=unit,
                kind=_kind_of_unit(unit),
                op=_comparator_before(text, found.start(1)),
            )
        )
        occupied.append(_Span(found.start(), found.end()))
    for found in _VOLT_RE.finditer(text):
        if _covered(found.start(), found.end(), occupied):
            continue
        found_qty.append(
            _Qty(
                start=found.start(),
                end=found.end(),
                number_start=found.start(1),
                number_text=found.group(1),
                unit="V",
                kind="voltage",
                op=_comparator_before(text, found.start(1)),
            )
        )
        occupied.append(_Span(found.start(), found.end()))
    for found in _KELVIN_RE.finditer(text):
        if _covered(found.start(), found.end(), occupied):
            continue
        found_qty.append(
            _Qty(
                start=found.start(),
                end=found.end(),
                number_start=found.start(1),
                number_text=found.group(1),
                unit="K",
                kind="temp",
                op=_comparator_before(text, found.start(1)),
            )
        )
        occupied.append(_Span(found.start(), found.end()))
    found_qty.sort(key=lambda item: item.start)
    return found_qty


def _find_standards(text: str) -> list[_Standard]:
    matches: list[tuple[int, int, Any]] = []
    for pattern in _STANDARD_RES:
        for found in pattern.finditer(text):
            raw = " ".join(found.group(0).split())
            normalized = normalize_test_standard(raw)
            matches.append(
                (
                    found.start(),
                    found.end(),
                    _Standard(
                        start=found.start(),
                        end=found.end(),
                        raw=normalized.raw or raw,
                        family=normalized.family,
                        specimen_code=normalized.specimen_code,
                    ),
                )
            )
    return [payload for _start, _end, payload in _greedy_spans(matches)]


def _find_families(text: str) -> list[str]:
    matches: list[tuple[int, int, Any]] = []
    for pattern, family in _FAMILY_SPECS:
        for found in pattern.finditer(text):
            matches.append((found.start(), found.end(), family))
    return [family for _start, _end, family in _greedy_spans(matches)]


def _has_unsupported_family(text: str) -> bool:
    """True when ``text`` names a resin outside the 34-family schema.

    Spans already claimed by a supported family, a grade mention, or a test
    standard are ignored, so PA66 is not read as PA6 and a grade token is
    not read as a family.
    """

    prepared = _prepare(text)
    consumed = _consumed_value_spans(prepared)
    protected: list[_Span] = []
    for start, end, surface in (
        *_brand_middle_spans(prepared),
        *_brand_spans(prepared),
        *_brand_num3_spans(prepared),
        *_grade_token_spans(prepared, None, exclude_spans=consumed),
    ):
        if _UNSUPPORTED_FAMILY_RE.fullmatch(surface.strip()):
            continue
        if consumed and _covered(start, end, consumed):
            continue
        protected.append(_Span(start, end))
    for standard in _find_standards(prepared):
        protected.append(_Span(standard.start, standard.end))
    for pattern, _family in _FAMILY_SPECS:
        for found in pattern.finditer(prepared):
            protected.append(_Span(found.start(), found.end()))
    for found in _UNSUPPORTED_FAMILY_RE.finditer(prepared):
        if not _covered(found.start(), found.end(), protected):
            return True
    return False


_THICKNESS_ENVELOPE_SUFFIX_RE = re.compile(
    r"^\s*(?:(?:及以下|或以下|以内)|(?:or\s+less|and\s+below)\b)",
    re.IGNORECASE,
)
_UL94_OR_SEP_RE = re.compile(r"^\s*(?:或|或者|/|、|\bor\b)\s*$", re.IGNORECASE)
_UL94_AT_LEAST_PREFIX_RE = re.compile(
    r"(?:>=|≥|不低于|至少|达到|\bat\s+least\b)\s*$",
    re.IGNORECASE,
)
_UL94_AT_LEAST_SUFFIX_RE = re.compile(
    r"^\s*(?:(?:及以上|以上|或更高)|(?:or\s+better|or\s+higher|and\s+above)\b)",
    re.IGNORECASE,
)


def _find_rating_mentions(text: str) -> list[tuple[int, int, str]]:
    mentions: list[tuple[int, int, str]] = []
    for found in _FLAME_RE.finditer(text):
        token = found.group(1) or found.group(2)
        if token is None:
            continue
        canonical = canonicalize_ul94_rating(token)
        if canonical is not None:
            mentions.append((found.start(), found.end(), canonical))
    return mentions


def _find_ratings(text: str) -> list[str]:
    ratings: list[str] = []
    for _start, _end, canonical in _find_rating_mentions(text):
        if canonical not in ratings:
            ratings.append(canonical)
    return ratings


def _ratings_joined_by_or(text: str, mentions: list[tuple[int, int, str]]) -> bool:
    if len(mentions) < 2:
        return False
    for prev, curr in itertools.pairwise(mentions):
        between = text[prev[1] : curr[0]]
        if _UL94_OR_SEP_RE.fullmatch(between) is None:
            return False
    return True


def _is_ul94_at_least(text: str, mention: tuple[int, int, str]) -> bool:
    start, end, _canonical = mention
    prefix = text[max(0, start - 16) : start]
    suffix = text[end : min(len(text), end + 16)]
    return (
        _UL94_AT_LEAST_PREFIX_RE.search(prefix) is not None
        or _UL94_AT_LEAST_SUFFIX_RE.search(suffix) is not None
    )


def _find_dimensionless_quantities(
    text: str,
    consumed: list[_Span],
    properties: list[_Prop],
) -> list[_Qty]:
    """Capture unitless comparator+number pairs for dimensionless properties."""

    if not any(p.kind == "dielectric" for p in properties):
        return []
    found_qty: list[_Qty] = []
    occupied = list(consumed)
    for pattern, op in _COMP_PATTERNS:
        for found in pattern.finditer(text):
            tail = text[found.end() : found.end() + 32]
            num_match = re.match(
                r"(\s*)((?:\d+(?:\.\d+)?(?:\s*[×xX*·⋅]\s*10(?:\^(?:\{[+\-−]?\d+\}|[+\-−]?\d+)|[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)|[eE][+\-−]?\d+)?)"
                r"|10(?:\^(?:\{[+\-−]?\d+\}|[+\-−]?\d+)|[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+))"
                r"(?![A-Za-z0-9%°℃℉ΩΩω.^⁻⁺−]|\s*(?:[×*·⋅^⁻⁺−]|[xX](?=\s*[\d{+\-−])))",
                tail,
            )
            if num_match is None:
                # Fail closed on truncated/malformed scientific or multiplicative expressions
                # near a dimensionless property (e.g. "<= 3 × 2 mm" or "<= 0.5×10^bad").
                if re.match(r"\s*(?:\d+(?:\.\d+)?\s*[×xX*·^⁻⁺−]|10\s*[\^⁻⁺])", tail):
                    near_bad = any(
                        p.kind == "dielectric"
                        and (
                            (p.end <= found.start() and found.start() - p.end <= 40)
                            or (p.start >= found.end() and p.start - found.end() <= 24)
                        )
                        for p in properties
                    )
                    if near_bad:
                        raise _Incomplete
                continue
            start = found.end() + num_match.start(2)
            end = found.end() + num_match.end(2)
            if start - found.end() > 4:
                continue
            if _covered(start, end, occupied):
                continue
            # Only bind when a dimensionless property appears nearby (same clause context).
            near_dimless = any(
                p.kind == "dielectric"
                and (
                    (p.end <= start and start - p.end <= 40)
                    or (p.start >= end and p.start - end <= 24)
                )
                for p in properties
            )
            if not near_dimless:
                continue
            found_qty.append(
                _Qty(
                    start=start,
                    end=end,
                    number_start=start,
                    number_text=num_match.group(2),
                    unit="dimensionless",
                    kind="dimensionless",
                    op=op,
                )
            )
            occupied.append(_Span(start, end))
    found_qty.sort(key=lambda item: item.start)
    return found_qty


def _safe_tokens(text: str, alias_registry: Mapping[str, Any] | None) -> list[str]:
    try:
        return extract_exact_tokens(text, alias_registry)
    except (TypeError, ValueError):
        try:
            return extract_exact_tokens(text, None)
        except (TypeError, ValueError):
            return []


def _bounded_phrase(text: str, alias: str) -> bool:
    parts = [re.escape(part) for part in alias.strip().split()]
    if not parts:
        return False
    joined = r"\s+".join(parts)
    pattern = re.compile(
        rf"(?<![A-Za-z0-9]){joined}(?![A-Za-z0-9])",
        re.IGNORECASE,
    )
    return pattern.search(text) is not None


def _accepted_brand(brand: str) -> bool:
    return brand.casefold() not in _BRAND_DENY


_QTY_UNIT_FOLLOWS_RE = re.compile(
    rf"\s*(?:(?:{_UNIT_SRC})(?![A-Za-z0-9%²³^])|(?-i:V)(?![A-Za-z0-9%²³^]|-[012])|(?-i:K)(?![A-Za-z]))",
    re.IGNORECASE,
)
_CODE_WITH_UNIT_SUFFIX_RE = re.compile(
    rf"^{_NUM_SRC}(?:{_UNIT_SRC}|(?-i:V)|(?-i:K)|kPa)$",
    re.IGNORECASE,
)


def _is_code_with_unit_noise(token: str) -> bool:
    cleaned = token.strip()
    return (
        _COMPOUND_UNIT_OR_SCI_RE.fullmatch(cleaned) is not None
        or _CODE_WITH_UNIT_SUFFIX_RE.fullmatch(cleaned) is not None
    )


def _brand_middle_spans(text: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    for found in _BRAND_MIDDLE_RE.finditer(text):
        brand, middle, code = found.group(1), found.group(2), found.group(3)
        if not _accepted_brand(brand):
            continue
        if middle.casefold() in _MIDDLE_DENY or middle.casefold() in _BRAND_DENY:
            continue
        if _is_code_with_unit_noise(code):
            continue
        if code.isdigit() and _QTY_UNIT_FOLLOWS_RE.match(text, found.end()) is not None:
            continue
        spans.append((found.start(), found.end(), " ".join(f"{brand} {middle} {code}".split())))
    return spans


def _is_unit_or_sci_noise_token(token: str) -> bool:
    return _COMPOUND_UNIT_OR_SCI_RE.fullmatch(token.strip()) is not None


def _consumed_value_spans(text: str) -> list[_Span]:
    betweens = _find_betweens(text)
    blocked = [_Span(item.start, item.end) for item in betweens]
    quantities = _find_quantities(text, blocked)
    consumed = blocked + [_Span(item.start, item.end) for item in quantities]
    properties = _find_properties(text)
    try:
        dimless = _find_dimensionless_quantities(text, consumed, properties)
    except _Incomplete:
        return consumed
    if dimless:
        consumed = consumed + [_Span(item.start, item.end) for item in dimless]
    return consumed


def _brand_spans(text: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    for found in _BRAND_RE.finditer(text):
        brand, code = found.group(1), found.group(2)
        if not _accepted_brand(brand):
            continue
        if len(code) < 4 or not any(char.isdigit() for char in code):
            continue
        if code.upper() in _NOT_GRADE_TOKENS:
            continue
        if _is_code_with_unit_noise(code):
            continue
        end = found.end()
        surface = " ".join(f"{brand} {code}".split())
        tail = _GRADE_COLOR_SUFFIX_TAIL_RE.match(text, end)
        if tail is not None:
            suffix = tail.group(1)
            if (
                suffix.upper() not in _NOT_GRADE_TOKENS
                and not _is_code_with_unit_noise(suffix)
                and _QTY_UNIT_FOLLOWS_RE.match(text, tail.end()) is None
            ):
                end = tail.end()
                surface = f"{surface} {suffix}"
        spans.append((found.start(), end, surface))
    return spans


def _brand_num3_spans(text: str) -> list[tuple[int, int, str]]:
    spans: list[tuple[int, int, str]] = []
    for found in _BRAND_NUM3_RE.finditer(text):
        brand, code = found.group(1), found.group(2)
        if not _accepted_brand(brand):
            continue
        if _QTY_UNIT_FOLLOWS_RE.match(text, found.end()) is not None:
            continue
        spans.append((found.start(), found.end(), f"{brand} {code}"))
    return spans


def _alias_surface(canonicals: Any) -> str | None:
    values = [canonicals] if isinstance(canonicals, str) else canonicals
    for canonical in values:
        if isinstance(canonical, str) and canonical.strip():
            cleaned = canonical.replace("®", " ").replace("™", " ").replace("©", " ")
            return " ".join(cleaned.split())
    return None


def _alias_spans(
    text: str,
    alias_registry: Mapping[str, Any] | None,
    *,
    caller_scope_filter: str | None = None,
) -> list[tuple[int, int, str]]:
    if not alias_registry:
        return []
    try:
        items = list(alias_registry.items())
    except (TypeError, ValueError):
        return []
    scope_code = _project_scope_code(caller_scope_filter)
    scope_code_cf = scope_code.casefold() if scope_code else None
    spans: list[tuple[int, int, str]] = []
    for alias, canonicals in items:
        if not isinstance(alias, str) or not alias.strip():
            continue
        try:
            surface = _alias_surface(canonicals)
        except TypeError:
            continue
        if not surface or not _bounded_phrase(text, alias):
            continue
        if scope_code_cf is not None and (
            alias.strip().casefold() == scope_code_cf or surface.casefold() == scope_code_cf
        ):
            continue
        parts = [re.escape(part) for part in alias.strip().split()]
        if not parts:
            continue
        joined = r"\s+".join(parts)
        pattern = re.compile(
            rf"(?<![A-Za-z0-9]){joined}(?![A-Za-z0-9])",
            re.IGNORECASE,
        )
        for found in pattern.finditer(text):
            if (
                _PROJECT_CONTEXT_PREFIX_RE.search(
                    text[max(0, found.start() - 16) : found.start()]
                )
                is not None
            ):
                continue
            spans.append((found.start(), found.end(), surface))
    return spans


def _grade_token_spans(
    text: str,
    alias_registry: Mapping[str, Any] | None,
    *,
    exclude_spans: Sequence[_Span] = (),
    caller_scope_filter: str | None = None,
) -> list[tuple[int, int, str]]:
    standards = [_Span(item.start, item.end) for item in _find_standards(text)]
    blocked = list(exclude_spans) + standards
    scope_code = _project_scope_code(caller_scope_filter)
    scope_code_cf = scope_code.casefold() if scope_code else None
    spans: list[tuple[int, int, str]] = []
    for token in _safe_tokens(text, alias_registry):
        if len(token) < 4:
            continue
        if not any(char.isalpha() for char in token) or not any(char.isdigit() for char in token):
            continue
        if token.upper() in _NOT_GRADE_TOKENS:
            continue
        if scope_code_cf is not None and token.casefold() == scope_code_cf:
            continue
        if _is_code_with_unit_noise(token):
            continue
        if _UNSUPPORTED_FAMILY_RE.fullmatch(token.strip()):
            continue
        occurrences = list(re.finditer(re.escape(token), text, re.IGNORECASE))
        free = [
            found
            for found in occurrences
            if not _covered(found.start(), found.end(), blocked)
            and _PROJECT_CONTEXT_PREFIX_RE.search(
                text[max(0, found.start() - 16) : found.start()]
            )
            is None
            and not (
                _GRADE_SUFFIX_TOKEN_RE.fullmatch(token) is not None
                and _QTY_UNIT_FOLLOWS_RE.match(text, found.end()) is not None
            )
        ]
        if occurrences and not free:
            continue
        for found in free:
            spans.append((found.start(), found.end(), token))
    return spans


def _find_grade_spans_raw(
    text: str,
    alias_registry: Mapping[str, Any] | None,
    *,
    exclude_spans: Sequence[_Span] = (),
    caller_scope_filter: str | None = None,
) -> list[tuple[int, int, str]]:
    """Distinct grade mention spans in left-to-right order, longest span first.

    Registered ``alias_registry`` spans break length ties over heuristic regexes
    so full multi-word registered grades stay intact and are never fragmented.
    """

    standards = [_Span(item.start, item.end) for item in _find_standards(text)]
    blocked = list(exclude_spans) + standards
    ranked: list[tuple[int, int, int, str]] = []
    for start, end, surface in _alias_spans(
        text, alias_registry, caller_scope_filter=caller_scope_filter
    ):
        if blocked and _covered(start, end, blocked):
            continue
        ranked.append((start, end, 0, surface))
    for start, end, surface in (
        *_brand_middle_spans(text),
        *_brand_spans(text),
        *_brand_num3_spans(text),
        *_grade_token_spans(
            text,
            alias_registry,
            exclude_spans=exclude_spans,
            caller_scope_filter=caller_scope_filter,
        ),
    ):
        if blocked and _covered(start, end, blocked):
            continue
        ranked.append((start, end, 1, surface))
    ranked.sort(key=lambda item: (-(item[1] - item[0]), item[2], item[0]))
    taken: list[_Span] = []
    chosen: list[tuple[int, int, str]] = []
    for start, end, _prio, surface in ranked:
        if _covered(start, end, taken):
            continue
        taken.append(_Span(start, end))
        chosen.append((start, end, surface))
    chosen.sort(key=lambda item: item[0])
    return chosen


def _find_grades(
    text: str,
    alias_registry: Mapping[str, Any] | None,
    *,
    exclude_spans: Sequence[_Span] = (),
    caller_scope_filter: str | None = None,
) -> list[str]:
    """Distinct grade mentions in left-to-right order, longest span first."""

    grades: list[str] = []
    seen: set[str] = set()
    for _start, _end, surface in _find_grade_spans_raw(
        text,
        alias_registry,
        exclude_spans=exclude_spans,
        caller_scope_filter=caller_scope_filter,
    ):
        key = str(surface).casefold()
        if not key or key in seen:
            continue
        seen.add(key)
        grades.append(str(surface))
    return grades


def _find_grade(
    text: str,
    alias_registry: Mapping[str, Any] | None,
    *,
    exclude_spans: Sequence[_Span] = (),
) -> str | None:
    grades = _find_grades(text, alias_registry, exclude_spans=exclude_spans)
    return grades[0] if grades else None


def _condition_state(text: str) -> str | None:
    dry = _DRY_RE.search(text) is not None
    wet = _WET_RE.search(text) is not None
    if dry and wet:
        raise _Incomplete
    if dry:
        return "dry"
    if wet:
        return "conditioned"
    return None


_LOAD_KG_RE = re.compile(
    r"(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(?:kg(?!(?:\s*/\s*[A-Za-z0-9]+|\s*[\-·⋅*×]\s*(?:cm\d*|m\d*|mm\d*|s|min|h|N)\b|f\b)|[A-Za-z0-9%²³^])|千克|公斤)",
    re.IGNORECASE,
)
_DIRECTION_SPECS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?<![A-Za-z0-9])(?:cross[\s-]?flow(?:\s+direction)?|transverse(?:\s+direction)?|perpendicular(?:\s+to\s+flow)?|TD)(?![A-Za-z0-9])"
            r"|垂直(?:于)?流动(?:方向)?|垂直方向(?!燃烧|试样|样品|放置)|横向(?!对比|比较)|垂直(?!燃烧|阻燃|火焰|试验|ul|样品|试样|放置|方向(?:燃烧|试样|样品|放置))",
            re.IGNORECASE,
        ),
        "TD",
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9])(?:machine\s+direction|flow\s+direction|parallel(?:\s+to\s+flow)?|longitudinal(?:\s+direction)?|MD)(?![A-Za-z0-9])"
            r"|(?<![A-Za-z0-9])(?<!melt\s)flow(?![A-Za-z0-9]|\s+(?:rate|index|value|behavior|curve|front|path|test|melt|property|properties))"
            r"|平行(?:于)?流动(?:方向)?|流动方向|平行方向|纵向(?!对比|比较|研究)|平行(?!样|试验|实验|测定|测试|对比|比较|组|双样)",
            re.IGNORECASE,
        ),
        "MD",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9])isotropic(?![A-Za-z0-9])|各向同性", re.IGNORECASE),
        "ISO",
    ),
    (
        re.compile(r"(?<![A-Za-z0-9])in[\s\-_]*plane(?![A-Za-z0-9])|面内|平面内", re.IGNORECASE),
        "IN_PLANE",
    ),
    (
        re.compile(
            r"(?<![A-Za-z0-9])(?:through|out[\s\-_]*of)[\s\-_]*plane(?![A-Za-z0-9])|贯穿(?:平面)?|面外|厚度方向",
            re.IGNORECASE,
        ),
        "THROUGH_PLANE",
    ),
)


def _find_load_kg_conditions(text: str, consumed: list[_Span]) -> list[tuple[int, int, float]]:
    found_loads: list[tuple[int, int, float]] = []
    for match in _LOAD_KG_RE.finditer(text):
        if _covered(match.start(), match.end(), consumed):
            continue
        op = _comparator_before(text, match.start(1))
        if op not in (None, "eq"):
            continue
        try:
            val = float(match.group(1))
        except (ValueError, OverflowError):
            continue
        if not math.isfinite(val) or val <= 0:
            continue
        found_loads.append((match.start(), match.end(), val))
    return found_loads


def _find_direction_conditions(text: str, consumed: list[_Span]) -> list[tuple[int, int, str]]:
    matches: list[tuple[int, int, str]] = []
    for pattern, canonical in _DIRECTION_SPECS:
        for match in pattern.finditer(text):
            if _covered(match.start(), match.end(), consumed):
                continue
            matches.append((match.start(), match.end(), canonical))
    return _greedy_spans(matches)


def _assign_extended_conditions(
    text: str,
    clauses: list[tuple[int, int]],
    properties: list[_Prop],
    consumed: list[_Span],
) -> None:
    """Attach optional 009 conditions ``condition_load_kg`` and ``condition_direction``."""

    load_kgs = _find_load_kg_conditions(text, consumed)
    directions = _find_direction_conditions(text, consumed)
    if not load_kgs and not directions:
        return

    def _assign_one(
        items: list[tuple[int, int, Any]],
        attr: str,
        preferred_names: frozenset[str],
        allowed_names: frozenset[str],
    ) -> None:
        if not items:
            return
        for start, _end, value in items:
            c_idx = _clause_index(start, clauses)
            targets: list[_Prop] = []
            if c_idx is not None:
                c_start, c_end = clauses[c_idx]
                local_props = [
                    p
                    for p in properties
                    if c_start <= p.start < c_end and p.name in allowed_names
                ]
                pref_local = [p for p in local_props if p.name in preferred_names]
                targets = pref_local or local_props
            if not targets:
                pref_global = [p for p in properties if p.name in preferred_names]
                targets = pref_global
            if not targets:
                allowed_global = [p for p in properties if p.name in allowed_names]
                if len(allowed_global) == 1:
                    targets = allowed_global
            for prop in targets:
                existing = getattr(prop, attr)
                if existing is not None:
                    if isinstance(value, float) and abs(float(existing) - value) > 1e-6:
                        raise _Incomplete
                    if not isinstance(value, float) and existing != value:
                        raise _Incomplete
                setattr(prop, attr, value)

    _load_kg_props = frozenset({"melt_flow_rate", "melt_volume_rate"})
    _direction_props = frozenset(
        {
            "mold_shrinkage",
            "thermal_conductivity",
            "tensile_strength",
            "tensile_modulus",
            "elongation_at_break",
            "flexural_strength",
            "flexural_modulus",
            "flexural_strain",
            "compressive_strength",
            "notched_impact_kj_m2",
            "notched_impact_j_m",
            "unnotched_impact_kj_m2",
            "unnotched_impact_j_m",
            "cte",
        }
    )
    _assign_one(load_kgs, "load_kg", _load_kg_props, _load_kg_props)
    _assign_one(
        directions,
        "direction",
        frozenset({"mold_shrinkage", "thermal_conductivity"}),
        _direction_props,
    )


def _assign_condition_states(
    text: str,
    clauses: list[tuple[int, int]],
    properties: list[_Prop],
    valued: list[_Prop],
) -> None:
    """Apply one global state, or one state per clause when both appear.

    A lookup that names dry and conditioned together keeps ``condition_state``
    unset so the gate returns both buckets. A single clause that mixes both
    states with a numeric constraint stays fail-closed.
    """

    dry = _DRY_RE.search(text) is not None
    wet = _WET_RE.search(text) is not None
    if dry and wet:
        if not valued:
            return
        for start, end in clauses:
            clause = text[start:end]
            local_dry = _DRY_RE.search(clause) is not None
            local_wet = _WET_RE.search(clause) is not None
            local_props = [prop for prop in properties if start <= prop.start < end]
            if local_dry and local_wet and any(prop.valued for prop in local_props):
                raise _Incomplete
            if local_dry and not local_wet:
                state: str | None = "dry"
            elif local_wet and not local_dry:
                state = "conditioned"
            else:
                state = None
            for prop in local_props:
                prop.condition_state = state
        return
    state = _condition_state(text)
    if state is None:
        return
    for prop in properties:
        prop.condition_state = state


def _split_clauses(text: str, protected: list[_Span]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    separators = [
        found
        for found in _CLAUSE_SPLIT.finditer(text)
        if not _covered(found.start(), found.end(), protected)
    ]
    cursor = 0
    for found in separators:
        ranges.append((cursor, found.start()))
        cursor = found.end()
    ranges.append((cursor, len(text)))
    return [(start, end) for start, end in ranges if text[start:end].strip()]


def _parse_finite_number(number_text: str) -> float:
    try:
        value = parse_value_expression(number_text).raw_lower
    except (InvalidIntervalError, ValueError, OverflowError) as exc:
        raise _Incomplete from exc
    if value is None or not math.isfinite(value):
        raise _Incomplete
    return float(value)


def _si_value(property_name: str, number_text: str, unit: str, *, allow_bounds: bool) -> float:
    clean_unit = unit.replace("Ω", "Ω")
    try:
        result = normalize_property_value(property_name, number_text, clean_unit)
    except (UnsupportedUnitError, InvalidIntervalError, ValueError, OverflowError) as exc:
        raise _Incomplete from exc
    if result.si_lower is None or not math.isfinite(result.si_lower):
        raise _Incomplete
    if result.ok:
        return float(result.si_lower)
    if allow_bounds and result.failure_code == "out_of_physical_bounds":
        return float(result.si_lower)
    raise _Incomplete


def _compatible(prop: _Prop, kind: str) -> bool:
    return kind in _KIND_QTYS.get(prop.kind, frozenset())


def _nearest(prop: _Prop, quantities: list[_Qty]) -> _Qty:
    return min(quantities, key=lambda item: abs(item.start - prop.end))


def _assign_between(props: list[_Prop], span: _Between) -> _Prop:
    candidates: list[tuple[int, _Prop]] = []
    for prop in props:
        if not _compatible(prop, span.kind):
            continue
        if prop.end <= span.start:
            distance = span.start - prop.end
        elif prop.start >= span.end:
            distance = prop.start - span.end
        else:
            distance = 0
        if distance <= 60:
            candidates.append((distance, prop))
    if not candidates:
        raise _Incomplete
    best = min(distance for distance, _prop in candidates)
    nearest = [prop for distance, prop in candidates if distance == best]
    if len({prop.name for prop in nearest}) > 1:
        raise _Incomplete
    return nearest[0]


def _resolve_name(prop: _Prop, kind: str | None) -> str:
    if prop.name == "unnotched_impact":
        if kind == "impact_j":
            return "unnotched_impact_j_m"
        return "unnotched_impact_kj_m2"
    if prop.name != "impact":
        return prop.name
    if kind == "impact_j":
        return "notched_impact_j_m"
    return "notched_impact_kj_m2"


def _assign_numeric(props: list[_Prop], quantities: list[_Qty]) -> list[_Qty]:
    leftovers: list[_Qty] = []
    used: set[int] = set()
    by_kind: dict[str, list[_Prop]] = {}
    for prop in props:
        by_kind.setdefault(prop.kind, []).append(prop)
    seen_kinds = set(by_kind)
    for qty in quantities:
        if qty.kind in {"length", "freq"}:
            continue
        if any(qty.kind in _KIND_QTYS.get(kind, frozenset()) for kind in by_kind):
            continue
        owner = next((kind for kind, names in _KIND_QTYS.items() if qty.kind in names), None)
        if owner is not None:
            seen_kinds.add(owner)
    for kind in seen_kinds:
        kind_props = [prop for prop in props if prop.kind == kind]
        kind_qtys = [qty for qty in quantities if qty.kind in _KIND_QTYS.get(kind, frozenset())]
        ops = [qty for qty in kind_qtys if qty.op is not None]
        if not kind_props:
            if ops:
                raise _Incomplete
            leftovers.extend(kind_qtys)
            continue
        if len(ops) > len(kind_props):
            raise _Incomplete
        if len(kind_props) > 1 and len(kind_qtys) == 1:
            raise _Incomplete
        if len(kind_props) > 1 and len(kind_qtys) not in {0, len(kind_props)}:
            raise _Incomplete
        if len(kind_qtys) == 0:
            continue
        pairs: list[tuple[_Prop, _Qty]] = []
        if len(kind_props) == 1:
            prop = kind_props[0]
            if len(ops) == 1:
                chosen = ops[0]
            elif len(ops) == 0:
                chosen = _nearest(prop, kind_qtys)
            else:
                raise _Incomplete
            pairs.append((prop, chosen))
        else:
            pool = list(kind_qtys)
            for prop in kind_props:
                chosen = _nearest(prop, pool)
                pool.remove(chosen)
                pairs.append((prop, chosen))
        for prop, qty in pairs:
            used.add(id(qty))
            prop.comparator = qty.op or "eq"
            prop.value_si = _si_value(
                _resolve_name(prop, qty.kind),
                qty.number_text,
                qty.unit,
                allow_bounds=False,
            )
            prop.valued = True
            prop.name = _resolve_name(prop, qty.kind)
        for qty in kind_qtys:
            if id(qty) in used:
                continue
            if qty.op is not None:
                raise _Incomplete
            leftovers.append(qty)
    for qty in quantities:
        if qty.kind in {"length", "freq"}:
            leftovers.append(qty)
    return leftovers


def _one_number(values: list[float]) -> float | None:
    if not values:
        return None
    first = values[0]
    if any(abs(value - first) > 1e-6 for value in values[1:]):
        raise _Incomplete
    return first


def _is_thickness_envelope_max(
    text: str,
    clause_start: int,
    clause_end: int,
    qty: _Qty,
    *,
    has_ul94_context: bool = False,
) -> bool:
    """True for one-sided UL94/flame thickness envelopes like ``<= 1.6 mm`` or ``1.6 mm 及以下``."""

    if qty.kind != "length":
        return False
    clause = text[clause_start:clause_end]
    if _LENGTH_CONFLICT_CUE_RE.search(clause) is not None:
        return False
    local = text[max(clause_start, qty.start - 18) : min(clause_end, qty.end + 18)]
    prefix = text[max(clause_start, qty.number_start - 16) : qty.number_start]
    suffix = text[qty.end : min(clause_end, qty.end + 14)]
    if _ORPHAN_COND_NEG_PREFIX_RE.search(prefix) is not None and qty.op != "lte":
        # Allow <= / ≤ / 不超过 / 至多 / at most specifically!
        return False
    if qty.op == "lte":
        return (
            _THICKNESS_COND_CUE_RE.search(local) is not None
            and (
                has_ul94_context
                or _UL_RE.search(clause) is not None
                or _FLAME_RE.search(clause) is not None
            )
        )
    if qty.op in (None, "eq") and _THICKNESS_ENVELOPE_SUFFIX_RE.search(suffix) is not None:
        return (
            has_ul94_context
            or _THICKNESS_COND_CUE_RE.search(local) is not None
            or _UL_RE.search(clause) is not None
            or _FLAME_RE.search(clause) is not None
        )
    return False


def _is_valid_orphan_condition(
    text: str,
    clause_start: int,
    clause_end: int,
    qty: _Qty,
    *,
    has_ul94_context: bool = False,
) -> bool:
    if qty.kind == "length" and _is_thickness_envelope_max(
        text, clause_start, clause_end, qty, has_ul94_context=has_ul94_context
    ):
        return True
    if qty.op not in (None, "eq"):
        return False
    prefix = text[max(clause_start, qty.number_start - 12) : qty.number_start]
    if _ORPHAN_COND_NEG_PREFIX_RE.search(prefix) is not None:
        return False
    suffix = text[qty.end : min(clause_end, qty.end + 10)]
    if _ORPHAN_COND_BAD_SUFFIX_RE.search(suffix) is not None:
        return False
    if qty.kind == "length":
        clause = text[clause_start:clause_end]
        if _LENGTH_CONFLICT_CUE_RE.search(clause) is not None:
            return False
        local = text[max(clause_start, qty.start - 16) : min(clause_end, qty.end + 16)]
        return _THICKNESS_COND_CUE_RE.search(local) is not None
    if qty.kind == "freq":
        clause = text[clause_start:clause_end]
        if _FREQ_CONFLICT_CUE_RE.search(clause) is not None:
            return False
        local = text[max(clause_start, qty.start - 16) : min(clause_end, qty.end + 16)]
        return (
            _FREQ_COND_CUE_RE.search(local) is not None
            or _FREQ_COND_PREFIX_CUE_RE.search(prefix) is not None
        )
    if qty.kind == "temp":
        clause = text[clause_start:clause_end]
        if _TEMP_PROCESS_VERB_RE.search(clause) is not None:
            return False
        return _TEMP_COND_CUE_RE.search(prefix) is not None
    if qty.kind == "stress":
        return _LOAD_COND_CUE_RE.search(prefix) is not None
    return False


def _select_orphan_targets(
    orphan_idx: int,
    qty_kind: str,
    clause_props: list[list[_Prop]],
) -> list[_Prop] | None:
    preferred = _ORPHAN_PREFERRED_PROPS.get(qty_kind)
    if preferred is not None:
        for prev_idx in range(orphan_idx - 1, -1, -1):
            matches = [
                prop
                for prop in clause_props[prev_idx]
                if prop.name in preferred or _resolve_name(prop, None) in preferred
            ]
            if matches:
                return matches
    for prev_idx in range(orphan_idx - 1, -1, -1):
        if clause_props[prev_idx]:
            return clause_props[prev_idx]
    if preferred is not None:
        for next_idx in range(orphan_idx + 1, len(clause_props)):
            matches = [
                prop
                for prop in clause_props[next_idx]
                if prop.name in preferred or _resolve_name(prop, None) in preferred
            ]
            if matches:
                return matches
    for next_idx in range(orphan_idx + 1, len(clause_props)):
        if clause_props[next_idx]:
            return clause_props[next_idx]
    return None


def _apply_leftovers(
    props: list[_Prop],
    leftovers: list[_Qty],
    *,
    envelope_max_thickness: bool = False,
) -> None:
    loads: list[float] = []
    temps: list[float] = []
    thick: list[float] = []
    freqs: list[float] = []
    for qty in leftovers:
        if qty.kind == "stress":
            loads.append(
                _si_value("tensile_strength", qty.number_text, qty.unit, allow_bounds=True)
            )
        elif qty.kind == "temp":
            temps.append(
                _si_value(
                    "glass_transition_temp",
                    qty.number_text,
                    qty.unit,
                    allow_bounds=True,
                )
            )
        elif qty.kind == "length":
            thick.append(_parse_finite_number(qty.number_text))
        elif qty.kind == "freq":
            scale = _FREQ_SCALE[_unit_key(qty.unit)]
            freq_val = _parse_finite_number(qty.number_text) * scale
            if not math.isfinite(freq_val) or freq_val < 0 or freq_val > 1e30:
                raise _Incomplete
            freqs.append(freq_val)
        elif qty.op is not None:
            raise _Incomplete
        else:
            raise _Incomplete
    load = _one_number(loads)
    temp = _one_number(temps)
    thickness = _one_number(thick)
    frequency = _one_number(freqs)
    for prop in props:
        if load is not None:
            if prop.load_mpa is not None and abs(prop.load_mpa - load) > 1e-6:
                raise _Incomplete
            prop.load_mpa = load
        if temp is not None:
            if prop.temp_c is not None and abs(prop.temp_c - temp) > 1e-6:
                raise _Incomplete
            prop.temp_c = temp
        if thickness is not None:
            if prop.thickness_mm is not None and abs(prop.thickness_mm - thickness) > 1e-6:
                raise _Incomplete
            prop.thickness_mm = thickness
            if envelope_max_thickness and prop.name == "ul94_rating":
                prop.thickness_envelope_max = True
        if frequency is not None:
            if prop.frequency_hz is not None and abs(prop.frequency_hz - frequency) > 1e-6:
                raise _Incomplete
            prop.frequency_hz = frequency


def _bare_number(text: str, consumed: list[_Span]) -> bool:
    for pattern, _op in _COMP_PATTERNS:
        for found in pattern.finditer(text):
            tail = text[found.end() : found.end() + 8]
            number = re.match(r"\s*(\d+(?:\.\d+)?)", tail)
            if number is None:
                continue
            start = found.end() + number.start(1)
            end = found.end() + number.end(1)
            if start - found.end() > 4:
                continue
            if _covered(start, end, consumed):
                continue
            return True
    return False


def _standard_compatible(prop: _Prop, standard: _Standard) -> bool:
    family = standard.family
    if family is None:
        return True
    allowed = _STANDARD_PROPERTY_ALLOWLIST.get(family)
    if allowed is None:
        return True
    resolved = _resolve_name(prop, None)
    return resolved in allowed or prop.name in allowed


def _standard_edge_distance(prop: _Prop, standard: _Standard) -> tuple[int, int, int]:
    """Span-edge distance, breaking ties in favor of a preceding standard."""

    if standard.start >= prop.end:
        return (standard.start - prop.end, 1, standard.start)
    if prop.start >= standard.end:
        return (prop.start - standard.end, 0, standard.start)
    return (0, 0, standard.start)


def _clause_index(pos: int, clauses: list[tuple[int, int]]) -> int | None:
    for idx, (c_start, c_end) in enumerate(clauses):
        if c_start <= pos < c_end:
            return idx
    return None


def _nearest_standard(
    prop: _Prop,
    standards: list[_Standard],
    *,
    clauses: list[tuple[int, int]] | None = None,
    properties: list[_Prop] | None = None,
) -> _Standard | None:
    compatible = [item for item in standards if _standard_compatible(prop, item)]
    if not compatible:
        return None
    if clauses:
        prop_clause = _clause_index(prop.start, clauses)
        if prop_clause is not None:
            same_clause = [
                item for item in compatible if _clause_index(item.start, clauses) == prop_clause
            ]
            if same_clause:
                return min(same_clause, key=lambda item: _standard_edge_distance(prop, item))
            if len(clauses) > 1 and properties is not None:
                unowned: list[_Standard] = []
                for item in compatible:
                    std_clause = _clause_index(item.start, clauses)
                    if std_clause is None or std_clause == prop_clause:
                        unowned.append(item)
                        continue
                    clause_owns = any(
                        _clause_index(other.start, clauses) == std_clause
                        and _standard_compatible(other, item)
                        for other in properties
                    )
                    if not clause_owns:
                        unowned.append(item)
                compatible = unowned
                if not compatible:
                    return None
    if len(compatible) == 1:
        return compatible[0]
    return min(compatible, key=lambda item: _standard_edge_distance(prop, item))


def _normalize_canonical_value(value: Any) -> Any:
    if isinstance(value, float):
        return 0.0 if value == 0.0 else value
    if isinstance(value, dict):
        return {k: _normalize_canonical_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_normalize_canonical_value(item) for item in value]
    return value


def _dedupe_predicates(predicates: list[PropertyPredicate]) -> list[PropertyPredicate]:
    deduped: list[PropertyPredicate] = []
    seen: set[str] = set()
    for pred in predicates:
        normalized = _normalize_canonical_value(pred.model_dump(mode="json"))
        key = json.dumps(normalized, sort_keys=True, ensure_ascii=False)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(pred)
    return deduped


def _parse_cn_int(raw: str) -> int | None:
    if raw in _CN_INT_MAP:
        return _CN_INT_MAP[raw]
    if "十" in raw:
        parts = raw.split("十", 1)
        tens_str, ones_str = parts[0], parts[1]
        tens = 1 if tens_str == "" else _CN_INT_MAP.get(tens_str)
        ones = 0 if ones_str == "" else _CN_INT_MAP.get(ones_str)
        if tens is None or ones is None or not (1 <= tens <= 9) or not (0 <= ones <= 9):
            return None
        return tens * 10 + ones
    return None


def _extract_top_n(text: str) -> int | None:
    match = _TOP_N_RE.search(text)
    if match is None:
        return None
    raw = (match.group(1) or match.group(2) or "").strip()
    if not raw:
        return None
    if raw.isdigit():
        val = int(raw)
        return val if val >= 1 else None
    val = _parse_cn_int(raw)
    return val if val is not None and val >= 1 else None


def _is_top_n_ranking_query(text: str) -> bool:
    prepared = _prepare(text)
    if _GRADE_SELECTION_NOUN_RE.search(prepared) is None:
        return False
    has_top_n = _TOP_N_RE.search(prepared) is not None
    has_superlative = (
        _SUPERLATIVE_DESC_RE.search(prepared) is not None
        or _SUPERLATIVE_ASC_RE.search(prepared) is not None
    )
    if not (has_top_n or has_superlative):
        return False
    if not has_top_n and not _screening(prepared) and _has_mechanism(prepared):
        return False
    return bool(_find_properties(prepared))


def _is_pareto_ranking_query(text: str) -> bool:
    prepared = _prepare(text)
    if _GRADE_SELECTION_NOUN_RE.search(prepared) is None:
        return False
    if _PARETO_CUE_RE.search(prepared) is None:
        return False
    props = _find_properties(prepared)
    return len({p.name for p in props}) >= 2


def _extract_sort_spec(
    text: str,
    selected: list[_Prop],
) -> tuple[str | None, Literal["asc", "desc"]]:
    if not selected:
        return None, "desc"
    has_asc = _SUPERLATIVE_ASC_RE.search(text) is not None
    has_desc = _SUPERLATIVE_DESC_RE.search(text) is not None
    sort_direction: Literal["asc", "desc"] = "asc" if (has_asc and not has_desc) else "desc"
    if len(selected) == 1:
        return _resolve_name(selected[0], None), sort_direction
    # Prefer property immediately after English "sorted by"/"by".
    for by_match in _SORT_BY_EN_RE.finditer(text):
        after = [p for p in selected if p.start >= by_match.end()]
        if after:
            nearest = min(after, key=lambda p: p.start - by_match.end())
            return _resolve_name(nearest, None), sort_direction
    # Prefer property immediately before Chinese superlative cue.
    sup_re = _SUPERLATIVE_ASC_RE if sort_direction == "asc" else _SUPERLATIVE_DESC_RE
    sup_match = sup_re.search(text)
    if sup_match is not None:
        before = [p for p in selected if p.end <= sup_match.start()]
        if before:
            nearest = max(before, key=lambda p: p.end)
            return _resolve_name(nearest, None), sort_direction
    return _resolve_name(selected[0], None), sort_direction


def _screening(text: str) -> bool:
    return _SCREEN_CN.search(text) is not None or _SCREEN_EN.search(text) is not None


def _is_strict_property_disjunction(
    text: str,
    *,
    quantities: list[_Qty],
    betweens: list[_Between],
    found_grades: list[str],
    grade_spans: list[_Span],
    standards: list[_Standard],
    selected: list[_Prop],
    predicates: list[PropertyPredicate],
    rating_mentions: list[tuple[int, int, str]],
    is_top_n: bool,
    is_pareto: bool,
) -> bool:
    """True only when ALL 6 strict guards for single-grade property OR lookup pass."""

    # Guard 1: no comparator / rating constraint anywhere.
    if _DISJUNCTION_COMPARATOR_RE.search(text) is not None:
        return False
    if any(prop.comparator is not None for prop in selected):
        return False
    if rating_mentions:
        return False
    protected = list(grade_spans) + [_Span(s.start, s.end) for s in standards]
    # Guard 2: no numeric quantity or stray digit outside grade/standard spans.
    if quantities:
        return False
    if any(ch.isdigit() and not _covered(idx, idx + 1, protected) for idx, ch in enumerate(text)):
        return False
    # Guard 3: no interval/range constraint.
    if betweens:
        return False
    # Guard 4: exactly one concrete target grade.
    if len(found_grades) != 1:
        return False
    # Guard 5: no screening / ranking trigger wording.
    if (
        _screening(text)
        or _DISJUNCTION_SCREEN_RE.search(text) is not None
        or is_top_n
        or is_pareto
    ):
        return False
    # Guard 6: no mixed AND conjunctions, and every side of OR maps to a valid property.
    if any(
        not _covered(m.start(), m.end(), protected)
        for m in _DISJUNCTION_AND_RE.finditer(text)
    ):
        return False
    or_matches = [
        m
        for m in _DISJUNCTION_OR_RE.finditer(text)
        if not _covered(m.start(), m.end(), protected)
    ]
    if not or_matches:
        return False
    if len(selected) < 2 or len(predicates) < 2:
        return False
    or_segments: list[tuple[int, int]] = []
    cursor = 0
    for m in or_matches:
        or_segments.append((cursor, m.start()))
        cursor = m.end()
    or_segments.append((cursor, len(text)))
    if len(or_segments) < 2:
        return False
    for seg_start, seg_end in or_segments:
        if not any(seg_start <= prop.start and prop.end <= seg_end for prop in selected):
            return False
    return True


def _parse_deterministic(
    query_text: str,
    *,
    caller_scope_filter: str,
    allow_cross_doc_join: bool,
    min_trust_level: TrustLevel | None,
    alias_registry: Mapping[str, Any] | None,
) -> MultiPropertyFilterQuery:
    text = _prepare(query_text)
    betweens = _find_betweens(text)
    blocked = [_Span(item.start, item.end) for item in betweens]
    properties = _find_properties(text)
    quantities = _find_quantities(text, blocked)
    consumed = blocked + [_Span(item.start, item.end) for item in quantities]
    properties = [
        prop
        for prop in properties
        if not any(span.start <= prop.start and prop.end <= span.end for span in consumed)
    ]
    dimless_quantities = _find_dimensionless_quantities(text, consumed, properties)
    if dimless_quantities:
        quantities = sorted(quantities + dimless_quantities, key=lambda item: item.start)
        consumed = blocked + [_Span(item.start, item.end) for item in quantities]
    if _bare_number(text, consumed):
        raise _Incomplete
    families = _find_families(text)
    unique_families = list(dict.fromkeys(families))
    if len(unique_families) > 1:
        family: str | None = None
        polymer_families: list[str] | None = unique_families
    elif len(unique_families) == 1:
        family = unique_families[0]
        polymer_families = None
    else:
        family = None
        polymer_families = None
    grade_spans_raw = _find_grade_spans_raw(
        text,
        alias_registry,
        exclude_spans=consumed,
        caller_scope_filter=caller_scope_filter,
    )
    found_grades: list[str] = []
    _seen_grades: set[str] = set()
    for _gs, _ge, _gsurface in grade_spans_raw:
        _gkey = str(_gsurface).casefold()
        if not _gkey or _gkey in _seen_grades:
            continue
        _seen_grades.add(_gkey)
        found_grades.append(str(_gsurface))
    grade_spans = [_Span(gs, ge) for gs, ge, _gsurface in grade_spans_raw]
    if len(found_grades) >= 2:
        grade: str | None = None
        grades: list[str] | None = found_grades
    elif len(found_grades) == 1:
        grade = found_grades[0]
        grades = None
    else:
        grade = None
        grades = None
    rating_mentions = _find_rating_mentions(text)
    ratings = _find_ratings(text)
    rating_or_mode = False
    rating_at_least = False
    rating_values: list[str] | None = None
    if len(ratings) > 1:
        if _ratings_joined_by_or(text, rating_mentions):
            rating_or_mode = True
            rating_at_least = any(_is_ul94_at_least(text, m) for m in rating_mentions)
            if rating_at_least:
                expanded_or: list[str] = []
                for r_tok in ratings:
                    for exp_tok in ul94_min_rating_set(r_tok):
                        if exp_tok not in expanded_or:
                            expanded_or.append(exp_tok)
                rating_values = expanded_or
            else:
                rating_values = ratings
            rating: str | None = None
        else:
            raise _Incomplete
    elif len(ratings) == 1:
        rating = ratings[0]
        rating_at_least = any(_is_ul94_at_least(text, m) for m in rating_mentions)
    else:
        rating = None
    standards = _find_standards(text)
    has_ul94_ctx = any(p.name == "ul94_rating" for p in properties) or bool(rating_mentions)
    protected = blocked
    clauses = _split_clauses(text, protected)
    clause_props: list[list[_Prop]] = []
    orphan_conditions: list[tuple[int, int, int, list[_Qty]]] = []
    for idx, (start, end) in enumerate(clauses):
        local_props = [prop for prop in properties if start <= prop.start < end]
        local_qtys = [qty for qty in quantities if start <= qty.start < end]
        local_between = [span for span in betweens if start <= span.start < end]
        clause_props.append(local_props)
        if not local_props and not local_between and local_qtys:
            if not all(
                _is_valid_orphan_condition(
                    text, start, end, qty, has_ul94_context=has_ul94_ctx
                )
                for qty in local_qtys
            ):
                raise _Incomplete
            orphan_conditions.append((idx, start, end, local_qtys))
            continue
        taken: set[int] = set()
        for span in local_between:
            prop = _assign_between(local_props, span)
            if id(prop) in taken:
                raise _Incomplete
            taken.add(id(prop))
            name = _resolve_name(prop, span.kind)
            left = _si_value(name, span.left_text, span.unit, allow_bounds=False)
            right = _si_value(name, span.right_text, span.unit, allow_bounds=False)
            if left > right:
                left, right = right, left
            prop.name = name
            prop.comparator = "between"
            prop.value_si_min = left
            prop.value_si_max = right
            prop.valued = True
        open_props = [prop for prop in local_props if id(prop) not in taken]
        leftovers = _assign_numeric(open_props, local_qtys)
        if rating is not None or rating_or_mode:
            for prop in local_props:
                if prop.name == "ul94_rating":
                    if rating_or_mode and rating_values is not None:
                        prop.enum_values = list(rating_values)
                    else:
                        prop.enum_value = rating
                        prop.ul94_at_least = rating_at_least
                    prop.valued = True
        local_env = any(
            _is_thickness_envelope_max(
                text, start, end, q, has_ul94_context=has_ul94_ctx
            )
            for q in leftovers
        )
        _apply_leftovers(local_props, leftovers, envelope_max_thickness=local_env)
    for orphan_idx, c_start, c_end, leftovers in orphan_conditions:
        for qty in leftovers:
            is_env = _is_thickness_envelope_max(
                text, c_start, c_end, qty, has_ul94_context=has_ul94_ctx
            )
            target_props = _select_orphan_targets(orphan_idx, qty.kind, clause_props)
            if not target_props:
                raise _Incomplete
            _apply_leftovers(target_props, [qty], envelope_max_thickness=is_env)
    if rating is not None or rating_or_mode:
        for prop in properties:
            if prop.name == "ul94_rating":
                if rating_or_mode and rating_values is not None:
                    prop.enum_values = list(rating_values)
                else:
                    prop.enum_value = rating
                    prop.ul94_at_least = rating_at_least
                prop.valued = True
    valued = [prop for prop in properties if prop.valued]
    _assign_condition_states(text, clauses, properties, valued)
    _assign_extended_conditions(text, clauses, properties, consumed)
    lookup = _LOOKUP_RE.search(text) is not None
    is_top_n = _is_top_n_ranking_query(text)
    is_pareto = _is_pareto_ranking_query(text)
    if valued:
        selected = [
            prop
            for prop in properties
            if prop.valued or prop.load_kg is not None or prop.direction is not None
        ]
    elif properties and (lookup or found_grades or _screening(text) or is_top_n or is_pareto):
        selected = properties
    else:
        raise _Incomplete
    predicates: list[PropertyPredicate] = []
    for prop in selected:
        standard = _nearest_standard(
            prop,
            standards,
            clauses=clauses,
            properties=properties,
        )
        kwargs: dict[str, Any] = {"property_name_std": _resolve_name(prop, None)}
        if prop.comparator == "between":
            kwargs["comparator"] = "between"
            kwargs["value_si_min"] = prop.value_si_min
            kwargs["value_si_max"] = prop.value_si_max
        elif prop.value_si is not None:
            kwargs["comparator"] = prop.comparator or "eq"
            kwargs["value_si"] = prop.value_si
        if prop.enum_values is not None:
            kwargs["enum_values_std"] = list(prop.enum_values)
        elif prop.enum_value is not None:
            kwargs["enum_value_std"] = prop.enum_value
            if prop.ul94_at_least:
                kwargs["ul94_at_least"] = True
                kwargs["enum_values_std"] = list(ul94_min_rating_set(prop.enum_value))
        if prop.condition_state is not None:
            kwargs["condition_state"] = prop.condition_state
        if prop.load_mpa is not None:
            kwargs["condition_load_mpa"] = prop.load_mpa
        if prop.load_kg is not None:
            kwargs["condition_load_kg"] = prop.load_kg
        if prop.direction is not None:
            kwargs["condition_direction"] = prop.direction
        if prop.temp_c is not None:
            kwargs["condition_temp_c"] = prop.temp_c
        if prop.thickness_mm is not None:
            kwargs["condition_thickness_mm"] = prop.thickness_mm
            if prop.thickness_envelope_max:
                kwargs["thickness_envelope_max"] = True
        if prop.frequency_hz is not None:
            kwargs["condition_frequency_hz"] = prop.frequency_hz
        if standard is not None and standard.family is not None:
            # Filter the normalized family (UL94 and "UL 94" are both "UL 94").
            # The query surface is not the citation stored on the fact row.
            kwargs["test_standard_family"] = standard.family
            if standard.specimen_code is not None:
                kwargs["specimen_code"] = standard.specimen_code
        predicates.append(PropertyPredicate(**kwargs))
    predicates = _dedupe_predicates(predicates)
    if not predicates:
        raise _Incomplete
    top_n = _extract_top_n(text) if is_top_n else None
    sort_by: str | None = None
    sort_direction: Literal["asc", "desc"] = "desc"
    if is_top_n:
        sort_by, sort_direction = _extract_sort_spec(text, selected)
    compute_pareto = bool(is_pareto and len(predicates) >= 2)
    property_disjunction = _is_strict_property_disjunction(
        text,
        quantities=quantities,
        betweens=betweens,
        found_grades=found_grades,
        grade_spans=grade_spans,
        standards=standards,
        selected=selected,
        predicates=predicates,
        rating_mentions=rating_mentions,
        is_top_n=is_top_n,
        is_pareto=is_pareto,
    )
    return MultiPropertyFilterQuery(
        grade=grade,
        grades=grades,
        polymer_family=family,
        polymer_families=polymer_families,
        predicates=predicates,
        allow_cross_doc_join=allow_cross_doc_join,
        caller_scope_filter=caller_scope_filter,
        min_trust_level=min_trust_level,
        sort_by=sort_by,
        sort_direction=sort_direction,
        top_n=top_n,
        compute_pareto=compute_pareto,
        property_disjunction=property_disjunction,
    )


def _query_parser_system_prompt() -> str:
    family_list = ", ".join(sorted(POLYMER_FAMILIES))
    lines = [
        "Convert one polymer materials question into a MultiPropertyFilterQuery JSON object.",
        "Allowed properties and their SI units:",
    ]
    for name, spec in PROPERTY_VOCABULARY.items():
        unit = "enum" if spec.si_unit == "enum" else spec.si_unit
        lines.append(f"- {name}: {unit}")
    lines.extend(
        [
            "JSON schema:",
            json.dumps(MultiPropertyFilterQuery.model_json_schema(), ensure_ascii=False),
            f"If the query asks for a property that is not in this {len(PROPERTY_VOCABULARY)}-item vocabulary",
            "(for example char yield, haze, transmittance, or Shore OO hardness),",
            "or the question cannot be mapped unambiguously, return {\"unparseable\": true}.",
            f"If the query filters by a polymer family outside {{{family_list}}}",
            "and does not name a specific grade, return {\"unparseable\": true}.",
            "Note that MULTI is a corpus/document-level family tag rather than a single-resin filter.",
            "Never invent numbers, units, or grades that are not written in the query.",
            "Return JSON only.",
        ]
    )
    return "\n".join(lines)


def dashscope_structured_query_parser(
    client: DashScopeClient,
    *,
    model_id: str = "qwen-plus",
    prompt_version: str = "router-v2",
    schema_version: str = "mpfq-v2",
) -> LLMParser:
    """Temperature-0 cached parser. Invalid or out-of-vocabulary JSON returns None."""

    system_prompt = _query_parser_system_prompt()

    def parse(query_text: str) -> MultiPropertyFilterQuery | None:
        try:
            content_hash = hashlib.sha256(query_text.encode("utf-8")).hexdigest()
            response = client.extract_structured(
                content_hash=content_hash,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": query_text},
                ],
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
                temperature=0.0,
                response_format={"type": "json_object"},
            )
        except Exception:  # noqa: BLE001 — any model or transport failure stays fail-closed
            return None
        payload = response.parsed_json
        if not isinstance(payload, dict) or payload.get("unparseable") is True:
            return None
        if not payload.get("predicates"):
            return None
        try:
            parsed = MultiPropertyFilterQuery.model_validate(payload)
        except ValidationError:
            return None
        if not parsed.predicates:
            return None
        deduped = _dedupe_predicates(parsed.predicates)
        if len(deduped) != len(parsed.predicates):
            parsed = parsed.model_copy(update={"predicates": deduped})
        return parsed

    return parse


_COMPARISON_CUE_RE = re.compile(
    r"对比|差异|区别|优缺点|相比|孰优孰劣|比较不同|"
    r"比较(?!(?:高|低|大|小|好|差|强|弱|多|少|常见|突出|明显|显著|接近|容易|难|宽|窄|长|短|慢|快|稳定|脆弱))"
    r".{1,25}(?:和|与|及|跟|两者|二者|之间|差异|区别|性能|机理)|"
    r"(?:和|与|及|跟).{1,20}比较(?!(?:高|低|大|小|好|差|强|弱|多|少|常见|突出|明显|显著|接近|容易|难|宽|窄|长|短|慢|快|稳定|脆弱))|"
    r"对照(?!组|样|实验|试验|样品|空白)|"
    r"\b(?:vs\.?|versus|compare[ds]?|comparing|comparison|compared\s+(?:with|to)|"
    r"differences?\s+between|pros\s+and\s+cons|advantages?\s+and\s+disadvantages?|"
    r"in\s+contrast\s+to)\b",
    re.IGNORECASE,
)
_SOFT_FAMILY_SPECS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Specific / compound forms before shorter prefixes.
    # Full ZH/EN names match case-insensitively; short ASCII acronyms are STRICTLY
    # case-sensitive so "pp.", "PP. 12-18", "pS", "pe.", "pi." never false-trigger polymer families.
    (re.compile(r"尼龙\s*6[.,]?12|聚酰胺\s*6[.,]?12|nylon\s*6[.,]?12|polyamide\s*6[.,]?12", re.IGNORECASE), "PA612"),
    (re.compile(r"(?<![A-Za-z0-9])PA\s*6[.,]?12(?![A-Za-z0-9])"), "PA612"),
    (re.compile(r"尼龙\s*10T|聚酰胺\s*10T|nylon\s*10T|polyamide\s*10T", re.IGNORECASE), "PA10T"),
    (re.compile(r"(?<![A-Za-z0-9])PA\s*10T(?![A-Za-z0-9])"), "PA10T"),
    (re.compile(r"尼龙\s*9T|聚酰胺\s*9T|nylon\s*9T|polyamide\s*9T", re.IGNORECASE), "PA9T"),
    (re.compile(r"(?<![A-Za-z0-9])PA\s*9T(?![A-Za-z0-9])"), "PA9T"),
    (re.compile(r"尼龙\s*6[.,]?6|聚酰胺\s*6[.,]?6|nylon\s*6[.,]?6|polyamide\s*6[.,]?6", re.IGNORECASE), "PA66"),
    (re.compile(r"(?<![A-Za-z0-9])PA\s*6[.,]?6(?![A-Za-z0-9])"), "PA66"),
    (re.compile(r"尼龙\s*4[.,]?6|聚酰胺\s*4[.,]?6|nylon\s*4[.,]?6|polyamide\s*4[.,]?6", re.IGNORECASE), "PA46"),
    (re.compile(r"(?<![A-Za-z0-9])PA\s*4[.,]?6(?![A-Za-z0-9])"), "PA46"),
    (re.compile(r"尼龙\s*12|聚酰胺\s*12|nylon\s*12|polyamide\s*12", re.IGNORECASE), "PA12"),
    (re.compile(r"(?<![A-Za-z0-9])PA\s*12(?![A-Za-z0-9])"), "PA12"),
    (re.compile(r"尼龙\s*11|聚酰胺\s*11|nylon\s*11|polyamide\s*11", re.IGNORECASE), "PA11"),
    (re.compile(r"(?<![A-Za-z0-9])PA\s*11(?![A-Za-z0-9])"), "PA11"),
    (re.compile(r"聚邻苯二甲酰胺|polyphthalamide", re.IGNORECASE), "PPA"),
    (re.compile(r"(?<![A-Za-z0-9])PPA(?![A-Za-z0-9])"), "PPA"),
    (re.compile(r"聚苯砜|polyphenylsulfone", re.IGNORECASE), "PPSU"),
    (re.compile(r"(?<![A-Za-z0-9])PPSU(?![A-Za-z0-9])"), "PPSU"),
    (re.compile(r"聚醚砜|polyethersulfone", re.IGNORECASE), "PES"),
    (re.compile(r"(?<![A-Za-z0-9])PES(?![A-Za-z0-9])"), "PES"),
    (re.compile(r"聚砜|polysulfone", re.IGNORECASE), "PSU"),
    (re.compile(r"(?<![A-Za-z0-9])PSU(?![A-Za-z0-9])"), "PSU"),
    (re.compile(r"聚苯硫醚|polyphenylene\s+sulf(?:ide|id)", re.IGNORECASE), "PPS"),
    (re.compile(r"(?<![A-Za-z0-9])PPS(?![A-Za-z0-9])"), "PPS"),
    (re.compile(r"尼龙\s*6(?![.,]?(?:6|12|10)|\d|[A-Za-z])|聚酰胺\s*6(?![.,]?(?:6|12|10)|\d|[A-Za-z])|nylon\s*6(?![.,]?(?:6|12|10)|\d|[A-Za-z])|polyamide\s*6(?![.,]?(?:6|12|10)|\d|[A-Za-z])", re.IGNORECASE), "PA6"),
    (re.compile(r"(?<![A-Za-z0-9])PA\s*6(?![.,]?(?:6|12|10)|\d|[A-Za-z])(?![A-Za-z0-9])"), "PA6"),
    (re.compile(r"聚碳酸酯|polycarbonate", re.IGNORECASE), "PC"),
    (re.compile(r"(?<![A-Za-z0-9])PC(?![A-Za-z0-9])"), "PC"),
    (
        re.compile(
            r"环氧树脂|环氧(?!丙烷|乙烷|氯丙烷|大豆油|化)|(?<![A-Za-z0-9])epoxy(?![A-Za-z0-9])",
            re.IGNORECASE,
        ),
        "EPOXY",
    ),
    (re.compile(r"(?<![A-Za-z0-9])EP(?![A-Za-z0-9])"), "EPOXY"),
    (re.compile(r"聚乳酸|polylactic\s+acid", re.IGNORECASE), "PLA"),
    (re.compile(r"(?<![A-Za-z0-9])(?:PLLA|PDLA|PLA)(?![A-Za-z0-9])"), "PLA"),
    (re.compile(r"聚醚醚酮|polyetheretherketone", re.IGNORECASE), "PEEK"),
    (re.compile(r"(?<![A-Za-z0-9])PEEK(?![A-Za-z0-9])"), "PEEK"),
    (re.compile(r"聚醚酰亚胺|polyetherimide", re.IGNORECASE), "PEI"),
    (re.compile(r"(?<![A-Za-z0-9])PEI(?![A-Za-z0-9])"), "PEI"),
    (re.compile(r"液晶聚合物|液晶高分子|liquid\s+crystal(?:line)?\s+polymer", re.IGNORECASE), "LCP"),
    (re.compile(r"(?<![A-Za-z0-9])LCP(?![A-Za-z0-9])"), "LCP"),
    (re.compile(r"丙烯腈[-‐‑\s]?丁二烯[-‐‑\s]?苯乙烯(?:共聚物)?|acrylonitrile[-‐‑\s]+butadiene[-‐‑\s]+styrene", re.IGNORECASE), "ABS"),
    (re.compile(r"(?<![A-Za-z0-9])ABS(?![A-Za-z0-9])"), "ABS"),
    (re.compile(r"聚甲醛|polyoxymethylene|polyacetal", re.IGNORECASE), "POM"),
    (re.compile(r"(?<![A-Za-z0-9])POM(?![A-Za-z0-9])"), "POM"),
    (re.compile(r"聚甲基丙烯酸甲酯|有机玻璃|polymethyl\s+methacrylate|poly\(methyl\s+methacrylate\)", re.IGNORECASE), "PMMA"),
    (re.compile(r"(?<![A-Za-z0-9])PMMA(?![A-Za-z0-9])"), "PMMA"),
    (re.compile(r"聚四氟乙烯|polytetrafluoroethylene", re.IGNORECASE), "PTFE"),
    (re.compile(r"(?<![A-Za-z0-9])PTFE(?![A-Za-z0-9])"), "PTFE"),
    (re.compile(r"热塑性聚氨酯|thermoplastic\s+polyurethane", re.IGNORECASE), "TPU"),
    (re.compile(r"(?<![A-Za-z0-9])TPU(?![A-Za-z0-9])"), "TPU"),
    (re.compile(r"聚氨酯|polyurethane", re.IGNORECASE), "PU"),
    (re.compile(r"(?<![A-Za-z0-9])PU(?![A-Za-z0-9])"), "PU"),
    (re.compile(r"聚对苯二甲酸[-‐‑]?己二酸丁二醇酯|polybutylene\s+adipate\s+terephthalate", re.IGNORECASE), "PBAT"),
    (re.compile(r"(?<![A-Za-z0-9])PBAT(?![A-Za-z0-9])"), "PBAT"),
    (re.compile(r"聚对苯二甲酸丁二醇酯|polybutylene\s+terephthalate", re.IGNORECASE), "PBT"),
    (re.compile(r"(?<![A-Za-z0-9])PBT(?![A-Za-z0-9])"), "PBT"),
    (re.compile(r"聚对苯二甲酸乙二醇酯|polyethylene\s+terephthalate", re.IGNORECASE), "PET"),
    (re.compile(r"(?<![A-Za-z0-9])(?:rPET|PET)(?![A-Za-z0-9])"), "PET"),
    (re.compile(r"超高分子量聚乙烯|高密度聚乙烯|低密度聚乙烯|聚乙烯|polyethylene", re.IGNORECASE), "PE"),
    (re.compile(r"(?<![A-Za-z0-9])(?:LLDPE|UHMWPE|HDPE|LDPE|PE)(?![A-Za-z0-9])"), "PE"),
    (re.compile(r"聚丙烯|polypropylene", re.IGNORECASE), "PP"),
    (re.compile(r"(?<![A-Za-z0-9])PP(?![A-Za-z0-9]|\.\s*\d)"), "PP"),
    (re.compile(r"聚酰亚胺|polyimide", re.IGNORECASE), "PI"),
    (re.compile(r"(?<![A-Za-z0-9])PI(?![A-Za-z0-9])"), "PI"),
    (re.compile(r"聚二甲基硅氧烷|硅橡胶|polydimethylsiloxane|polysiloxane|silicone", re.IGNORECASE), "PDMS"),
    (re.compile(r"(?<![A-Za-z0-9])PDMS(?![A-Za-z0-9])"), "PDMS"),
    (re.compile(r"聚偏氟乙烯|polyvinylidene\s+fluoride", re.IGNORECASE), "PVDF"),
    (re.compile(r"(?<![A-Za-z0-9])PVDF(?![A-Za-z0-9])"), "PVDF"),
)
_SUBTYPE_PARENT_PAIRS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("LLDPE", "UHMWPE", "HDPE", "LDPE"), "PE"),
    (("PLLA", "PDLA"), "PLA"),
    (("rPET",), "PET"),
)
_COMPARISON_ACRONYM_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Za-z][A-Za-z0-9]*-[A-Za-z0-9-]+|[A-Z][A-Z0-9]{1,9}[a-z]?)(?![A-Za-z0-9])"
)
_COMPARISON_ACRONYM_DENY = frozenset(
    {
        "ISO",
        "ASTM",
        "IEC",
        "DIN",
        "JIS",
        "GB",
        "EN",
        "UL",
        "UL94",
        "VS",
        "THE",
        "AND",
        "FOR",
        "WITH",
        "BETWEEN",
        "FROM",
        "INTO",
        "WHAT",
        "WHY",
        "HOW",
        "LOI",
        "HDT",
        "PHRR",
        "HRR",
        "TGA",
        "DSC",
        "DMA",
        "SEM",
        "TEM",
        "XRD",
        "XPS",
        "FTIR",
        "MPA",
        "GPA",
        "KPA",
    }
)
_EXACT_CODE_YEAR_RE = re.compile(r"^(?:19|20)\d{2}$")
_EXACT_CODE_FAMILY_DENY = (POLYMER_FAMILIES - {"MULTI"}) | frozenset({"PA610", "PA6T"})


def _extract_soft_families(text: str) -> tuple[str, ...]:
    """Extract valid canonical polymer families mentioned in ``text``.

    Case-sensitive for short ASCII acronyms so ``pp.`` / ``pS`` / ``pe.`` never
    false-trigger, and excludes ``MULTI``.
    """

    matches: list[tuple[int, int, str]] = []
    for pattern, family in _SOFT_FAMILY_SPECS:
        if family not in POLYMER_FAMILIES or family == "MULTI":
            continue
        for found in pattern.finditer(text):
            matches.append((found.start(), found.end(), family))
    ordered: list[str] = []
    seen: set[str] = set()
    for _start, _end, family in _greedy_spans(matches):
        if family not in seen:
            seen.add(family)
            ordered.append(family)
    return tuple(ordered)


_COMPARISON_BRAND_DENY = frozenset(
    {
        "compare",
        "comparing",
        "compared",
        "comparison",
        "vs",
        "versus",
        "between",
        "and",
        "or",
        "of",
        "in",
        "for",
        "on",
        "with",
        "to",
        "from",
        "the",
        "pbs",
        "ep",
        "epoxy",
    }
) | frozenset(family.casefold() for family in POLYMER_FAMILIES if family != "MULTI")


def _extract_comparison_targets(
    text: str,
    soft_families: tuple[str, ...],
) -> tuple[str, ...]:
    """Extract distinct entity/family targets from a comparison query."""

    targets: list[str] = []
    seen: set[str] = set()

    def _add(item: str) -> None:
        cleaned = item.strip()
        if not cleaned:
            return
        key = cleaned.casefold()
        if key in seen:
            return
        seen.add(key)
        targets.append(cleaned)

    # Collect explicit grade spans first so trailing code pieces (e.g. "A3WG6" inside
    # "Ultramid A3WG6") are not emitted redundantly.
    raw_grade_spans = [
        *_brand_middle_spans(text),
        *_brand_spans(text),
        *_brand_num3_spans(text),
    ]
    grade_spans: list[_Span] = []
    grade_surfaces: list[str] = []
    for start, end, surface in _greedy_spans(raw_grade_spans):
        parts = surface.split()
        if len(parts) >= 2 and parts[0].casefold() in _COMPARISON_BRAND_DENY:
            continue
        if len(parts) >= 2 and parts[-1].upper() in _NOT_GRADE_TOKENS:
            continue
        if len(parts) >= 2 and _EXACT_CODE_YEAR_RE.fullmatch(parts[-1]):
            continue
        if len(parts) >= 2 and "-" in parts[0] and not any(
            ch.isdigit() or ch.isupper() for ch in parts[0]
        ):
            continue
        grade_spans.append(_Span(start, end))
        grade_surfaces.append(surface)

    # Gather uppercase acronyms and chemical/material hyphenated codes (rejecting
    # pure lowercase English adjectives like "flame-retardant" and 4-digit years).
    code_tokens: list[str] = []
    for found in _COMPARISON_ACRONYM_RE.finditer(text):
        if _covered(found.start(), found.end(), grade_spans):
            continue
        token = found.group(0)
        up = token.upper()
        if up in _COMPARISON_ACRONYM_DENY or len(token) == 1:
            continue
        if _EXACT_CODE_YEAR_RE.fullmatch(token):
            continue
        if "-" in token and not any(ch.isdigit() or ch.isupper() for ch in token):
            continue
        code_tokens.append(token)

    code_upper_set = {tok.upper() for tok in code_tokens}

    # Suppress redundant parent families when either:
    # - a more specific subtype acronym is explicitly present (HDPE -> PE, PLLA -> PLA, rPET -> PET); or
    # - specific compound targets starting with "<FAMILY>-" or "<FAMILY>/" are present
    #   (e.g. PA66-GF30 / PA66-CF30 suppress bare PA66).
    suppressed_parents: set[str] = set()
    for subtypes, parent in _SUBTYPE_PARENT_PAIRS:
        if any(st.upper() in code_upper_set for st in subtypes) and parent not in code_upper_set:
            suppressed_parents.add(parent)
    for family in soft_families:
        fam_up = family.upper()
        if fam_up not in code_upper_set and any(
            tok.startswith((f"{fam_up}-", f"{fam_up}/")) for tok in code_upper_set
        ):
            suppressed_parents.add(family)

    for family in soft_families:
        if family in suppressed_parents:
            continue
        _add(family)

    for grade in grade_surfaces:
        _add(grade)

    for token in code_tokens:
        up = token.upper()
        if up == "EP" and "EPOXY" in soft_families:
            continue
        _add(token)

    return tuple(targets[:6])


def _has_exact_code_signal(text: str) -> bool:
    """True when ``text`` contains a concrete grade, standard, or sample code."""

    tokens = extract_exact_tokens(
        text,
        include_domain_acronyms=False,
        expand_compounds=False,
        allow_standalone_numbers=False,
    )
    for token in tokens:
        if _EXACT_CODE_YEAR_RE.fullmatch(token):
            continue
        if token in _EXACT_CODE_FAMILY_DENY:
            continue
        return True
    return False


def detect_query_intent_signals(query: str) -> QueryIntentSignals:
    """Analyze a query for comparison, family, exact-code, and intent cues.

    Purely deterministic and zero-LLM; does not alter ``route_query`` behavior.
    """

    if not isinstance(query, str):
        raise TypeError("query must be a string")
    prepared = _prepare(query)
    if not prepared.strip():
        return QueryIntentSignals()

    soft_families = _extract_soft_families(prepared)
    is_comparison = _COMPARISON_CUE_RE.search(prepared) is not None
    comparison_targets = (
        _extract_comparison_targets(prepared, soft_families)
        if is_comparison
        else ()
    )
    has_exact_code = _has_exact_code_signal(prepared)

    route = route_query(query)
    has_mech = route.has_mechanism_intent
    is_screening = _screening(prepared)
    is_lookup = _LOOKUP_RE.search(prepared) is not None

    if is_comparison:
        suggested_intent: QueryIntent = "comparison"
    elif route.mode == "C":
        suggested_intent = "hybrid"
    elif route.mode == "A":
        if is_screening:
            suggested_intent = "screening"
        else:
            suggested_intent = "lookup"
    elif is_screening:
        suggested_intent = "screening"
    elif is_lookup and not has_mech:
        suggested_intent = "lookup"
    else:
        suggested_intent = "mechanism"

    return QueryIntentSignals(
        is_comparison=is_comparison,
        comparison_targets=comparison_targets,
        soft_families=soft_families,
        has_exact_code=has_exact_code,
        suggested_intent=suggested_intent,
    )


__all__ = [
    "LLMParser",
    "QueryIntent",
    "QueryIntentSignals",
    "RouteDecision",
    "RouteMode",
    "StructuredParseError",
    "dashscope_structured_query_parser",
    "detect_query_intent_signals",
    "extract_structured_filter_prefix",
    "parse_structured_query",
    "route_query",
]
