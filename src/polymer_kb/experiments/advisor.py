"""Mode D dual-source experiment advisor and deterministic guardrails (Wave 6 Track 3)."""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import re
import threading
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import Any

logger = logging.getLogger(__name__)

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.domain.bilingual import (
    build_glossary_fallback_en_query,
    match_glossary_terms,
)
from polymer_kb.experiments.analytics import _evaluate_target_gap
from polymer_kb.experiments.doe import (
    generate_doe_recommendation,
    render_doe_markdown_section,
)
from polymer_kb.experiments.models import (
    DoeRecommendation,
    ExperimentAdviseResult,
    ExternalLiteratureRef,
    ProjectAnalysisSnapshot,
    ProposalGuardrailWarning,
)

AdvisorSynthesizeFn = Callable[[str, str], str]
LiteratureSearchFn = Callable[[str], Sequence[ExternalLiteratureRef]]

_TEMP_CONSTRAINT_KEYS: tuple[str, ...] = (
    "max_melt_temp_c",
    "max_temp_c",
    "max_barrel_temp_c",
    "max_cure_temp_c",
)

_SCHEME_HEADING_RE = re.compile(
    r"^(?:#{1,4}\s+.*|(?:[-*+]\s*)?\*{0,2}(?:方案|候选方案|实验方案|Scheme|Candidate|Option)\s*[A-Za-z0-9一二三四五六七八九十]+.*)$",
    re.IGNORECASE,
)
_SCHEME_LINE_RE = re.compile(
    r"^(?:[-*+]\s*|\d+[.)]\s*|\|)",
)
_WT_PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:wt\.?\s*%|质量%|重量%)", re.IGNORECASE)
_PHR_RE = re.compile(r"(\d+(?:\.\d+)?)\s*phr\b", re.IGNORECASE)
_TEMP_C_RE = re.compile(r"(?<![A-Za-z0-9])(\d{2,3}(?:\.\d+)?)(\s*(?:°C|℃|C(?![A-Za-z0-9])))")
_TEMP_K_RE = re.compile(r"(?<![A-Za-z0-9])(\d{3,4}(?:\.\d+)?)\s*K(?![A-Za-z0-9])")
_DELTA_PREFIX_RE = re.compile(
    r"(?:(?:[±~～–—]|\bto\b|至|增加|减少|提高|降低|上调|下调)\s*"
    r"|(?:↓|↑)\s*[A-Za-z0-9_\u4e00-\u9fff-]{0,20}\s*"
    r"|(?<![0-9A-Za-z%])[+\-−])$",
    re.IGNORECASE,
)
_INLINE_ARROW_RE = re.compile(r"\d\s*(?:->|→)\s*\d")
_DIM_TOKEN_RE = re.compile(r"^\d+(?:\.\d+)?\s*(?:mm|cm|um|μm|nm|m|g|kg|ml|l)$", re.IGNORECASE)
_RANGE_SUFFIX_RE = re.compile(
    r"^\s*(?:~|～|–|—|->|→|-|\bto\b|至)\s*\d+",
    re.IGNORECASE,
)
_NON_RECIPE_LINE_RE = re.compile(
    r"(?:红线|blocker|warning|禁用|禁止|避免|切勿|失败|redline|avoid|do not|不得重复)",
    re.IGNORECASE,
)
_TABLE_SEPARATOR_RE = re.compile(r"^[\s:|\-]+$")
_SENTENCE_SPLIT_RE = re.compile(r"[。；;]")
_HISTORICAL_REF_RE = re.compile(
    r"(?:(?:较|相比|对比|对照|原|历史|基于)\s*Run[-\s]?\d+"
    r"|Run[-\s]?\d+\s*(?:中|为|采用|配方|实测|失败|曾|使用)"
    r"|compared\s+(?:to|with)\s+Run[-\s]?\d+"
    r"|vs\.?\s*Run[-\s]?\d+)",
    re.IGNORECASE,
)
_PAREN_SPAN_RE = re.compile(r"[（(][^（）()]*[）)]")
_PAREN_RATIONALE_RE = re.compile(
    r"(?:(?:较|相比|对比|对照|原|历史|基于)\s*Run[-\s]?\d+"
    r"|Run[-\s]?\d+\s*(?:中|为|采用|配方|实测|失败|曾|使用)"
    r"|红线|避坑|避免|防止|起霜|warning|blocker|redline|avoid|blooming)",
    re.IGNORECASE,
)
_PRECEDED_BY_RUN_RE = re.compile(r"Run[-\s]?\d+\s*$", re.IGNORECASE)
_HISTORICAL_LEADIN_COLON_RE = re.compile(
    r"^(?:[-*+]\s*|\d+[.)]\s*)?[^:：]{0,40}?(?:较|相比|对比|对照|基于|参考|沿用)\s*Run[-\s]?\d+[^:：]{0,30}[:：]\s*",
    re.IGNORECASE,
)
_TRAILING_COMPARISON_RE = re.compile(
    r"(?:"
    r"[,，]\s*(?:较|相比|对比|对照|基于|为避免|避免|以防|(?:vs\.?|compared\s+(?:to|with)|to\s+avoid)\b)"
    r"|\s+(?:(?:vs\.?|compared\s+(?:to|with)|to\s+avoid)\b|为避免|避免)"
    r").*$",
    re.IGNORECASE,
)
_SCHEME_LABEL_CELL_RE = re.compile(
    r"^(?:方案|候选方案|实验方案|Scheme|Candidate|Option)[-\s]*[A-Za-z0-9一二三四五六七八九十]+",
    re.IGNORECASE,
)
_REDLINE_LABEL_CELL_RE = re.compile(
    r"^(?:红线|避坑红线|redline|blocker|warning|禁用|禁止)$",
    re.IGNORECASE,
)
_ADDITIVE_AFTER_MATRIX_RE = re.compile(
    r"^(?:\s*(?:wax|oil|powder|grease|emulsion)\b|\s*(?:蜡|粉|油|分散液|乳液))",
    re.IGNORECASE,
)
_PHR_PREP_BEFORE_MATRIX_RE = re.compile(
    r"(?:\b(?:to|into|in|onto)\s+|(?:加入|至|于|中|到|进)\s*)$",
    re.IGNORECASE,
)
_INVERTED_PHR_PREFIX_STRIP_RE = re.compile(
    r"^(?:of\s+|的\s*|[:：]\s*)",
    re.IGNORECASE,
)
_INVERTED_PHR_BLOCK_PREFIX_RE = re.compile(
    r"^(?:[\(\[（]|(?:to|into|in|onto)\b|加入|至|于|中|到|进)",
    re.IGNORECASE,
)
_GRADE_WORD_SUFFIX_RE = re.compile(
    r"^\s*(?:grade|grades|series|resin|牌号|型号|系列)\b",
    re.IGNORECASE,
)
_GRADE_HYPHEN_SUFFIX_RE = re.compile(r"^-[A-Z]{1,4}(?![A-Za-z0-9])")
_GRADE_HYPHEN_PREFIX_RE = re.compile(
    r"(?:\b(?:GF|CF|PA66|PA6|PC|ABS|PBT|PET|PP|PEEK|PPS|TPU|POM|Zytel|Ultramid|Makrolon|E-?glass|type|model)|牌号|型号)\s*[-/]\s*$",
    re.IGNORECASE,
)
_GRADE_BRAND_PREFIX_RE = re.compile(
    r"(?:\b(?:GF|CF|Zytel|Ultramid|Makrolon|E-?glass|grade|type|model)|牌号|型号)\s+$",
    re.IGNORECASE,
)
_TEMP_KEYWORD_RE = re.compile(
    r"(?:温度|熔体|机筒|模温|料筒|加工|挤出|注塑|固化|热处理|退火|烘干|烘烤|温区|段"
    r"|(?<![a-z])(?:temp|temperature|melt|barrel|mold|mould|cure|anneal|dry|drying|extrusion|injection|heating|transition|tg|tm|zone)(?![a-z]))",
    re.IGNORECASE,
)
_NON_RECIPE_HEADING_RE = re.compile(
    r"红线|redline|历史规律|避坑红线|父子实验变化|lineage\s+deltas?|进度与目标|目标差距|联合达标|joint\s+feasibility|单项指标差距|target\s+gaps|风险提示|验证测试|verification|外部公开文献|约束条件",
    re.IGNORECASE,
)
_SEPARATOR_LINE_RE = re.compile(r"^[-*_]{3,}$")
_PHR_ACTION_VERB_RE = re.compile(
    r"(?:添加|加入|提高|降低|增加|减少|补充|引入|含有|掺入|\badd\b|\badded\b|\bwith\b|\bincrease\b|\bdecrease\b)",
    re.IGNORECASE,
)
_TEMP_SKIP_PREFIX_RE = re.compile(
    r"(?:不超过|不得超过|禁止超过|上限|限制|低于|小于|<=|≤|<|\bmax\b|\blimit\b|\bdo\s+not\s+exceed\b|\bnot\s+exceed\b|\bbelow\b|\bunder\b|分解温度)",
    re.IGNORECASE,
)
_FABRICATED_PRED_ZH_RE = re.compile(
    r"(?:(?:预计|预测|预期|将会?|可精确|将精确|必然|保证|有望|可望)[^。；\n]{0,18}?(?:达到|升至|提升至|提高到|降到|降至|保持在|可达)|可达)\s*(?:约|大约|约为)?\s*(?![<>]=?|[≤≥])(\d+(?:\.\d+)?)\s*(MPa|GPa|kJ/m²|kJ/m2|J/m|%|°C|℃|g/cm³|g/cm3|ppm/K)",
    re.IGNORECASE,
)
_FABRICATED_PRED_EN_RE = re.compile(
    r"(?:"
    r"will\s+(?:precisely\s+|exactly\s+)?(?:achieve|reach|hit|attain)"
    r"|predicted\s+(?:[A-Za-z0-9_-]+\s+){0,3}[A-Za-z0-9_-]*\s*(?:of|at|is|=|:|to\s+be)"
    r"|expected\s+(?:to\s+(?:precisely\s+|exactly\s+)?(?:achieve|reach|hit)|(?:[A-Za-z0-9_-]+\s+){0,3}[A-Za-z0-9_-]*\s*(?:of|at|is|=|:))"
    r")\s*(?:about\s+|approx\.?\s+|~\s*)?(?![<>]=?|[≤≥])(\d+(?:\.\d+)?)\s*(MPa|GPa|kJ/m²|kJ/m2|J/m|%|°C|℃|g/cm³|g/cm3|ppm/K)",
    re.IGNORECASE,
)
_LOCAL_NEGATION_RE = re.compile(
    r"(?:避免|不要|禁止|切勿|不再|避开|不可|严禁|红线|blocker|warning|redline|avoid|do\s+not|never|曾导致)",
    re.IGNORECASE,
)
_COMMON_MATRIX_TOKENS: tuple[str, ...] = (
    "pa66",
    "pa6",
    "pc",
    "epoxy",
    "环氧",
    "peek",
    "psu",
    "pbat",
    "petg",
    "pet",
    "pbt",
    "abs",
    "pom",
    "pps",
    "pei",
    "pmma",
    "ps",
    "pp",
    "pe",
    "pla",
    "tpu",
    "pu",
    "pi",
    "pdms",
    "pvdf",
    "基体",
    "树脂",
    "matrix",
    "resin",
)

