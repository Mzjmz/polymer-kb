"""Mode D dual-source experiment advisor and deterministic guardrails (Wave 6 Track 3)."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.experiments.models import (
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
_TEMP_RE = re.compile(r"(?<!\d)(\d{2,3}(?:\.\d+)?)\s*(?:°C|℃)")
_DELTA_PREFIX_RE = re.compile(
    r"(?:[+\-−±~～–—]|->|→|至|\bto\b|增加|减少|提高|降低|上调|下调)\s*$",
    re.IGNORECASE,
)
_RANGE_SUFFIX_RE = re.compile(
    r"^\s*(?:~|～|–|—|->|→|-|\bto\b|至)\s*\d+",
    re.IGNORECASE,
)
_NON_RECIPE_LINE_RE = re.compile(
    r"(?:红线|blocker|warning|禁用|禁止|避免|切勿|失败|redline|avoid|do not|不得重复)",
    re.IGNORECASE,
)
_TEMP_SKIP_PREFIX_RE = re.compile(
    r"(?:不超过|不得超过|禁止超过|上限|限制|低于|小于|<=|≤|<|\bmax\b|\blimit\b|\bnot\s+exceed\b|\bbelow\b|\bunder\b|历史|红线|失败|分解温度)",
    re.IGNORECASE,
)
_FABRICATED_PRED_ZH_RE = re.compile(
    r"(?:预计|预测|预期|将会?|可精确|将精确|必然|保证)[^。；\n]{0,18}?(?:达到|升至|提升至|提高到|降到|降至|保持在)\s*(?![<>]=?|[≤≥])(\d+(?:\.\d+)?)\s*(MPa|GPa|kJ/m²|kJ/m2|J/m|%|°C|℃|g/cm³|g/cm3|ppm/K)",
    re.IGNORECASE,
)
_FABRICATED_PRED_EN_RE = re.compile(
    r"(?:will\s+(?:precisely\s+|exactly\s+)?(?:achieve|reach|hit|attain)|predicted\s+(?:\w+\s+){0,3}(?:of|at|is|=|to\s+be)|expected\s+to\s+(?:precisely\s+|exactly\s+)?(?:achieve|reach|hit))\s*(?![<>]=?|[≤≥])(\d+(?:\.\d+)?)\s*(MPa|GPa|kJ/m²|kJ/m2|J/m|%|°C|℃|g/cm³|g/cm3|ppm/K)",
    re.IGNORECASE,
)
_BLOCKER_TOKEN_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9_/-]*)\s+(\d+(?:\.\d+)?)\s*(wt%|phr|mol%|vol%|g)",
    re.IGNORECASE,
)
_NEGATION_LINE_RE = re.compile(
    r"(?:避免|禁止|切勿|不再|避开|不可|严禁|红线|blocker|warning|redline|avoid|do\s+not|never|历史上|曾导致|导致.*失败)",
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
    "pet",
    "pbt",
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

_INTERNAL_QUERY_NOISE_RE = re.compile(
    r"(?:"
    r"\bRun[-\s]?\d+\b"
    r"|第\s*\d+\s*轮|前\s*\d+\s*轮|\d+\s*组对照实验方案"
    r"|请?结合本课题[^，。,.;；]*"
    r"|给出[^，。,.;；]*方案[^，。,.;；]*"
    r"|与风险提示|红线|梯度数据"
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

    # Prefer unmet targets first; if all targets are met, fall back to top priority targets.
    unmet_props: list[str] = []
    for gap in snapshot.target_gaps:
        if not gap.met and gap.property_name_std not in unmet_props:
            unmet_props.append(gap.property_name_std)
        if len(unmet_props) >= 3:
            break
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

    return " ".join(parts).strip()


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
    return any(tok in lowered for tok in matrix_tokens if tok)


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


def _audit_wt_sum(
    proposal_text: str,
    matrix_tokens: set[str],
) -> list[ProposalGuardrailWarning]:
    warnings: list[ProposalGuardrailWarning] = []
    seen_sigs: set[tuple[str, float]] = set()

    def _check_amounts(label: str, text: str, amounts: list[float]) -> None:
        if len(amounts) < 2 or not _has_matrix_mention(text, matrix_tokens):
            return
        total = round(sum(amounts), 2)
        if abs(total - 100.0) <= 0.5:
            return
        sig = (label, total)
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

    blocks: list[tuple[str, list[str]]] = []
    current_label = "proposal"
    current_lines: list[str] = []
    for raw_line in proposal_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _SCHEME_HEADING_RE.match(line):
            if current_lines:
                blocks.append((current_label, current_lines))
            current_label = line.lstrip("#").strip("* ").strip()[:48] or "scheme"
            current_lines = [line]
        else:
            current_lines.append(line)
    if current_lines:
        blocks.append((current_label, current_lines))

    non_recipe_heading = re.compile(
        r"红线|redline|历史规律|进度与目标|目标差距|风险提示|验证测试|verification",
        re.IGNORECASE,
    )
    for label, lines in blocks:
        if non_recipe_heading.search(label):
            continue
        single_component_amounts: list[float] = []
        single_component_text: list[str] = []
        for line in lines:
            if _NON_RECIPE_LINE_RE.search(line):
                continue
            if "->" in line or "→" in line:
                continue
            amounts = _extract_wt_amounts(line)
            if len(amounts) >= 2:
                line_label = label if label != "proposal" else line[:40].strip()
                _check_amounts(line_label, line, amounts)
            elif len(amounts) == 1 and (_SCHEME_LINE_RE.match(line) or ":" in line or "：" in line):
                single_component_amounts.append(amounts[0])
                single_component_text.append(line)
        if len(single_component_amounts) >= 2:
            combined_text = " ".join(single_component_text)
            _check_amounts(label, combined_text, single_component_amounts)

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
    for match in _TEMP_RE.finditer(proposal_text):
        temp = float(match.group(1))
        start = match.start()
        prefix = proposal_text[max(0, start - 16) : start]
        if _TEMP_SKIP_PREFIX_RE.search(prefix):
            continue
        for key, limit in limits:
            if temp > limit and (key, temp) not in seen:
                seen.add((key, temp))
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


def _audit_redline_overlap(
    proposal_text: str,
    snapshot: ProjectAnalysisSnapshot,
    matrix_tokens: set[str],
) -> list[ProposalGuardrailWarning]:
    blocker_redlines = [r for r in snapshot.redlines if r.severity == "blocker"]
    if not blocker_redlines:
        return []

    non_failed_tokens: set[tuple[str, float, str]] = set()
    for run in snapshot.runs:
        if run.overall_status in ("failed", "aborted"):
            continue
        for comp in run.formulation:
            non_failed_tokens.add(
                (comp.material_name.strip().lower(), round(float(comp.amount_value), 4), comp.amount_unit.lower())
            )

    warnings: list[ProposalGuardrailWarning] = []
    seen_tokens: set[str] = set()

    positive_lines = [
        line.strip()
        for line in proposal_text.splitlines()
        if line.strip() and not _NEGATION_LINE_RE.search(line)
    ]

    for redline in blocker_redlines:
        for mat, amt, unit in _BLOCKER_TOKEN_RE.findall(redline.formulation_hint):
            if mat.lower() in matrix_tokens:
                continue
            if (mat.lower(), round(float(amt), 4), unit.lower()) in non_failed_tokens:
                continue
            token_label = f"{mat} {amt} {unit}"
            key = token_label.lower()
            if key in seen_tokens:
                continue
            token_re = re.compile(
                rf"(?<![A-Za-z0-9]){re.escape(mat)}[\s:=：]*{re.escape(amt)}\s*{re.escape(unit)}",
                re.IGNORECASE,
            )
            if any(token_re.search(line) for line in positive_lines):
                seen_tokens.add(key)
                warnings.append(
                    ProposalGuardrailWarning(
                        code="redline_overlap_warning",
                        severity="warning",
                        message=(
                            f"Proposal repeats blocker formulation token '{token_label}' "
                            f"associated with failed run [{redline.run_code}]: {redline.summary_text}"
                        ),
                    )
                )

    if not warnings:
        lowered = proposal_text.lower()
        addressed = any(
            marker in lowered
            for marker in ("红线", "避坑", "blocker", "避免", "avoid", "redline")
        ) or any(r.run_code.lower() in lowered for r in blocker_redlines)
        if not addressed:
            codes = ", ".join(sorted({r.run_code for r in blocker_redlines}))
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


def audit_proposal_guardrails(
    proposal_text: str,
    snapshot: ProjectAnalysisSnapshot,
) -> list[ProposalGuardrailWarning]:
    """Deterministically audit Mode D proposal text for physical, constraint, and epistemic hazards."""

    matrix_tokens = _matrix_tokens(snapshot)
    warnings: list[ProposalGuardrailWarning] = []
    warnings.extend(_audit_wt_sum(proposal_text, matrix_tokens))
    warnings.extend(_audit_temp_constraints(proposal_text, snapshot))
    warnings.extend(_audit_fabricated_predictions(proposal_text))
    warnings.extend(_audit_redline_overlap(proposal_text, snapshot, matrix_tokens))
    return warnings


def render_deterministic_snapshot_brief(
    snapshot: ProjectAnalysisSnapshot,
    literature_refs: Sequence[ExternalLiteratureRef],
) -> str:
    """Render a concise deterministic Markdown brief of project state and public literature."""

    lines: list[str] = [
        f"# 课题快照：{snapshot.title} (`{snapshot.project_code}`)",
        f"- 聚合物体系：`{snapshot.polymer_family}` | 状态：`{snapshot.status}` | 实验轮次：{snapshot.run_count}",
        "",
        "## 1. 当前课题进度与目标差距",
    ]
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

    return "\n".join(lines)


def advise_next_experiment(
    snapshot: ProjectAnalysisSnapshot,
    query: str,
    *,
    literature_search_fn: LiteratureSearchFn | None = None,
    synthesize_fn: AdvisorSynthesizeFn | None = None,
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

    refs: list[ExternalLiteratureRef] = []
    if literature_search_fn is not None:
        search_query = build_external_literature_query(snapshot, query)
        try:
            refs = list(literature_search_fn(search_query))
        except Exception:  # noqa: BLE001 - degrade gracefully if external literature search fails
            refs = []

    brief = render_deterministic_snapshot_brief(snapshot, refs)

    if synthesize_fn is not None:
        user_prompt = (
            f"用户问题：{query.strip()}\n\n"
            f"请基于以下课题内部实验快照与外部公开文献片段生成下一轮对照实验建议。\n\n"
            f"{brief}"
        )
        proposal_text = synthesize_fn(_MODE_D_SYSTEM_PROMPT, user_prompt)
    else:
        proposal_text = brief

    warnings = audit_proposal_guardrails(proposal_text, snapshot)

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
    )
