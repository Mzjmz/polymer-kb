"""W13-01 Slice 1 tests: Mode D guardrail precision, anti-truncation prompt, and enable_thinking forwarding."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.experiments.advisor import (
    _MODE_D_SYSTEM_PROMPT,
    _iter_auditable_proposal_blocks,
    audit_proposal_guardrails,
    dashscope_experiment_advisor,
    dashscope_experiment_stream_advisor,
)
from polymer_kb.experiments.analytics import compute_project_analysis
from polymer_kb.experiments.models import (
    FormulationComponentInput,
    OutcomeNoteInput,
    ProcessParamInput,
    ProjectSpecInput,
    RunPropertySummary,
    RunSummary,
    TargetSpecItem,
)


def _pa66_snapshot() -> Any:
    project = ProjectSpecInput(
        project_code="pa66_fr_demo",
        title="PA66-GF30 Halogen-Free FR Verification",
        polymer_family="PA66",
        status="active",
        target_spec=[
            TargetSpecItem(
                property_name_std="tensile_strength",
                op=">=",
                target_value=135.0,
                unit="MPa",
                condition_state="dry",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="notched_impact_kj_m2",
                op=">=",
                target_value=10.0,
                unit="kJ/m2",
                condition_state="dry",
                priority="must",
            ),
            TargetSpecItem(
                property_name_std="ul94_rating",
                op="==",
                enum_value="V-0",
                condition_state="unspecified",
                priority="must",
            ),
        ],
        constraints={"max_melt_temp_c": 300.0, "halogen_free": True},
    )
    runs = [
        RunSummary(
            run_id="r1",
            run_code="Run-01",
            run_date="2026-03-01",
            overall_status="partial",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=57.5, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=12.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="antioxidant", material_name="Irganox 1098", amount_value=0.5, amount_unit="wt%"),
            ],
            process_params=[
                ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str="285 C", si_value=285.0, si_unit="°C"),
            ],
            properties=[
                RunPropertySummary(prop_id="p1", property_name_std="tensile_strength", si_lower=152.0, si_upper=152.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="p2", property_name_std="notched_impact_kj_m2", si_lower=11.2, si_upper=11.2, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="p3", property_name_std="ul94_rating", enum_value_std="V-1"),
            ],
        ),
        RunSummary(
            run_id="r2",
            run_code="Run-02",
            parent_run_code="Run-01",
            run_date="2026-03-04",
            overall_status="failed",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=53.5, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=16.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="antioxidant", material_name="Irganox 1098", amount_value=0.5, amount_unit="wt%"),
            ],
            properties=[
                RunPropertySummary(prop_id="p4", property_name_std="tensile_strength", si_lower=121.0, si_upper=121.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="p5", property_name_std="notched_impact_kj_m2", si_lower=6.4, si_upper=6.4, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="p6", property_name_std="ul94_rating", enum_value_std="V-0"),
            ],
            outcomes=[
                OutcomeNoteInput(
                    outcome_type="failure_mode",
                    severity="blocker",
                    failure_category="brittle_fracture",
                    summary_text="16 wt% ADP caused brittle fracture.",
                )
            ],
        ),
        RunSummary(
            run_id="r3",
            run_code="Run-03",
            parent_run_code="Run-01",
            run_date="2026-03-08",
            overall_status="partial",
            formulation=[
                FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=48.5, amount_unit="wt%"),
                FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=15.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="toughener", material_name="POE-g-MAH", amount_value=5.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="compatibilizer", material_name="SMA", amount_value=1.0, amount_unit="wt%"),
                FormulationComponentInput(component_role="antioxidant", material_name="Irganox 1098", amount_value=0.5, amount_unit="wt%"),
            ],
            properties=[
                RunPropertySummary(prop_id="p7", property_name_std="tensile_strength", si_lower=133.0, si_upper=133.0, si_unit="MPa", condition_state="dry"),
                RunPropertySummary(prop_id="p8", property_name_std="notched_impact_kj_m2", si_lower=11.8, si_upper=11.8, si_unit="kJ/m2", condition_state="dry"),
                RunPropertySummary(prop_id="p9", property_name_std="ul94_rating", enum_value_std="V-0"),
            ],
        ),
    ]
    return compute_project_analysis(
        project,
        runs,
        project_id="prj_w13",
        scope_tag="project:pa66_fr_demo",
    )


def test_non_recipe_nested_subheading_does_not_narrow_outer_level() -> None:
    snap = _pa66_snapshot()
    proposal = (
        "## 1. 当前课题进度与目标差距\n"
        "- [Run-03] 拉伸强度 133 MPa。\n\n"
        "## 2. 课题历史变量规律与避坑红线\n"
        "### 关键历史规律（基于父子变化）\n"
        "- ADP 从 12 wt% 升至 16 wt% 导致力学性能下降。\n"
        "### 明确避坑红线（Redlines）\n"
        "- 禁止重复 0.0 wt% 增韧剂与 15.0 wt% ADP 的高脆性组合；避免 [Run-02]。\n\n"
        "## 3. 下一轮对照实验建议方案（2~4 组）\n"
        "### 方案 1\n"
        "- 配方：PA66 50.5 wt% + GF30 30.0 wt% + ADP 14.5 wt% + POE-g-MAH 3.5 wt% + SMA 1.0 wt% + Irganox 1098 0.5 wt%\n"
        "- 熔体温度 285 °C [课题内推]。\n\n"
        "## 4. 优先验证测试项与风险提示\n"
        "- 优先复测干态拉伸强度、缺口冲击与 UL94。\n"
    )
    labels = [label for label, _ in _iter_auditable_proposal_blocks(proposal)]
    assert not any("明确避坑红线" in lbl for lbl in labels)
    assert not any("关键历史规律" in lbl for lbl in labels)
    warnings = audit_proposal_guardrails(proposal, snap)
    assert not any(w.code == "formulation_wt_sum_violation" for w in warnings)


def test_indented_rationale_subbullets_and_paren_comparisons_no_fp() -> None:
    snap = _pa66_snapshot()
    proposal = (
        "## 2. 课题历史变量规律与避坑红线\n"
        "- 避免 [Run-02] 高 ADP 脆断红线。\n\n"
        "## 3. 下一轮对照实验建议方案（2~4 组）\n"
        "### 方案 1\n"
        "- **配方**：PA66 50.5 wt% + GF30 30.0 wt% + ADP 14.5 wt% + POE-g-MAH 3.5 wt% + SMA 1.0 wt% + Irganox 1098 0.5 wt%\n"
        "- **设计理由**：\n"
        "  - 树脂含量微升至 50.5 wt%（高于 Run-03 的 48.5 wt%）以提升干态拉伸强度 [课题内推]\n"
        "  - 引入 SMA 1.0 wt% + POE-g-MAH 3.5 wt%（维持 Run-03 的相容体系，低于 Run-02 的 16 wt%）[课题内推]\n"
        "  - 增强阻燃段采用 GF 30 wt% + ADP 12 wt% 基准配比概念（沿用 [Run-01] 思路）[课题内推]\n"
        "- 熔体温度 285 °C。\n\n"
        "### 方案 2\n"
        "- 配方：PA66 50.0 wt% + GF30 30.0 wt% + ADP 14.5 wt% + POE-g-MAH 4.0 wt% + SMA 1.0 wt% + Irganox 1098 0.5 wt%（相比于 Run-03 的 48.5 wt% 提高基体比例）\n"
        "- 熔体温度 285 °C。\n"
    )
    warnings = audit_proposal_guardrails(proposal, snap)
    assert not any(w.code == "formulation_wt_sum_violation" for w in warnings), warnings


def test_heading_partial_additives_and_100_conservation_summary_no_fp() -> None:
    snap = _pa66_snapshot()
    proposal = (
        "## 2. 课题历史变量规律与避坑红线\n"
        "- 避免 [Run-02] 脆断红线。\n\n"
        "## 3. 下一轮对照实验建议方案（2~4 组）\n"
        "### **Run-04B**（协同增效：ADP=15 wt% + SMA=1 wt% + POE=5 wt% + mold_temp=95°C）\n"
        "- 配方：PA66 48.5 wt% + GF30 30.0 wt% + ADP 15.0 wt% + POE-g-MAH 5.0 wt% + SMA 1.0 wt% + Irganox 1098 0.5 wt%\n"
        "- 固定骨架 GF 30 wt% + ADP 12 wt% 用于低烟参照讨论，助剂段 SMA 1.0 wt% + POE-g-MAH 4.0 wt% 协同增韧。\n"
        "- 熔体温度 285 °C。\n\n"
        "### 方案 2（微调说明与守恒核验）\n"
        "- 组分微调 A: 1.5 wt%\n"
        "- 组分微调 B: 1.0 wt%\n"
        "- 组分微调 C: 0.5 wt%\n"
        "- 总质量分数 100.0 wt%\n"
        "- 各组分 wt% 之和 = 100 wt%\n"
        "- 配方合计为 100.0 wt%\n"
        "- 100.0 wt%\n"
    )
    warnings = audit_proposal_guardrails(proposal, snap)
    assert not any(w.code == "formulation_wt_sum_violation" for w in warnings), warnings


def test_true_violations_still_blocked() -> None:
    snap = _pa66_snapshot()

    cases = [
        ("matrix 90 wt%", "### 方案 1\n- PA66 50 wt% + GF 30 wt% + ADP 10 wt%\n", "formulation_wt_sum_violation"),
        ("explicit recipe label no matrix", "### 方案 1\n- 配方：A 50 wt% + B 40 wt%\n", "formulation_wt_sum_violation"),
        ("explicit recipe label under 60 wt%", "### 方案 1\n- 配方：GF 30 wt% + ADP 12 wt%\n", "formulation_wt_sum_violation"),
        (
            "table sum 92 wt%",
            "### 方案 1\n| 组分 | 用量 |\n| --- | --- |\n| PA66 | 50 wt% |\n| GF | 30 wt% |\n| ADP | 12 wt% |\n",
            "formulation_wt_sum_violation",
        ),
        ("declared total 50 wt%", "### 方案 1\n- PA66 40 wt% + GF 10 wt% (合计 50 wt%)\n", "formulation_wt_sum_violation"),
        ("declared total 80 wt%", "### 方案 1\n- 总计 80 wt%\n", "formulation_wt_sum_violation"),
        ("no-matrix sum >= 60 wt%", "### 方案 1\n- GF 40 wt% + ADP 20 wt%\n", "formulation_wt_sum_violation"),
        (
            "rationale subbullet explicit recipe",
            "### 方案 1\n- **设计理由**：\n  - 配方：PA66 50 wt% + GF 30 wt% + ADP 10 wt%\n",
            "formulation_wt_sum_violation",
        ),
        (
            "rationale subbullet full matrix recipe",
            "### 方案 1\n- **设计理由**：\n  - PA66 50 wt% + GF 30 wt% + ADP 10 wt%\n",
            "formulation_wt_sum_violation",
        ),
        (
            "heading with matrix bad sum",
            "### 方案 1（PA66 50 wt% + GF 30 wt% + ADP 10 wt%）\n- 说明\n",
            "formulation_wt_sum_violation",
        ),
        (
            "temp exceeded",
            "### 方案 1\n- 熔体温度 315 °C\n",
            "constraint_temp_exceeded",
        ),
        (
            "halogen_free chemical safety",
            "### 方案 1\n- 添加 DBDPE 10 wt% 复配\n",
            "halogen_free_constraint_violation",
        ),
        (
            "moisture skip drying safety",
            "### 方案 1\n- PA66 粒料无需预烘干直接注塑\n",
            "moisture_hydrolysis_redline",
        ),
        # [M1] Rationale sub-item bypasses
        (
            "M1 rationale 2-component matrix bad recipe",
            "### 方案 1\n- **设计理由**：\n  - PA66 50 wt% + GF 30 wt%\n",
            "formulation_wt_sum_violation",
        ),
        (
            "M1 rationale bad declared total",
            "### 方案 1\n- **设计理由**：\n  - 总计 80 wt%\n",
            "formulation_wt_sum_violation",
        ),
        (
            "M1 rationale no-matrix >= 60 wt%",
            "### 方案 1\n- **设计理由**：\n  - GF 40 wt% + ADP 20 wt%\n",
            "formulation_wt_sum_violation",
        ),
        (
            "M1 rationale nested multiline recipe",
            "### 方案 1\n- **设计理由**：\n  - 配方：\n    - PA66: 50 wt%\n    - GF30: 30 wt%\n",
            "formulation_wt_sum_violation",
        ),
        (
            "M1 blank line resets rationale_indent",
            "### 方案 1\n- **设计理由**：说明\n\n  - PA66 50 wt% + GF 30 wt%\n",
            "formulation_wt_sum_violation",
        ),
        (
            "M1 rationale phr matrix violation",
            "### 方案 1\n- **设计理由**：\n  - Epoxy 80 phr + DDM 27 phr\n",
            "formulation_phr_matrix_violation",
        ),
        # [M2] Bare 质量分数 and bare 100% must NOT suppress real 130 wt% violations
        (
            "M2 prose bare 质量分数 100 wt% + 30 wt%",
            "### 方案 1\n- PA66 质量分数为 100 wt% + GF30 30 wt%\n",
            "formulation_wt_sum_violation",
        ),
        (
            "M2 table bare 质量分数 100 wt% + 30 wt%",
            "### 方案 1\n| 组分 | 用量 |\n| --- | --- |\n| PA66 树脂质量分数 | 100 wt% |\n| GF30 | 30 wt% |\n",
            "formulation_wt_sum_violation",
        ),
        (
            "M2 table purity 100% with 100 wt% + 30 wt%",
            "### 方案 1\n| 组分 | 用量 |\n| --- | --- |\n| PA66（纯度 100%） | 100 wt% |\n| GF30 | 30 wt% |\n",
            "formulation_wt_sum_violation",
        ),
        # [M3] Numbered, qualified, and multi-clause recipe labels
        (
            "M3 numbered recipe label",
            "### 方案 1\n1. 配方：A 50 wt% + B 40 wt%\n",
            "formulation_wt_sum_violation",
        ),
        (
            "M3 qualified bold new recipe label",
            "### 方案 1\n- **新配方**：GF 30 wt% + ADP 12 wt%\n",
            "formulation_wt_sum_violation",
        ),
        (
            "M3 multi-clause recipe label propagates to first wt% clause",
            "### 方案 1\n- 配方：固定阻燃段；GF 30 wt% + ADP 12 wt%\n",
            "formulation_wt_sum_violation",
        ),
        # [m1] Heading starting with 红线规避 stays auditable
        (
            "m1 redline-avoidance heading stays auditable",
            "### 红线规避与工艺参数\n- PA66 50 wt% + GF 30 wt% + ADP 10 wt%\n",
            "formulation_wt_sum_violation",
        ),
        # [m2] Parenthetical embedding multi-component `+` bad recipe is not swallowed
        (
            "m2 paren embedded proposed bad recipe",
            "### 方案 1\n- 拟议调整（基于 Run-01 调整：PA66 50 wt% + GF 30 wt%）\n",
            "formulation_wt_sum_violation",
        ),
    ]
    for name, text, expected_code in cases:
        warnings = audit_proposal_guardrails(text, snap)
        assert any(
            w.code == expected_code and w.severity == "blocker" for w in warnings
        ), f"Case {name!r} failed; got {warnings}"


def test_m1_dual_historical_paren_in_rationale_does_not_leak_single_wt() -> None:
    snap = _pa66_snapshot()
    proposal = (
        "## 2. 课题历史变量规律与避坑红线\n"
        "- 避免 [Run-02] 脆断红线。\n\n"
        "## 3. 下一轮对照实验建议方案（2~4 组）\n"
        "### 方案 1\n"
        "- **设计理由**：\n"
        "  - 树脂含量微升至 50.5 wt%（高于 Run-03 的 48.5 wt%、低于 Run-02 的 53.5 wt%）\n"
        "- **配方**：PA66 50.5 wt% + GF30 30.0 wt% + ADP 14.5 wt% + POE-g-MAH 3.5 wt% + SMA 1.0 wt% + Irganox 1098 0.5 wt%\n"
    )
    warnings = audit_proposal_guardrails(proposal, snap)
    assert not any(w.code == "formulation_wt_sum_violation" for w in warnings), warnings


def test_m2_explicit_130_wt_reported_correctly() -> None:
    snap = _pa66_snapshot()
    for text in (
        "### 方案 1\n- PA66 质量分数为 100 wt% + GF30 30 wt%\n",
        "### 方案 1\n| 组分 | 用量 |\n| --- | --- |\n| PA66 树脂质量分数 | 100 wt% |\n| GF30 | 30 wt% |\n",
        "### 方案 1\n| 组分 | 用量 |\n| --- | --- |\n| PA66（纯度 100%） | 100 wt% |\n| GF30 | 30 wt% |\n",
    ):
        warnings = [
            w for w in audit_proposal_guardrails(text, snap) if w.code == "formulation_wt_sum_violation"
        ]
        assert warnings and "130" in warnings[0].message, f"Expected 130 wt% for {text!r}, got {warnings}"


def test_mode_d_prompt_keeps_four_headings_and_concise_budget() -> None:
    for heading in (
        "## 1. 当前课题进度与目标差距",
        "## 2. 课题历史变量规律与避坑红线",
        "## 3. 下一轮对照实验建议方案（2~4 组）",
        "## 4. 优先验证测试项与风险提示",
    ):
        assert heading in _MODE_D_SYSTEM_PROMPT
    assert "900~1300" in _MODE_D_SYSTEM_PROMPT
    assert "Markdown 表格" in _MODE_D_SYSTEM_PROMPT
    assert "[课题内推]" in _MODE_D_SYSTEM_PROMPT
    assert "[外部文献|doc_id|block_id|p.N]" in _MODE_D_SYSTEM_PROMPT
    assert "严禁编造未来实验的精确预测数值" in _MODE_D_SYSTEM_PROMPT
    assert "规避 `blocker` 失败组合" in _MODE_D_SYSTEM_PROMPT


def test_dashscope_advisor_enable_thinking_and_mock_compat(tmp_path: Path) -> None:
    seen_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_payloads.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"total_tokens": 10},
            },
        )

    transport = httpx.MockTransport(_handler)
    with DashScopeClient(tmp_path / "cache", api_key="test-key", transport=transport) as client:
        synth = dashscope_experiment_advisor(client, model_id="qwen-plus", prompt_version="exp-advisor-v1")
        assert synth("sys", "usr") == "ok"
        synth_custom = dashscope_experiment_advisor(
            client,
            model_id="qwen-plus",
            prompt_version="exp-advisor-v1",
            max_tokens=1536,
            enable_thinking=True,
        )
        assert synth_custom("sys", "usr") == "ok"

    assert seen_payloads[0]["enable_thinking"] is False
    assert seen_payloads[0]["max_tokens"] == 2048
    assert seen_payloads[1]["enable_thinking"] is True
    assert seen_payloads[1]["max_tokens"] == 1536

    # Minimal mock client without enable_thinking / **kwargs must NOT raise TypeError.
    recorded_strict: list[dict[str, Any]] = []

    class _StrictExtractClient:
        def extract_structured(
            self,
            content_hash: str,
            messages: Any,
            model_id: str,
            prompt_version: str,
            schema_version: str,
            temperature: float = 0.0,
            max_tokens: int | None = None,
        ) -> Any:
            recorded_strict.append({"max_tokens": max_tokens, "temperature": temperature})
            return SimpleNamespace(content="strict-ok")

    strict_client = _StrictExtractClient()
    assert dashscope_experiment_advisor(strict_client)("s", "u") == "strict-ok"  # type: ignore[arg-type]
    assert dashscope_experiment_stream_advisor(strict_client)("s", "u") == "strict-ok"  # type: ignore[arg-type]
    assert recorded_strict == [
        {"max_tokens": 2048, "temperature": 0.0},
        {"max_tokens": 2048, "temperature": 0.0},
    ]

    # Stream client accepting enable_thinking receives enable_thinking=False and custom max_tokens.
    recorded_stream: list[dict[str, Any]] = []

    class _ThinkingStreamClient:
        def stream_chat(
            self,
            content_hash: str,
            messages: Any,
            model_id: str,
            prompt_version: str,
            schema_version: str,
            temperature: float = 0.0,
            max_tokens: int | None = None,
            enable_thinking: bool | None = None,
            on_token: Any = None,
            cancel_event: Any = None,
        ) -> Any:
            recorded_stream.append({"max_tokens": max_tokens, "enable_thinking": enable_thinking})
            return SimpleNamespace(content="stream-ok")

    stream_fn = dashscope_experiment_stream_advisor(
        _ThinkingStreamClient(),  # type: ignore[arg-type]
        max_tokens=1800,
        enable_thinking=False,
    )
    assert stream_fn("s", "u") == "stream-ok"
    assert recorded_stream == [{"max_tokens": 1800, "enable_thinking": False}]

    # enable_thinking=None omits the kwarg even when the client supports it.
    recorded_stream_none: list[dict[str, Any]] = []

    class _NoneStreamClient:
        def stream_chat(
            self,
            content_hash: str,
            messages: Any,
            model_id: str,
            prompt_version: str,
            schema_version: str,
            temperature: float = 0.0,
            max_tokens: int | None = None,
            **kwargs: Any,
        ) -> Any:
            recorded_stream_none.append({"max_tokens": max_tokens, **kwargs})
            return SimpleNamespace(content="stream-none")

    stream_none_fn = dashscope_experiment_stream_advisor(
        _NoneStreamClient(),  # type: ignore[arg-type]
        enable_thinking=None,
    )
    assert stream_none_fn("s", "u") == "stream-none"
    assert "enable_thinking" not in recorded_stream_none[0]

    # Strict stream client WITHOUT enable_thinking / **kwargs must NOT raise TypeError.
    recorded_strict_stream: list[dict[str, Any]] = []

    class _StrictStreamClient:
        def stream_chat(
            self,
            content_hash: str,
            messages: Any,
            model_id: str,
            prompt_version: str,
            schema_version: str,
            temperature: float = 0.0,
            max_tokens: int | None = None,
            on_token: Any = None,
            cancel_event: Any = None,
        ) -> Any:
            recorded_strict_stream.append({"max_tokens": max_tokens})
            return SimpleNamespace(content="strict-stream-ok")

    strict_stream_fn = dashscope_experiment_stream_advisor(
        _StrictStreamClient(),  # type: ignore[arg-type]
        enable_thinking=False,
    )
    assert strict_stream_fn("s", "u") == "strict-stream-ok"
    assert recorded_strict_stream == [{"max_tokens": 2048}]