_MODE_D_SYSTEM_PROMPT = """\
你是聚合物配方与工艺实验顾问（Mode D 双源指导引擎）。
你必须严格基于提供的【课题内部实验快照】与【公开文献检索片段】作答，输出以下四个独立章节，标题不得更改：

## 1. 当前课题进度与目标差距
- 仅引用快照中的真实 `[Run-XX]` 实测值与目标差距，不得编造数据。

## 2. 课题历史变量规律与避坑红线
- 引用 `[Run-XX -> Run-YY]` 的配方/工艺/性能变化规律，明确列出所有 `blocker` 与 `warning` 避坑红线。

## 3. 下一轮对照实验建议方案（2~4 组）
- 每条建议理由必须显式标注来源标签：`[课题内推]` 或 `[外部文献|doc_id|block_id|p.N]`。
- 若给出完整 `wt%` 配方，各组分质量分数之和必须严格等于 `100%`。
- 严格遵守所有课题约束（如加工温度上限等），并显式规避 `blocker` 失败组合。
- 严禁编造未来实验的精确预测数值（如“预计拉伸强度将精确达到 142.5 MPa”），只允许给出定性趋势方向以及历史/文献区间。

## 4. 优先验证测试项与风险提示
- 列出优先复测的性能指标、建议对照表征项及关键风险点。
"""


def dashscope_experiment_advisor(
    client: DashScopeClient,
    *,
    model_id: str = "qwen-plus",
    prompt_version: str = "exp-advisor-v1",
) -> AdvisorSynthesizeFn:
    """Build a temperature-0 cached DashScope synthesis callable for Mode D."""

    def _synthesize(system_prompt: str, user_prompt: str) -> str:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        canonical = json.dumps(
            [system_prompt, user_prompt],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        content_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        response = client.extract_structured(
            content_hash,
            messages,
            model_id,
            prompt_version,
            prompt_version,
            temperature=0.0,
            max_tokens=2048,
        )
        return response.content

    return _synthesize


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())


def dashscope_experiment_stream_advisor(
    client: DashScopeClient,
    *,
    model_id: str = "qwen-plus",
    prompt_version: str = "exp-advisor-v1",
) -> Callable[..., str]:
    """Build a streaming temperature-0 cached DashScope synthesis callable for Mode D.

    Uses ``client.stream_chat`` when available, otherwise falls back gracefully to
    ``client.extract_structured`` and emits the full response once via ``on_token``.
    """

    def _synthesize(
        system_prompt: str,
        user_prompt: str,
        *,
        on_token: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        canonical = json.dumps(
            [system_prompt, user_prompt],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        content_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        stream_chat_fn = getattr(client, "stream_chat", None)
        if callable(stream_chat_fn):
            response = stream_chat_fn(
                content_hash,
                messages,
                model_id,
                prompt_version,
                prompt_version,
                temperature=0.0,
                max_tokens=2048,
                on_token=on_token,
                cancel_event=cancel_event,
            )
            if isinstance(response, str):
                return response
            return response.content
        response = client.extract_structured(
            content_hash,
            messages,
            model_id,
            prompt_version,
            prompt_version,
            temperature=0.0,
            max_tokens=2048,
        )
        content = response.content
        if on_token is not None and content and (cancel_event is None or not cancel_event.is_set()):
            with suppress(Exception):
                on_token(content)
        return content

    return _synthesize


_PROP_SEARCH_HINTS: dict[str, str] = {
    "tensile_strength": "tensile strength 拉伸强度",
    "tensile_modulus": "tensile modulus 拉伸模量",
    "flexural_strength": "flexural strength 弯曲强度",
    "flexural_modulus": "flexural modulus 弯曲模量",
    "notched_impact_kj_m2": "notched impact toughening 缺口冲击 增韧",
    "notched_impact_j_m": "notched impact toughening 缺口冲击 增韧",
    "hdt": "heat deflection temperature 热变形温度",
    "ul94_rating": "UL94 flame retardant 阻燃机理",
    "loi": "LOI flame retardant 阻燃",
    "elongation_at_break": "elongation toughness 断裂伸长率 增韧",
}

_ROLE_SEARCH_HINTS: dict[str, str] = {
    "flame_retardant": "阻燃改性 flame retardant",
    "toughener": "增韧改性 toughening",
    "compatibilizer": "相容剂 interfacial compatibilization",
    "filler": "纤维增强 reinforcement",
    "curing_agent": "固化交联 curing",
}

_REDLINE_SEARCH_HINTS: tuple[tuple[str, str], ...] = (
    ("blooming", "blooming 起霜"),
    ("起霜", "blooming 起霜"),
    ("migration", "migration 迁移"),
    ("迁移", "migration 迁移"),
    ("exudation", "exudation 析出"),
    ("析出", "exudation 析出"),
    ("thermal decomposition", "thermal decomposition 热分解"),
    ("热分解", "thermal decomposition 热分解"),
    ("brittle_fracture", "brittle fracture 脆裂"),
    ("brittle fracture", "brittle fracture 脆裂"),
    ("脆裂", "brittle fracture 脆裂"),
    ("cracking", "cracking 开裂"),
    ("开裂", "cracking 开裂"),
    ("compatibil", "compatibilization 相容性"),
    ("相容性", "compatibilization 相容性"),
    ("dispersion_poor", "dispersion 分散"),
    ("dispersion", "dispersion 分散"),
    ("分散", "dispersion 分散"),
    ("crazing", "crazing 银纹"),
    ("银纹", "crazing 银纹"),
    ("void", "void 空洞"),
    ("空洞", "void 空洞"),
    ("warpage", "warpage 翘曲"),
    ("翘曲", "warpage 翘曲"),
    ("delamination", "delamination 分层"),
    ("分层", "delamination 分层"),
)

_EXT_CITATION_TAG_RE = re.compile(
    r"\[外部文献\s*\|\s*([^|\]]+?)\s*\|\s*([^|\]]+?)\s*\|\s*[pP]\.\s*(\d+)\s*\]"
)
_BRACKETED_RUN_REF_RE = re.compile(
    r"\[Run[-\s]?\d+(?:\s*(?:->|→)\s*Run[-\s]?\d+)*\]",
    re.IGNORECASE,
)
_RUN_TOKEN_RE = re.compile(r"Run[-\s]?\d+", re.IGNORECASE)
_CANONICAL_RUN_RE = re.compile(r"^RUN[-\s]?(\d+)$", re.IGNORECASE)
_HIST_RUN_REF_CUE_RE = re.compile(
    r"(?:参考|对比|对照|基于|沿用|较|相比|实测|失败|历史|原|"
    r"\bcompared\b|\bvs\.?|\bbased\s+on\b|\bfrom\s+)",
    re.IGNORECASE,
)
_PROPOSED_RUN_BEFORE_RE = re.compile(
    r"(?:建议|新增|新批次|下一轮|拟定?|方案|planned|proposed|candidate|next)\s*[:：]?\s*$",
    re.IGNORECASE,
)
_PROPOSED_RUN_AFTER_RE = re.compile(
    r"^\s*(?:[（(]\s*(?:建议|新增|新批次|下一轮|拟定?|方案|planned|proposed|candidate|next)"
    r"|(?:建议|新增|新批次|下一轮|拟定?|方案)|(?:planned|proposed|candidate|next)\b)",
    re.IGNORECASE,
)
_PROPOSAL_TABLE_RUN_ROW_RE = re.compile(r"^\|\s*(\[Run[-\s]?\d+\])\s*\|", re.IGNORECASE)
_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.*)$")

_INTERNAL_QUERY_NOISE_RE = re.compile(
    r"(?:"
    r"\bRun[-\s]?\d+\b"
    r"|第\s*\d+\s*轮|前\s*\d+\s*轮|\d+\s*组对照实验方案"
    r"|请?结合本课题[^，。,.;；]*"
    r"|给出[^，。,.;；]*方案[^，。,.;；]*"
    r"|与风险提示|红线|梯度数据"
    r"|(?:>=|<=|≥|≤|>|<)\s*\d+(?:\.\d+)?\s*(?:MPa|GPa|kJ/m[²2]|J/m|°C|℃|C|wt%|%)"
    r"|从\s*\d+(?:\.\d+)?\s*(?:MPa|GPa|kJ/m[²2]|°C|℃)?\s*提升到\s*\d+(?:\.\d+)?\s*(?:MPa|GPa|kJ/m[²2]|°C|℃)?(?:以上)?"
    r")",
    re.IGNORECASE,
)


def build_external_literature_query(
    snapshot: ProjectAnalysisSnapshot,
    user_query: str,
) -> str:
    """Build a targeted public-literature search query from project state + user query."""

    parts: list[str] = []
    if snapshot.polymer_family.strip():
        parts.append(snapshot.polymer_family.strip())

    # Prioritize: (1) globally unmet must targets, (2) joint_best_run_code failed
    # must bottlenecks (even if another run met them individually), (3) other unmet targets.
    unmet_props: list[str] = []
    for gap in snapshot.target_gaps:
        if gap.priority == "must" and not gap.met and gap.property_name_std not in unmet_props:
            unmet_props.append(gap.property_name_std)

    if not snapshot.joint_feasible and snapshot.joint_best_run_code:
        best_run = next(
            (r for r in snapshot.runs if r.run_code == snapshot.joint_best_run_code),
            None,
        )
        if best_run is not None:
            for spec in snapshot.target_spec:
                if spec.priority != "must":
                    continue
                if (
                    not _evaluate_target_gap(spec, [best_run]).met
                    and spec.property_name_std not in unmet_props
                ):
                    unmet_props.append(spec.property_name_std)

    for gap in snapshot.target_gaps:
        if not gap.met and gap.property_name_std not in unmet_props:
            unmet_props.append(gap.property_name_std)

    unmet_props = unmet_props[:3]
    if not unmet_props:
        for gap in snapshot.target_gaps[:2]:
            if gap.property_name_std not in unmet_props:
                unmet_props.append(gap.property_name_std)
    for prop in unmet_props:
        parts.append(_PROP_SEARCH_HINTS.get(prop, prop.replace("_", " ")))

    roles_seen: list[str] = []
    for run in snapshot.runs:
        for comp in run.formulation:
            if comp.component_role in _ROLE_SEARCH_HINTS and comp.component_role not in roles_seen:
                roles_seen.append(comp.component_role)
            if len(roles_seen) >= 2:
                break
        if len(roles_seen) >= 2:
            break
    for role in roles_seen:
        parts.append(_ROLE_SEARCH_HINTS[role])

    cleaned_query = _INTERNAL_QUERY_NOISE_RE.sub(" ", user_query)
    cleaned_query = re.sub(r"[，。、；;：:\s]+", " ", cleaned_query).strip()
    if cleaned_query:
        parts.append(cleaned_query[:80])
        en_fallback = build_glossary_fallback_en_query(cleaned_query)
        if en_fallback:
            existing_lower = " ".join(parts).lower()
            extra_terms = [
                tok
                for tok in en_fallback.split()
                if tok.lower() not in existing_lower
            ]
            if extra_terms:
                parts.append(" ".join(extra_terms)[:80])

    return " ".join(parts).strip()


def _token_in_text(tok: str, text_lower: str) -> bool:
    """Word-boundary check for ASCII tokens so 'void' is not suppressed by 'avoid'."""

    tok_l = tok.lower()
    if not tok_l:
        return True
    if tok_l.isascii() and any(ch.isalnum() for ch in tok_l):
        return (
            re.search(rf"(?<![a-z0-9]){re.escape(tok_l)}(?![a-z0-9])", text_lower)
            is not None
        )
    return tok_l in text_lower


def build_external_literature_queries(
    snapshot: ProjectAnalysisSnapshot,
    user_query: str,
) -> list[str]:
    """Return 1–2 targeted bilingual external-literature queries (gap + optional redline)."""

    primary = build_external_literature_query(snapshot, user_query)
    queries: list[str] = [primary] if primary else []

    redline_phrases: list[str] = []
    seen_phrases: set[str] = set()
    matched_redline = False
    for redline in snapshot.redlines:
        if redline.severity not in ("blocker", "warning"):
            continue
        blob = f"{redline.failure_category or ''} {redline.summary_text or ''}"
        blob_lower = blob.lower()
        row_hit = False
        for keyword, phrase in _REDLINE_SEARCH_HINTS:
            if keyword in blob_lower:
                row_hit = True
                if phrase not in seen_phrases:
                    seen_phrases.add(phrase)
                    redline_phrases.append(phrase)
        if row_hit:
            matched_redline = True
            for _zh, en_terms in match_glossary_terms(blob):
                if not en_terms:
                    continue
                term = en_terms[0]
                if not _token_in_text(term, " ".join(redline_phrases).lower()):
                    redline_phrases.append(term)
        if len(redline_phrases) >= 4:
            break

    if matched_redline and redline_phrases:
        family = snapshot.polymer_family.strip()
        deduped_tokens: list[str] = []
        seen_tok: set[str] = set()
        for phrase in redline_phrases[:4]:
            for tok in phrase.split():
                low = tok.lower()
                if low not in seen_tok:
                    seen_tok.add(low)
                    deduped_tokens.append(tok)
        term_str = " ".join(deduped_tokens)[:100].strip()
        q2 = f"{family} {term_str}".strip() if family else term_str
        primary_lower = primary.lower()
        family_lower = family.lower()
        q2_novel = [
            tok
            for tok in q2.split()
            if tok.lower() != family_lower and not _token_in_text(tok, primary_lower)
        ]
        if q2 and q2.lower() != primary_lower and q2_novel:
            queries.append(q2)

    return queries[:2]


def _matrix_tokens(snapshot: ProjectAnalysisSnapshot) -> set[str]:
    tokens = set(_COMMON_MATRIX_TOKENS)
    if snapshot.polymer_family.strip():
        tokens.add(snapshot.polymer_family.strip().lower())
    for run in snapshot.runs:
        for comp in run.formulation:
            if comp.component_role == "matrix" and comp.material_name.strip():
                tokens.add(comp.material_name.strip().lower())
    return tokens


def _has_matrix_mention(text: str, matrix_tokens: set[str]) -> bool:
    lowered = text.lower()
    for tok in matrix_tokens:
        if not tok:
            continue
        if tok.isascii() and len(tok) <= 3 and tok.isalnum():
            pattern = re.compile(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])")
            for match in pattern.finditer(lowered):
                if _ADDITIVE_AFTER_MATRIX_RE.match(lowered[match.end() :]):
                    continue
                return True
        else:
            start = 0
            while True:
                idx = lowered.find(tok, start)
                if idx < 0:
                    break
                end = idx + len(tok)
                if not _ADDITIVE_AFTER_MATRIX_RE.match(lowered[end:]):
                    return True
                start = end
    return False


def _split_proposal_blocks(proposal_text: str) -> list[tuple[str, list[str]]]:
    blocks: list[tuple[str, list[str]]] = []
    current_label = "proposal"
    current_lines: list[str] = []
    for raw_line in proposal_text.splitlines():
        line = raw_line.strip()
        if _SCHEME_HEADING_RE.match(line):
            if current_lines:
                blocks.append((current_label, current_lines))
            current_label = line.lstrip("#").strip("* ").strip()[:48] or "scheme"
            current_lines = [line]
        else:
            current_lines.append(line)
    if current_lines:
        blocks.append((current_label, current_lines))
    return blocks


def _extract_wt_amounts(text: str) -> list[float]:
    values: list[float] = []
    for match in _WT_PCT_RE.finditer(text):
        start, end = match.span()
        prefix = text[max(0, start - 12) : start]
        suffix = text[end : min(len(text), end + 16)]
        if _DELTA_PREFIX_RE.search(prefix):
            continue
        if _RANGE_SUFFIX_RE.search(suffix):
            continue
        values.append(float(match.group(1)))
    return values


def _starts_with_matrix_head(trail: str, matrix_tokens: set[str]) -> bool:
    if not trail or _INVERTED_PHR_BLOCK_PREFIX_RE.match(trail):
        return False
    cleaned = _INVERTED_PHR_PREFIX_STRIP_RE.sub("", trail).strip()
    if not cleaned or _INVERTED_PHR_BLOCK_PREFIX_RE.match(cleaned):
        return False
    lowered = cleaned.lower()
    for tok in sorted(matrix_tokens, key=len, reverse=True):
        if not tok:
            continue
        if tok.isascii() and tok[-1].isalnum():
            match = re.match(rf"{re.escape(tok)}(?![a-z0-9-])", lowered)
            if match and not _ADDITIVE_AFTER_MATRIX_RE.match(lowered[match.end() :]):
                return True
        elif lowered.startswith(tok) and not _ADDITIVE_AFTER_MATRIX_RE.match(lowered[len(tok) :]):
            return True
    return False


def _extract_phr_matrix_amounts(text: str, matrix_tokens: set[str]) -> list[float]:
    matrix_values: list[float] = []
    for segment in re.split(r"[+,，;；|、]", text):
        seg = segment.strip()
        if not seg:
            continue
        for match in _PHR_RE.finditer(seg):
            start, end = match.span()
            prefix = seg[max(0, start - 12) : start]
            suffix = seg[end : min(len(seg), end + 16)]
            if _DELTA_PREFIX_RE.search(prefix):
                continue
            if _RANGE_SUFFIX_RE.search(suffix):
                continue
            lead = seg[:start].strip()
            if _PHR_ACTION_VERB_RE.search(lead):
                continue
            if lead and _has_matrix_mention(lead, matrix_tokens):
                matrix_values.append(float(match.group(1)))
                continue
            trail = seg[end:].strip()
            if trail and _starts_with_matrix_head(trail, matrix_tokens):
                matrix_values.append(float(match.group(1)))
    return matrix_values


def _split_markdown_table_cells(line: str) -> list[str]:
    text = line.strip().removeprefix("|")
    if text.endswith("|") and not text.endswith(r"\|"):
        text = text[:-1]
    cells: list[str] = []
    buf: list[str] = []
    in_code = False
    bracket_depth = 0
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text) and text[i + 1] == "|":
            buf.append("|")
            i += 2
            continue
        if ch == "`":
            in_code = not in_code
            buf.append(ch)
        elif not in_code and ch == "[":
            bracket_depth += 1
            buf.append(ch)
        elif not in_code and ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
            buf.append(ch)
        elif ch == "|" and not in_code and bracket_depth == 0:
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
        i += 1
    cells.append("".join(buf).strip())
    return cells


def _strip_historical_parentheticals(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        span = match.group(0)
        if _PAREN_RATIONALE_RE.search(span):
            return ""
        prefix = text[max(0, match.start() - 16) : match.start()]
        if _PRECEDED_BY_RUN_RE.search(prefix):
            return ""
        return span

    return _PAREN_SPAN_RE.sub(_replace, text)


def _extract_auditable_recipe_text(text: str) -> str:
    """Return candidate recipe text after removing historical notes/rationales."""

    cleaned = _strip_historical_parentheticals(text).strip()
    if not cleaned:
        return ""
    # Do not strip leading clauses if they are explicit redline/warning sentences.
    if _HISTORICAL_LEADIN_COLON_RE.match(cleaned):
        cleaned = _HISTORICAL_LEADIN_COLON_RE.sub("", cleaned, count=1).strip()
    cleaned = _TRAILING_COMPARISON_RE.sub("", cleaned).strip()
    return cleaned


def _is_historical_comparison(text: str) -> bool:
    if not text:
        return True
    if _NON_RECIPE_LINE_RE.search(text):
        return True
    return bool(_HISTORICAL_REF_RE.search(text))


def _cell_has_standalone_matrix(text: str, matrix_tokens: set[str]) -> bool:
    if not text or _PHR_ACTION_VERB_RE.search(text) or _INVERTED_PHR_BLOCK_PREFIX_RE.match(text):
        return False
    lowered = text.lower()
    for tok in sorted(matrix_tokens, key=len, reverse=True):
        if not tok:
            continue
        if tok.isascii() and len(tok) <= 3 and tok.isalnum():
            pattern = re.compile(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])")
            for match in pattern.finditer(lowered):
                if _ADDITIVE_AFTER_MATRIX_RE.match(lowered[match.end() :]):
                    continue
                if _PHR_PREP_BEFORE_MATRIX_RE.search(text[: match.start()]):
                    continue
                return True
        else:
            start = 0
            while True:
                idx = lowered.find(tok, start)
                if idx < 0:
                    break
                end = idx + len(tok)
                if not _ADDITIVE_AFTER_MATRIX_RE.match(
                    lowered[end:]
                ) and not _PHR_PREP_BEFORE_MATRIX_RE.search(text[:idx]):
                    return True
                start = end
    return False


def _audit_wt_sum(
    proposal_text: str,
    matrix_tokens: set[str],
) -> list[ProposalGuardrailWarning]:
    warnings: list[ProposalGuardrailWarning] = []
    seen_sigs: set[tuple[str, str, float]] = set()

    def _check_amounts(label: str, text: str, amounts: list[float]) -> None:
        if len(amounts) < 2 or not _has_matrix_mention(text, matrix_tokens):
            return
        total = round(sum(amounts), 2)
        if abs(total - 100.0) <= 0.5:
            return
        sig = ("wt%", label, total)
        if sig in seen_sigs:
            return
        seen_sigs.add(sig)
        warnings.append(
            ProposalGuardrailWarning(
                code="formulation_wt_sum_violation",
                severity="blocker",
                message=(
                    f"Proposed recipe ({label}) wt% values sum to {total:g} wt% "
                    f"(expected 100 ± 0.5 wt%): {amounts}"
                ),
            )
        )

    def _check_phr_amounts(label: str, amounts: list[float]) -> None:
        if not amounts:
            return
        total = round(sum(amounts), 2)
        if abs(total - 100.0) <= 0.5:
            return
        sig = ("phr", label, total)
        if sig in seen_sigs:
            return
        seen_sigs.add(sig)
        warnings.append(
            ProposalGuardrailWarning(
                code="formulation_phr_matrix_violation",
                severity="blocker",
                message=(
                    f"Proposed phr recipe ({label}) matrix/resin phr values sum to {total:g} phr "
                    f"(expected 100 ± 0.5 phr): {amounts}"
                ),
            )
        )

    blocks = _split_proposal_blocks(proposal_text)
    for label, lines in blocks:
        if _NON_RECIPE_HEADING_RE.search(label):
            continue
        single_component_amounts: list[float] = []
        single_component_text: list[str] = []
        single_phr_matrix_amounts: list[float] = []
        single_phr_count = 0

        def _flush_accumulators(block_label: str = label) -> None:
            nonlocal single_component_amounts, single_component_text
            nonlocal single_phr_matrix_amounts, single_phr_count
            if len(single_component_amounts) >= 2:
                combined_text = " ".join(single_component_text)
                _check_amounts(block_label, combined_text, single_component_amounts)
            if single_phr_matrix_amounts and single_phr_count >= 1:
                _check_phr_amounts(block_label, single_phr_matrix_amounts)
            single_component_amounts = []
            single_component_text = []
            single_phr_matrix_amounts = []
            single_phr_count = 0

        in_table = False
        for line in lines:
            if not line or _SEPARATOR_LINE_RE.match(line):
                in_table = False
                if label == "proposal" or _SEPARATOR_LINE_RE.match(line):
                    _flush_accumulators()
                continue

            if line.startswith("|"):
                if _TABLE_SEPARATOR_RE.match(line):
                    continue
                if not in_table:
                    _flush_accumulators()
                in_table = True
                cells = _split_markdown_table_cells(line)
                if cells and _REDLINE_LABEL_CELL_RE.match(cells[0]):
                    continue
                line_label = label if label != "proposal" else line[:40].strip()
                row_is_scheme = bool(cells and _SCHEME_LABEL_CELL_RE.match(cells[0]))
                row_wt_singles: list[tuple[float, str]] = []
                row_has_multi_wt = False
                row_phr_singles: list[float] = []
                row_phr_single_count = 0
                row_phr_single_cell_idx: int | None = None
                row_phr_single_value: float | None = None
                row_phr_single_text = ""
                row_has_multi_phr = False
                non_skipped_cells: list[str] = []

                for cell in cells:
                    cell_sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(cell) if s.strip()]
                    kept_sentences: list[str] = []
                    for sent in cell_sentences:
                        cleaned_sent = _extract_auditable_recipe_text(sent)
                        if not cleaned_sent or _is_historical_comparison(cleaned_sent):
                            continue
                        kept_sentences.append(cleaned_sent)
                    if not kept_sentences:
                        continue
                    cell_idx = len(non_skipped_cells)
                    non_skipped_cells.append(" ".join(kept_sentences))
                    for sent in kept_sentences:
                        amounts = _extract_wt_amounts(sent)
                        if len(amounts) >= 2:
                            row_has_multi_wt = True
                            _check_amounts(line_label, sent, amounts)
                        elif len(amounts) == 1 and not _INLINE_ARROW_RE.search(sent):
                            row_wt_singles.append((amounts[0], sent))

                        phr_hits = _PHR_RE.findall(sent)
                        if phr_hits:
                            phr_matrix = _extract_phr_matrix_amounts(sent, matrix_tokens)
                            if len(phr_hits) >= 2 and phr_matrix:
                                row_has_multi_phr = True
                                _check_phr_amounts(line_label, phr_matrix)
                            elif len(phr_hits) == 1:
                                row_phr_single_count += 1
                                row_phr_single_cell_idx = cell_idx
                                row_phr_single_value = float(phr_hits[0])
                                row_phr_single_text = sent
                                row_phr_singles.extend(phr_matrix)

                if (
                    row_phr_single_count == 1
                    and not row_phr_singles
                    and row_phr_single_value is not None
                    and row_phr_single_cell_idx is not None
                    and not _PHR_ACTION_VERB_RE.search(row_phr_single_text)
                ):
                    phr_match = _PHR_RE.search(row_phr_single_text)
                    phr_prefix = (
                        row_phr_single_text[: phr_match.start()] if phr_match else ""
                    )
                    phr_suffix = (
                        row_phr_single_text[phr_match.end() :] if phr_match else ""
                    )
                    if not _DELTA_PREFIX_RE.search(
                        phr_prefix[-12:]
                    ) and not _RANGE_SUFFIX_RE.search(phr_suffix[:16]):
                        phr_residue = _PHR_RE.sub("", row_phr_single_text).strip(" :：-—")
                        if not phr_residue or phr_residue.lower() in {"用量", "amount", "phr"}:
                            for idx, other in enumerate(non_skipped_cells):
                                if idx == row_phr_single_cell_idx:
                                    continue
                                if _cell_has_standalone_matrix(other, matrix_tokens):
                                    row_phr_singles.append(row_phr_single_value)
                                    break

                if row_has_multi_wt or row_has_multi_phr:
                    _flush_accumulators()
                elif row_is_scheme:
                    if row_phr_single_count == 1 and row_phr_singles:
                        _check_phr_amounts(line_label, row_phr_singles)
                else:
                    if len(row_wt_singles) == 1:
                        single_component_amounts.append(row_wt_singles[0][0])
                        single_component_text.append(" ".join(non_skipped_cells))
                    if row_phr_single_count == 1:
                        single_phr_count += 1
                        single_phr_matrix_amounts.extend(row_phr_singles)
                continue

            if in_table:
                in_table = False
                _flush_accumulators()

            sentences = [s.strip() for s in _SENTENCE_SPLIT_RE.split(line) if s.strip()]
            if not sentences:
                continue
            allow_single = bool(_SCHEME_LINE_RE.match(line) or ":" in line or "：" in line)
            line_label = label if label != "proposal" else line[:40].strip()
            for sent in sentences:
                cleaned_frag = _extract_auditable_recipe_text(sent)
                if not cleaned_frag or _is_historical_comparison(cleaned_frag):
                    continue
                amounts = _extract_wt_amounts(cleaned_frag)
                if len(amounts) >= 2:
                    _check_amounts(line_label, cleaned_frag, amounts)
                elif (
                    len(amounts) == 1
                    and allow_single
                    and not _INLINE_ARROW_RE.search(cleaned_frag)
                ):
                    single_component_amounts.append(amounts[0])
                    single_component_text.append(cleaned_frag)

                phr_hits = _PHR_RE.findall(cleaned_frag)
                if phr_hits:
                    phr_matrix = _extract_phr_matrix_amounts(cleaned_frag, matrix_tokens)
                    if len(phr_hits) >= 2 and phr_matrix:
                        _check_phr_amounts(line_label, phr_matrix)
                    elif len(phr_hits) == 1 and allow_single:
                        single_phr_count += 1
                        single_phr_matrix_amounts.extend(phr_matrix)

        _flush_accumulators()

    return warnings


def _audit_temp_constraints(
    proposal_text: str,
    snapshot: ProjectAnalysisSnapshot,
) -> list[ProposalGuardrailWarning]:
    limits: list[tuple[str, float]] = []
    for key in _TEMP_CONSTRAINT_KEYS:
        raw = snapshot.constraints.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            limits.append((key, float(raw)))
    if not limits:
        return []

    warnings: list[ProposalGuardrailWarning] = []
    seen: set[tuple[str, float]] = set()

    def _clause_prefix(start: int, limit_chars: int = 24) -> str:
        prefix = proposal_text[max(0, start - limit_chars) : start]
        for sep in (",", "，", "。", ".", "；", ";", "\n", "|"):
            if sep in prefix:
                prefix = prefix.rsplit(sep, 1)[-1]
        return prefix

    def _clause_suffix(end: int, limit_chars: int = 16) -> str:
        suffix = proposal_text[end : min(len(proposal_text), end + limit_chars)]
        for sep in (",", "，", "。", ".", "；", ";", "\n", "|"):
            if sep in suffix:
                suffix = suffix.split(sep, 1)[0]
        return suffix

    def _has_skip_prefix(start: int) -> bool:
        return bool(_TEMP_SKIP_PREFIX_RE.search(_clause_prefix(start, 20)))

    def _is_bare_grade_code(match: re.Match[str]) -> bool:
        if match.group(2) != "C":
            return False
        suffix = _clause_suffix(match.end(), 20)
        if _GRADE_WORD_SUFFIX_RE.search(suffix) or _GRADE_HYPHEN_SUFFIX_RE.search(suffix):
            return True
        prefix = _clause_prefix(match.start(), 24)
        if _TEMP_KEYWORD_RE.search(prefix) or _TEMP_KEYWORD_RE.search(suffix):
            return False
        return bool(
            _GRADE_HYPHEN_PREFIX_RE.search(prefix) or _GRADE_BRAND_PREFIX_RE.search(prefix)
        )

    for match in _TEMP_C_RE.finditer(proposal_text):
        temp = float(match.group(1))
        if _is_bare_grade_code(match):
            continue
        if _has_skip_prefix(match.start()):
            continue
        for key, limit in limits:
            if temp > limit and (key, round(temp, 2)) not in seen:
                seen.add((key, round(temp, 2)))
                warnings.append(
                    ProposalGuardrailWarning(
                        code="constraint_temp_exceeded",
                        severity="blocker",
                        message=(
                            f"Proposed temperature {temp:g} °C exceeds constraint "
                            f"{key}={limit:g} °C"
                        ),
                    )
                )

    for match in _TEMP_K_RE.finditer(proposal_text):
        kelvin = float(match.group(1))
        if kelvin < 273.15:
            continue
        temp_c = round(kelvin - 273.15, 2)
        if _has_skip_prefix(match.start()):
            continue
        for key, limit in limits:
            if temp_c > limit and (key, temp_c) not in seen:
                seen.add((key, temp_c))
                warnings.append(
                    ProposalGuardrailWarning(
                        code="constraint_temp_exceeded",
                        severity="blocker",
                        message=(
                            f"Proposed temperature {temp_c:g} °C ({kelvin:g} K) exceeds "
                            f"constraint {key}={limit:g} °C"
                        ),
                    )
                )

    return warnings


def _audit_fabricated_predictions(
    proposal_text: str,
) -> list[ProposalGuardrailWarning]:
    warnings: list[ProposalGuardrailWarning] = []
    seen: set[str] = set()
    for pattern in (_FABRICATED_PRED_ZH_RE, _FABRICATED_PRED_EN_RE):
        for match in pattern.finditer(proposal_text):
            snippet = match.group(0).strip()
            suffix = proposal_text[match.end() : min(len(proposal_text), match.end() + 12)]
            if _RANGE_SUFFIX_RE.search(suffix):
                continue
            if snippet in seen:
                continue
            seen.add(snippet)
            warnings.append(
                ProposalGuardrailWarning(
                    code="fabricated_exact_prediction_warning",
                    severity="warning",
                    message=(
                        f"Detected potentially fabricated exact future prediction: {snippet!r}. "
                        "Use directional trends and historical/literature ranges instead."
                    ),
                )
            )
    return warnings


def _derive_material_aliases(material_name: str) -> list[str]:
    name = material_name.strip()
    if not name:
        return []

    candidates: list[str] = [name]
    # Parenthesized acronyms or names (ASCII and full-width).
    for paren in re.findall(r"[（(]([^()（）]+)[）)]", name):
        tok = paren.strip()
        if tok:
            candidates.append(tok)
    # Name without parenthetical notes.
    outside = re.sub(r"[（(][^()（）]*[）)]", " ", name)
    outside = re.sub(r"\s+", " ", outside).strip()
    if outside:
        candidates.append(outside)
    # Chinese tokens (>= 2 chars).
    candidates.extend(re.findall(r"[\u4e00-\u9fff]{2,}", name))
    # Digit-containing product codes (e.g. "Irganox 1098", "AO-1098", "GF30").
    for code in re.findall(r"\b[A-Za-z][A-Za-z-]*\s?\d+[A-Za-z0-9]*\b", name):
        tok = code.strip()
        if tok:
            candidates.append(tok)

    deduped: list[str] = []
    seen_lower: set[str] = set()
    for cand in sorted(candidates, key=len, reverse=True):
        key = cand.lower()
        if key in seen_lower:
            continue
        if cand.isascii() and len(cand) < 2:
            continue
        if cand.isdigit():
            continue
        if _DIM_TOKEN_RE.match(cand):
            continue
        seen_lower.add(key)
        deduped.append(cand)
    return deduped


def _unit_pattern(unit: str) -> str:
    if unit.lower() == "wt%":
        return r"(?:wt\.?\s*%|质量%|重量%)"
    escaped = re.escape(unit)
    if unit[-1].isalnum():
        return rf"{escaped}(?![A-Za-z0-9])"
    return escaped


def _alias_loading_regexes(alias: str, unit: str) -> list[re.Pattern[str]]:
    prefix = r"(?<![A-Za-z0-9])" if alias[0].isascii() and alias[0].isalnum() else ""
    suffix = r"(?![A-Za-z0-9])" if alias[-1].isascii() and alias[-1].isalnum() else ""
    u_pat = _unit_pattern(unit)
    # Forward / parenthesized / Markdown table cell: "ADP 16 wt%", "ADP (16 wt%)", "| ADP | 16 wt% |"
    forward = re.compile(
        rf"{prefix}{re.escape(alias)}{suffix}[\s:=：为达约到至(（|]{{0,10}}(\d+(?:\.\d+)?)\s*{u_pat}",
        re.IGNORECASE,
    )
    # Inverted: "16 wt% ADP"
    inverted = re.compile(
        rf"(?<!\d)(\d+(?:\.\d+)?)\s*{u_pat}[\s(（]{{0,4}}{prefix}{re.escape(alias)}{suffix}",
        re.IGNORECASE,
    )
    return [forward, inverted]


def _is_locally_negated(line: str, match_start: int) -> bool:
    prefix = line[max(0, match_start - 18) : match_start]
    for sep in ("，", "。", "；", ";", ","):
        if sep in prefix:
            prefix = prefix.rsplit(sep, 1)[-1]
    return bool(_LOCAL_NEGATION_RE.search(prefix))


def _audit_redline_overlap(
    proposal_text: str,
    snapshot: ProjectAnalysisSnapshot,
    matrix_tokens: set[str],
) -> list[ProposalGuardrailWarning]:
    blocker_redlines = [r for r in snapshot.redlines if r.severity == "blocker"]
    blocker_run_codes = {r.run_code for r in blocker_redlines}
    for run in snapshot.runs:
        if run.overall_status == "failed" or any(o.severity == "blocker" for o in run.outcomes):
            blocker_run_codes.add(run.run_code)

    if not blocker_run_codes:
        return []

    redline_by_run: dict[str, str] = {}
    for r in blocker_redlines:
        redline_by_run.setdefault(r.run_code, r.summary_text)

    non_failed_tokens: set[tuple[str, float, str]] = set()
    non_failed_amounts_by_mat: dict[tuple[str, str], set[float]] = {}
    for run in snapshot.runs:
        if run.overall_status in ("failed", "aborted"):
            continue
        for comp in run.formulation:
            mat_key = comp.material_name.strip().lower()
            unit_key = comp.amount_unit.lower()
            amt_key = round(float(comp.amount_value), 4)
            non_failed_tokens.add((mat_key, amt_key, unit_key))
            non_failed_amounts_by_mat.setdefault((mat_key, unit_key), set()).add(amt_key)

    # Extract blocker additive loadings directly from structured RunSummary.formulation rows.
    blocker_specs: list[tuple[str, str, float, str, list[str], str]] = []
    for run in snapshot.runs:
        if run.run_code not in blocker_run_codes:
            continue
        reason = redline_by_run.get(
            run.run_code,
            "; ".join(n.summary_text.strip() for n in run.outcomes if n.summary_text.strip())
            or f"status={run.overall_status}",
        )
        for comp in run.formulation:
            mat_name = comp.material_name.strip()
            if not mat_name:
                continue
            if comp.component_role == "matrix" or mat_name.lower() in matrix_tokens:
                continue
            key = (mat_name.lower(), round(float(comp.amount_value), 4), comp.amount_unit.lower())
            if key in non_failed_tokens:
                continue
            aliases = _derive_material_aliases(mat_name)
            if not aliases:
                continue
            blocker_specs.append(
                (
                    run.run_code,
                    mat_name,
                    float(comp.amount_value),
                    comp.amount_unit,
                    aliases,
                    reason,
                )
            )

    warnings: list[ProposalGuardrailWarning] = []
    seen_hits: set[tuple[str, str, str]] = set()

    blocks = _split_proposal_blocks(proposal_text)
    for label, lines in blocks:
        if _NON_RECIPE_HEADING_RE.search(label):
            continue
        for line in lines:
            if not line:
                continue
            for run_code, mat_name, blocker_amt, unit, aliases, reason in blocker_specs:
                hit_key = (run_code, mat_name.lower(), unit.lower())
                if hit_key in seen_hits:
                    continue
                for alias in aliases:
                    matched = False
                    safe_amts = non_failed_amounts_by_mat.get((mat_name.lower(), unit.lower()), set())
                    for pattern in _alias_loading_regexes(alias, unit):
                        for match in pattern.finditer(line):
                            suffix = line[match.end() : min(len(line), match.end() + 16)]
                            if _RANGE_SUFFIX_RE.search(suffix):
                                continue
                            if _is_locally_negated(line, match.start()):
                                continue
                            proposed_amt = float(match.group(1))
                            if round(proposed_amt, 4) in safe_amts:
                                continue
                            if proposed_amt >= blocker_amt - 0.5:
                                amt_str = match.group(1)
                                blocker_amt_str = f"{blocker_amt:g}"
                                seen_hits.add(hit_key)
                                warnings.append(
                                    ProposalGuardrailWarning(
                                        code="redline_overlap_warning",
                                        severity="warning",
                                        message=(
                                            f"Proposal repeats blocker additive '{alias} {amt_str} {unit}' "
                                            f"(>= blocker threshold {blocker_amt_str} {unit} for {mat_name}) "
                                            f"associated with failed run [{run_code}]: {reason}"
                                        ),
                                    )
                                )
                                matched = True
                                break
                        if matched:
                            break
                    if matched:
                        break

    if not warnings:
        lowered = proposal_text.lower()
        addressed = any(
            marker in lowered
            for marker in ("红线", "避坑", "blocker", "避免", "avoid", "redline")
        ) or any(code.lower() in lowered for code in blocker_run_codes)
        if not addressed:
            codes = ", ".join(sorted(blocker_run_codes))
            warnings.append(
                ProposalGuardrailWarning(
                    code="redline_overlap_warning",
                    severity="warning",
                    message=(
                        f"Project has blocker redline(s) [{codes}] that are not explicitly "
                        "acknowledged or differentiated in the proposal."
                    ),
                )
            )

    return warnings


def _canonical_run_code(raw: str) -> str:
    cleaned = raw.strip().upper()
    match = _CANONICAL_RUN_RE.match(cleaned)
    if match is not None:
        return f"RUN-{int(match.group(1))}"
    return cleaned


def _audit_external_citations(
    proposal_text: str,
    literature_refs: Sequence[ExternalLiteratureRef] | None,
) -> list[ProposalGuardrailWarning]:
    if literature_refs is None:
        return []
    valid_refs = {
        (ref.doc_id.strip(), ref.block_id.strip(), int(ref.page_no))
        for ref in literature_refs
    }
    warnings: list[ProposalGuardrailWarning] = []
    seen_unknown: set[tuple[str, str, int]] = set()
    for match in _EXT_CITATION_TAG_RE.finditer(proposal_text):
        doc_id = match.group(1).strip()
        block_id = match.group(2).strip()
        page_no = int(match.group(3))
        key = (doc_id, block_id, page_no)
        if key in valid_refs or key in seen_unknown:
            continue
        seen_unknown.add(key)
        warnings.append(
            ProposalGuardrailWarning(
                code="unknown_external_citation_warning",
                severity="warning",
                message=(
                    f"Proposal cites unknown external literature reference "
                    f"[外部文献|{doc_id}|{block_id}|p.{page_no}] not present in retrieved literature_refs."
                ),
            )
        )
    return warnings


def _audit_run_references(
    proposal_text: str,
    snapshot: ProjectAnalysisSnapshot,
) -> list[ProposalGuardrailWarning]:
    valid_canonical = {
        _canonical_run_code(r.run_code)
        for r in snapshot.runs
        if r.run_code.strip()
    }
    valid_exact = {
        r.run_code.strip().upper()
        for r in snapshot.runs
        if r.run_code.strip()
    }
    warnings: list[ProposalGuardrailWarning] = []
    seen_unknown: set[str] = set()

    in_section = False
    non_recipe_level: int | None = None

    for raw_line in proposal_text.splitlines():
        line = raw_line.strip()
        md_heading = _MD_HEADING_RE.match(line)
        if md_heading is not None:
            level = len(md_heading.group(1))
            heading_text = md_heading.group(2)
            if non_recipe_level is not None and level <= non_recipe_level:
                non_recipe_level = None
            if _NON_RECIPE_HEADING_RE.search(heading_text):
                non_recipe_level = level
            in_section = True
            continue
        if _SCHEME_HEADING_RE.match(line):
            non_recipe_level = None
            in_section = True

        table_row_match = (
            _PROPOSAL_TABLE_RUN_ROW_RE.match(line)
            if in_section and non_recipe_level is None
            else None
        )

        for bracket_match in _BRACKETED_RUN_REF_RE.finditer(line):
            tokens = _RUN_TOKEN_RE.findall(bracket_match.group(0))
            if len(tokens) == 1:
                start, end = bracket_match.span()
                before = line[max(0, start - 32) : start]
                after = line[end : min(len(line), end + 24)]
                for sep in ("。", "；", ";", "，", ",", "、", "|"):
                    if sep in before:
                        before = before.rsplit(sep, 1)[-1]
                    if sep in after:
                        after = after.split(sep, 1)[0]
                if not _HIST_RUN_REF_CUE_RE.search(before):
                    is_table_first_cell = (
                        table_row_match is not None
                        and bracket_match.span() == table_row_match.span(1)
                    )
                    is_label_before = _PROPOSED_RUN_BEFORE_RE.search(before) is not None
                    is_label_after = (
                        _PROPOSED_RUN_AFTER_RE.search(after) is not None
                        and _HIST_RUN_REF_CUE_RE.search(after[:8]) is None
                    )
                    if is_table_first_cell or is_label_before or is_label_after:
                        continue
            for tok in tokens:
                norm = _canonical_run_code(tok)
                exact = tok.strip().upper()
                if norm in valid_canonical or exact in valid_exact or norm in seen_unknown:
                    continue
                seen_unknown.add(norm)
                warnings.append(
                    ProposalGuardrailWarning(
                        code="unknown_run_reference_warning",
                        severity="warning",
                        message=(
                            f"Proposal references unknown run [{tok.strip()}] "
                            f"not present in project snapshot."
                        ),
                    )
                )
    return warnings


def audit_proposal_guardrails(
    proposal_text: str,
    snapshot: ProjectAnalysisSnapshot,
    *,
    literature_refs: Sequence[ExternalLiteratureRef] | None = None,
) -> list[ProposalGuardrailWarning]:
    """Deterministically audit Mode D proposal text for physical, constraint, and epistemic hazards."""

    matrix_tokens = _matrix_tokens(snapshot)
    warnings: list[ProposalGuardrailWarning] = []
    warnings.extend(_audit_wt_sum(proposal_text, matrix_tokens))
    warnings.extend(_audit_temp_constraints(proposal_text, snapshot))
    warnings.extend(_audit_fabricated_predictions(proposal_text))
    warnings.extend(_audit_redline_overlap(proposal_text, snapshot, matrix_tokens))
    warnings.extend(_audit_external_citations(proposal_text, literature_refs))
    warnings.extend(_audit_run_references(proposal_text, snapshot))
    return warnings


def render_deterministic_snapshot_brief(
    snapshot: ProjectAnalysisSnapshot,
    literature_refs: Sequence[ExternalLiteratureRef],
    *,
    doe_recommendation: DoeRecommendation | None = None,
) -> str:
    """Render a concise deterministic Markdown brief of project state and public literature."""

    lines: list[str] = [
        f"# 课题快照：{snapshot.title} (`{snapshot.project_code}`)",
        f"- 聚合物体系：`{snapshot.polymer_family}` | 状态：`{snapshot.status}` | 实验轮次：{snapshot.run_count}",
        "",
        "## 1. 当前课题进度与目标差距",
        "### 联合达标状态 (Joint Feasibility)",
    ]
    if snapshot.joint_must_total > 0:
        jf_label = "TRUE (单轮全达标)" if snapshot.joint_feasible else "FALSE (存在 Pareto 权衡/未全达标)"
        best_label = f"`{snapshot.joint_best_run_code}`" if snapshot.joint_best_run_code else "无"
        lines.append(
            f"- `joint_feasible`: **{jf_label}** | 最接近轮次：{best_label} "
            f"(`{snapshot.joint_must_met_count}/{snapshot.joint_must_total}` must 达标)"
        )
        if snapshot.joint_summary:
            lines.append(f"- 摘要：{snapshot.joint_summary}")
    elif snapshot.joint_summary:
        lines.append(f"- `joint_feasible`: **{snapshot.joint_feasible}** — {snapshot.joint_summary}")
    else:
        lines.append(f"- `joint_feasible`: **{snapshot.joint_feasible}** (未定义 must 目标)")
    lines.append("### 单项指标差距 (Target Gaps)")
    if snapshot.target_gaps:
        for gap in snapshot.target_gaps:
            status_icon = "MET" if gap.met else "GAP"
            best_part = (
                f"[{gap.best_run_code}] 实测 {gap.best_value_display}"
                if gap.best_run_code and gap.best_value_display
                else "暂无实测数据"
            )
            lines.append(
                f"- [{status_icon}] `{gap.property_name_std}` 目标 `{gap.target_display}` "
                f"({gap.priority})：{best_part} — {gap.status_note}"
            )
    else:
        lines.append("- 未定义量化目标指标。")

    lines.extend(["", "## 2. 课题历史变量规律与避坑红线"])
    if snapshot.lineage_deltas:
        lines.append("### 父子实验变化（Lineage Deltas）")
        for delta in snapshot.lineage_deltas:
            parts: list[str] = []
            if delta.formulation_changes:
                parts.append("配方: " + "; ".join(delta.formulation_changes))
            if delta.process_changes:
                parts.append("工艺: " + "; ".join(delta.process_changes))
            if delta.property_changes:
                parts.append("性能: " + "; ".join(delta.property_changes))
            detail = " | ".join(parts) if parts else "无显著差异"
            lines.append(
                f"- `[{delta.parent_run_code} -> {delta.child_run_code}]` ({delta.child_status}): {detail}"
            )
    else:
        lines.append("- 暂无父子迭代对比。")

    if snapshot.redlines:
        lines.append("### 失败与避坑红线（Redlines）")
        for redline in snapshot.redlines:
            cat = f" [{redline.failure_category}]" if redline.failure_category else ""
            hint_parts: list[str] = []
            if redline.formulation_hint:
                hint_parts.append(f"配方={redline.formulation_hint}")
            if redline.process_hint:
                hint_parts.append(f"工艺={redline.process_hint}")
            hint = f" ({'; '.join(hint_parts)})" if hint_parts else ""
            lines.append(
                f"- **{redline.severity.upper()}** `[{redline.run_code}]`{cat}: "
                f"{redline.summary_text}{hint}"
            )
    else:
        lines.append("- 暂无 blocker/warning 红线记录。")

    lines.extend(["", "## 3. 外部公开文献参考"])
    if literature_refs:
        for ref in literature_refs:
            fname = f" ({ref.file_name})" if ref.file_name else ""
            excerpt = ref.excerpt.strip().replace("\n", " ")
            lines.append(
                f"- `[外部文献|{ref.doc_id}|{ref.block_id}|p.{ref.page_no}]`{fname}: {excerpt}"
            )
    else:
        lines.append("- 暂无外部公开文献检索结果。")

    lines.extend(["", "## 4. 约束条件"])
    if snapshot.constraints:
        for key, value in sorted(snapshot.constraints.items()):
            lines.append(f"- `{key}`: `{value}`")
    else:
        lines.append("- 无显式约束配置。")

    if doe_recommendation is not None:
        lines.extend(["", render_doe_markdown_section(doe_recommendation)])

    return "\n".join(lines)


def advise_next_experiment(
    snapshot: ProjectAnalysisSnapshot,
    query: str,
    *,
    literature_search_fn: LiteratureSearchFn | None = None,
    synthesize_fn: AdvisorSynthesizeFn | None = None,
    on_snapshot: Callable[[ProjectAnalysisSnapshot, DoeRecommendation], None] | None = None,
    on_literature: Callable[[list[ExternalLiteratureRef]], None] | None = None,
    on_token: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> ExperimentAdviseResult:
    """Run Mode D dual-source experiment guidance with deterministic guardrails."""

    if snapshot.run_count == 0:
        return ExperimentAdviseResult(
            project_code=snapshot.project_code,
            query=query,
            mode="D",
            abstained=True,
            abstention_reason="no_experiment_runs",
            proposal_text="ABSTAIN: no experiment runs recorded for this project yet.",
            snapshot=snapshot,
        )

    doe = generate_doe_recommendation(snapshot)
    if on_snapshot is not None:
        with suppress(Exception):
            on_snapshot(snapshot, doe)

    if cancel_event is not None and cancel_event.is_set():
        return ExperimentAdviseResult(
            project_code=snapshot.project_code,
            query=query,
            mode="D",
            abstained=True,
            abstention_reason="cancelled",
            proposal_text="ABSTAIN: request cancelled.",
            snapshot=snapshot,
            doe_recommendation=doe,
        )

    refs: list[ExternalLiteratureRef] = []
    if literature_search_fn is not None:
        seen_ref_keys: set[tuple[str, str]] = set()
        for search_query in build_external_literature_queries(snapshot, query):
            if cancel_event is not None and cancel_event.is_set():
                break
            try:
                batch = list(literature_search_fn(search_query))
            except Exception as exc:  # noqa: BLE001 - degrade gracefully if external literature search fails
                logger.warning("Mode D external literature search failed for query=%r: %s", search_query, exc)
                continue
            for ref in batch:
                ref_key = (ref.doc_id, ref.block_id)
                if ref_key in seen_ref_keys:
                    continue
                seen_ref_keys.add(ref_key)
                refs.append(ref)

    if on_literature is not None:
        with suppress(Exception):
            on_literature(refs)

    if cancel_event is not None and cancel_event.is_set():
        return ExperimentAdviseResult(
            project_code=snapshot.project_code,
            query=query,
            mode="D",
            abstained=True,
            abstention_reason="cancelled",
            proposal_text="ABSTAIN: request cancelled.",
            snapshot=snapshot,
            literature_refs=refs,
            doe_recommendation=doe,
        )

    brief = render_deterministic_snapshot_brief(snapshot, refs, doe_recommendation=doe)

    def _emit_token(delta: str) -> None:
        if not delta or on_token is None:
            return
        if cancel_event is not None and cancel_event.is_set():
            return
        with suppress(Exception):
            on_token(delta)

    if synthesize_fn is not None:
        user_prompt = (
            f"用户问题：{query.strip()}\n\n"
            f"请基于以下课题内部实验快照与外部公开文献片段生成下一轮对照实验建议。\n\n"
            f"{brief}"
        )
        synth_kwargs: dict[str, Any] = {}
        accepts_token = _accepts_kwarg(synthesize_fn, "on_token")
        if accepts_token and on_token is not None:
            synth_kwargs["on_token"] = _emit_token
        if _accepts_kwarg(synthesize_fn, "cancel_event") and cancel_event is not None:
            synth_kwargs["cancel_event"] = cancel_event
        proposal_text = synthesize_fn(_MODE_D_SYSTEM_PROMPT, user_prompt, **synth_kwargs)
        if cancel_event is not None and cancel_event.is_set():
            return ExperimentAdviseResult(
                project_code=snapshot.project_code,
                query=query,
                mode="D",
                abstained=True,
                abstention_reason="cancelled",
                proposal_text="ABSTAIN: request cancelled.",
                snapshot=snapshot,
                literature_refs=refs,
                doe_recommendation=doe,
            )
        if not accepts_token:
            _emit_token(proposal_text)
    else:
        proposal_text = brief
        _emit_token(proposal_text)

    warnings = audit_proposal_guardrails(
        proposal_text,
        snapshot,
        literature_refs=refs,
    )

    return ExperimentAdviseResult(
        project_code=snapshot.project_code,
        query=query,
        mode="D",
        abstained=False,
        abstention_reason=None,
        proposal_text=proposal_text,
        snapshot=snapshot,
        literature_refs=refs,
        guardrail_warnings=warnings,
        doe_recommendation=doe,
    )
