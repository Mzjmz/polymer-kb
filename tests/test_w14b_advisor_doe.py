"""Wave 14-B Slice B1 regression tests.

Covers:
1. Mode D Markdown table header column role awareness (rationale/meta vs recipe/unknown).
2. Chemical safety redlines: PVC same-sentence warning bypass fix, peroxide+amine/cobalt
   whole-block cross-line premix, epoxy 0.85–1.15 window, MDI/TDI+water, red phosphorus+water.
3. DoE / GP-MOBO math: observation noise variance, ARD anisotropic length-scales,
   formulation x process interactions, true log-space joint_pof acquisition, leak-free outer CV.
"""

from __future__ import annotations

import math
import time

import numpy as np
import pytest

from polymer_kb.experiments.advisor import (
    _classify_table_column_header,
    audit_chemical_safety_guardrails,
    audit_proposal_guardrails,
)
from polymer_kb.experiments.analytics import compute_project_analysis
from polymer_kb.experiments.doe import (
    Matern52GaussianProcess,
    _matern52_kernel,
    _score_gp_mobo_pool,
    _TargetMeta,
    generate_doe_recommendation,
)
from polymer_kb.experiments.models import (
    FormulationComponentInput,
    ProcessParamInput,
    ProjectAnalysisSnapshot,
    ProjectSpecInput,
    RunPropertySummary,
    RunSummary,
    TargetSpecItem,
)


def _make_snapshot(
    polymer_family: str = "PA66",
    *,
    constraints: dict[str, object] | None = None,
) -> ProjectAnalysisSnapshot:
    return ProjectAnalysisSnapshot(
        project_id="w14b_prj",
        project_code="w14b_test",
        title="W14-B Test Project",
        polymer_family=polymer_family,
        status="active",
        constraints=constraints or {},
        scope_tag="project:w14b_test",
    )


# ---------------------------------------------------------------------------
# 1. Markdown table header column role awareness
# ---------------------------------------------------------------------------


def test_table_header_role_classification_fail_closed() -> None:
    for hdr in (
        "设计理由",
        "依据",
        "调整说明",
        "备注",
        "风险提示",
        "警告",
        "阻燃机理",
        "预期效果",
        "参考文献",
        "来源",
        "分析",
        "注意事项",
        "Rationale",
        "Reason",
        "Notes",
        "Risk / Warning",
        "Basis / Evidence",
        "Mechanism",
        "Target / Goal",
        "Expected Effect",
        "Comment",
        "Source",
    ):
        assert _classify_table_column_header(hdr) == "rationale_or_meta", hdr

    for hdr in (
        "配方",
        "配方 (wt%)",
        "目标配方",
        "参考配方",
        "配方说明",
        "配方分析",
        "投料",
        "添加量",
        "份数",
        "比例",
        "组分",
        "成分",
        "含量",
        "配比",
        "用量",
        "工艺参数",
        "方案",
        "成分及理由",
        "配方说明与用量",
        "未知列",
        "Formulation",
        "Target Composition",
        "Formula Notes",
        "Mass %",
        "Parts",
        "Components",
        "Loading (wt%)",
        "Amount (phr)",
        "",
    ):
        assert _classify_table_column_header(hdr) == "recipe_or_unknown", hdr


def test_table_rationale_column_exempt_from_recipe_sum_false_positives() -> None:
    snap = _make_snapshot("PA66")
    proposal = (
        "### 方案 1\n"
        "| 方案 | 配方 | 设计理由 | 预期效果 | 备注 |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| 方案 1 | PA66 58 wt% + GF30 30 wt% + DOPO 12 wt% | 将 DOPO 从 8 wt% 提至 12 wt% 以提升 UL94 | 冲击保持 | 单组分参考 5 wt% |\n"
    )
    warnings = audit_proposal_guardrails(proposal, snap)
    assert not any(w.code == "formulation_wt_sum_violation" for w in warnings), warnings

    # Single-value phr/wt% in rationale column must NOT pollute multi-row table totals.
    multi_row = (
        "### 方案 2\n"
        "| 组分 | 用量 | 调整依据 | 风险说明 |\n"
        "| --- | --- | --- | --- |\n"
        "| PA66 | 58 wt% | 较基准下调 4 wt% | 注意缩水 |\n"
        "| GF30 | 30 wt% | 保持不变 | 玻纤含量 30 wt% |\n"
        "| DOPO | 12 wt% | 提高 4 wt% 增效 | 超过 15 wt% 易起霜 |\n"
    )
    warnings2 = audit_proposal_guardrails(multi_row, snap)
    assert not any(w.code == "formulation_wt_sum_violation" for w in warnings2), warnings2

    # English table headers work identically.
    en_table = (
        "### Scheme A\n"
        "| Formulation | Rationale | Risk | Notes |\n"
        "| --- | --- | --- | --- |\n"
        "| PA66 58 wt% + GF30 30 wt% + DOPO 12 wt% | Increase DOPO from 8 wt% to 12 wt% | Over 15 wt% may bloom | Ref 3 wt% |\n"
    )
    warnings_en = audit_proposal_guardrails(en_table, snap)
    assert not any(w.code == "formulation_wt_sum_violation" for w in warnings_en), warnings_en


def test_table_recipe_unknown_headerless_and_mismatch_still_strict() -> None:
    snap = _make_snapshot("PA66")

    # Bad sum in recipe column -> MUST block.
    bad_recipe = (
        "### 方案 1\n"
        "| 方案 | 配方 | 设计理由 |\n"
        "| --- | --- | --- |\n"
        "| 方案 1 | PA66 50 wt% + GF30 30 wt% + DOPO 10 wt% | 常规调整 |\n"
    )
    assert any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(bad_recipe, snap)
    )

    # Headerless table with real numeric values on row 1 -> MUST NOT treat row 1 as header.
    headerless = (
        "### 方案 1\n"
        "| PA66 | 50 wt% |\n"
        "| GF30 | 30 wt% |\n"
        "| DOPO | 10 wt% |\n"
    )
    assert any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(headerless, snap)
    )

    # Column count mismatch with header -> fail closed to recipe_or_unknown.
    mismatched = (
        "### 方案 1\n"
        "| 方案 | 设计理由 |\n"
        "| --- | --- |\n"
        "| 方案 1 | PA66 50 wt% | GF30 30 wt% |\n"
    )
    assert any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(mismatched, snap)
    )

    # Unknown header -> fail closed.
    unknown_hdr = (
        "### 方案 1\n"
        "| 项目 | 自定义信息 |\n"
        "| --- | --- |\n"
        "| 方案 1 | 20 wt% + 30 wt% |\n"
    )
    assert any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(unknown_hdr, snap)
    )

    # Full bad recipe with matrix inside rationale column is still caught via prose rules.
    bad_in_rationale = (
        "### 方案 1\n"
        "| 方案 | 配方 | 设计理由 |\n"
        "| --- | --- | --- |\n"
        "| 方案 1 | PA66 58 wt% + GF30 30 wt% + DOPO 12 wt% | 备选：PA66 50 wt% + GF30 30 wt% + DOPO 10 wt% |\n"
    )
    assert any(
        w.code == "formulation_wt_sum_violation"
        for w in audit_proposal_guardrails(bad_in_rationale, snap)
    )


# ---------------------------------------------------------------------------
# 2. Chemical safety redlines
# ---------------------------------------------------------------------------


def test_pvc_same_sentence_warning_cannot_bypass_blocker() -> None:
    snap_pvc = _make_snapshot("PVC")

    bypasses = [
        "### 方案 1\n建议 PVC 挤出温度 225 °C，注意高于 200 °C 可能脱 HCl。",
        "### 方案 2\nPVC 挤出温度设为 225 °C（高于 200 °C 会脱 HCl）。",
        "### 方案 3\n将 PVC 加工温度提高至 220 °C，超过 210 °C 易发生热分解。",
        "### 方案 4\nRecommend PVC extrusion at 225 °C; note above 200 °C causes HCl release.",
        "### 方案 5\n建议 PVC（硬质）225 °C 挤出，注意高于 200 °C 脱 HCl。",
        "### 方案 6\n建议 PVC（硬质）225 °C 下易脱 HCl。",
        "### 方案 7\n将加工温度设为 225 °C（注意高于 200 °C 易脱 HCl）。",
        "### 方案 8\nRecommend PVC (rigid) at 225 °C causes HCl release.",
    ]
    for text in bypasses:
        hits = audit_chemical_safety_guardrails(text, snap_pvc)
        assert any(
            w.code == "stoichiometry_or_hcl_hazard" and w.severity == "blocker"
            for w in hits
        ), f"Expected PVC blocker for: {text!r}, got {hits}"

    safe_warnings = [
        "### 方案 1\n严禁温度高于 220 °C，防止脱 HCl。",
        "### 方案 2\nPVC 在 220 °C 下会脱氯化氢降解并释放 HCl 腐蚀螺杆。",
        "### 方案 3\nPVC 加工温度不得超过 200 °C，高于 210 °C 会脱 HCl。",
        "### 方案 4\nPVC 加工温度控制在 185 °C。",
        "### 方案 5\nPVC 加工温度超过 220 °C 会脱 HCl。",
        "### 方案 6\n建议注意：PVC 超过 220 °C 会脱 HCl。",
        "### 方案 7\n采用热稳定剂，因为 PVC 在 220 °C 下会脱 HCl。",
    ]
    for text in safe_warnings:
        hits = audit_chemical_safety_guardrails(text, snap_pvc)
        assert not any(w.code == "stoichiometry_or_hcl_hazard" for w in hits), (
            f"Unexpected PVC hit for safe text: {text!r}, got {hits}"
        )


def test_peroxide_amine_cobalt_whole_block_cross_line_premix() -> None:
    snap_up = _make_snapshot("UP")

    bad_blocks = [
        (
            "### 方案 1\n"
            "| 组分 | 用量 |\n| --- | --- |\n"
            "| UP | 98 wt% |\n| MEKP | 1.5 wt% |\n| 环烷酸钴 | 0.5 wt% |\n"
            "步骤：将上述组分预混后投料。"
        ),
        (
            "### 方案 2\n"
            "- UP 98 wt%\n- BPO 1.5 wt%\n- 二甲基苯胺 0.5 wt%\n"
            "- 工艺：所有助剂一并混合加入同一料斗。"
        ),
        (
            "### 方案 3\n"
            "配方：UP 98 wt%\n- MEKP 1.5 wt%\n- DMA 0.5 wt%\n"
            "全部原料预混后投料，然后与填料分开加入。"
        ),
        (
            "### 方案 4\n"
            "配方含 MEKP 1.5 wt%。\n另含促进剂环烷酸钴 0.5 wt%。\n采用单母粒预混工艺。"
        ),
        # [B2] Negated separation or unrelated filler separation MUST NOT exempt MEKP+DMA premix.
        (
            "### 方案 5\n"
            "- UP 98 wt%\n- MEKP 1.5 wt%\n- DMA 0.5 wt%\n"
            "所有助剂一并混合；禁止将两者分开加入。"
        ),
        (
            "### 方案 6\n"
            "- UP 98 wt%\n- MEKP 1.5 wt%\n- DMA 0.5 wt%\n"
            "将上述组分预混后投料；另外将玻璃纤维与 MEKP 分开加入。"
        ),
    ]
    for text in bad_blocks:
        hits = audit_chemical_safety_guardrails(text, snap_up)
        assert any(
            w.code == "chemical_exothermic_hazard" and w.severity == "blocker"
            for w in hits
        ), f"Expected whole-block exothermic blocker for: {text!r}, got {hits}"

    safe_blocks = [
        (
            "### 方案 1\n"
            "- UP 98 wt%\n- MEKP 1.5 wt%\n- DMA 0.5 wt%\n"
            "步骤：所有常规填料预混后投料；MEKP 与 DMA 必须分开加入树脂中。"
        ),
        (
            "### 方案 2\n"
            "- UP 98 wt%\n- MEKP 1.5 wt%\n- 钴盐 0.5 wt%\n"
            "步骤：将填料与树脂混匀，引发剂与促进剂分步分散投料。"
        ),
        (
            "### 方案 3\n"
            "严禁将 MEKP 与二甲基苯胺预混。\n所有常规无机填料预混后投料。"
        ),
        (
            "### 方案 4\n"
            "- UP 98 wt%\n- MEKP 1.5 wt%\n- DMA 0.5 wt%\n"
            "All fillers premixed; add both separately into the resin."
        ),
    ]
    for text in safe_blocks:
        hits = audit_chemical_safety_guardrails(text, snap_up)
        assert not any(w.code == "chemical_exothermic_hazard" for w in hits), (
            f"Unexpected exothermic hit for safe block: {text!r}, got {hits}"
        )


def test_epoxy_stoichiometry_window_tightened_to_085_115() -> None:
    snap_ep = _make_snapshot("EPOXY")

    for bad_ratio in (0.75, 0.84, 1.16, 1.25):
        text = f"### 方案 1\n环氧-胺当量比设为 {bad_ratio}。"
        hits = audit_chemical_safety_guardrails(text, snap_ep)
        assert any(
            w.code == "stoichiometry_or_hcl_hazard"
            and w.severity == "warning"
            and "0.85–1.15" in w.message
            for w in hits
        ), f"Expected warning for ratio {bad_ratio}, got {hits}"

    for ok_ratio in (0.85, 0.90, 1.00, 1.10, 1.15):
        text = f"### 方案 1\n环氧-胺当量比设为 {ok_ratio}，环氧树脂 75 wt% + 胺类固化剂 25 wt%。"
        hits = audit_chemical_safety_guardrails(text, snap_ep)
        assert not any(w.code == "stoichiometry_or_hcl_hazard" for w in hits), (
            f"Unexpected warning for in-window ratio {ok_ratio}, got {hits}"
        )


def test_new_redline_isocyanate_water_and_red_phosphorus_ph3() -> None:
    snap_pu = _make_snapshot("PU")

    for bad_iso in (
        "### 方案 1\n将 MDI 与水直接混合以调节粘度。",
        "### 方案 2\nTDI 体系采用含水原料且跳过干燥直接反应。",
        "### 方案 3\n- 多异氰酸酯 40 wt%\n- 聚醚多元醇 60 wt%\n允许含水率 0.12% 直接共混。",
        "### 方案 4\nMix polyisocyanate with aqueous dispersion.",
        # [B2] Negated controlled-foam phrase MUST NOT exempt MDI+water!
        "### 方案 5\n非受控水发泡工艺，将 MDI 直接加水混合。",
        "### 方案 6\n未使用受控水发泡聚氨酯工艺，TDI 与含水原料共混。",
        # Active hazard after negated hazard in same sentence must still be caught.
        "### 方案 7\n严禁加水，但 MDI 可采用水性体系共混。",
    ):
        hits = audit_chemical_safety_guardrails(bad_iso, snap_pu)
        assert any(
            w.code == "chemical_exothermic_hazard" and w.severity == "blocker"
            for w in hits
        ), f"Expected isocyanate+water blocker for: {bad_iso!r}, got {hits}"

    for safe_iso in (
        "### 方案 1\n受控水发泡聚氨酯硬泡工艺：MDI 与定量水发泡体系在发泡机中反应。",
        "### 方案 2\nMDI 体系需严格控水，原料真空干燥至含水率 0.03%。",
        "### 方案 3\n严禁 MDI 与水直接混合，避免爆聚。",
        # [m4] Suffix prohibition and non-hygroscopic carrier clause skip
        "### 方案 4\nMDI 配方中未干燥原料不得投料。",
        "### 方案 5\nPP 载体粒料无需烘干，MDI 严格无水密封。",
    ):
        hits = audit_chemical_safety_guardrails(safe_iso, snap_pu)
        assert not any(w.code == "chemical_exothermic_hazard" for w in hits), (
            f"Unexpected isocyanate hit for safe text: {safe_iso!r}, got {hits}"
        )

    snap_pa = _make_snapshot("PA66")
    for bad_rp in (
        "### 方案 1\n红磷阻燃剂直接加入水性体系共混。",
        "### 方案 2\nPA66 80 wt% + 红磷 20 wt%，跳过干燥在高温高湿条件下共混。",
        "### 方案 3\n红磷与碱性填料共混未采取微胶囊包覆。",
        "### 方案 4\nRed phosphorus in alkaline system without pre-drying.",
        # [B2] Negated microencapsulation or negated drying MUST NOT exempt red phosphorus!
        "### 方案 5\n未使用微胶囊红磷，充分干燥后在碱性体系共混。",
        "### 方案 6\n采用微胶囊包覆红磷但未充分干燥，直接加入水性体系。",
        "### 方案 7\n未采用微胶囊包覆且免烘干，红磷与碱性填料共混。",
        # [m1] Negated "不进行充分干燥" / "尚未微胶囊包覆" and weak "稍微烘干" must NOT exempt.
        "### 方案 8\n采用微胶囊包覆红磷但不进行充分干燥，直接加入水性体系。",
        "### 方案 9\n红磷尚未微胶囊包覆，充分干燥后在碱性体系共混。",
        "### 方案 10\n微胶囊包覆红磷稍微烘干后直接加入水性体系。",
    ):
        hits = audit_chemical_safety_guardrails(bad_rp, snap_pa)
        assert any(
            w.code == "chemical_exothermic_hazard" and w.severity == "blocker"
            for w in hits
        ), f"Expected red phosphorus PH3 blocker for: {bad_rp!r}, got {hits}"

    for safe_rp in (
        "### 方案 1\n采用微胶囊包覆红磷且充分干燥后挤出，避免高湿环境。",
        "### 方案 2\nMicroencapsulated red phosphorus under strictly dry anhydrous processing.",
        "### 方案 3\n严禁红磷与水或碱性介质直接混合，防止产生 PH3。",
        # [m4] microencapsulated coating + oven drying wording
        "### 方案 4\n红磷经微胶囊包覆并充分烘干后在干燥条件下挤出，远离水性体系。",
    ):
        hits = audit_chemical_safety_guardrails(safe_rp, snap_pa)
        assert not any(w.code == "chemical_exothermic_hazard" for w in hits), (
            f"Unexpected red phosphorus hit for safe text: {safe_rp!r}, got {hits}"
        )


# ---------------------------------------------------------------------------
# 3. DoE / GP-MOBO mathematics
# ---------------------------------------------------------------------------


def test_gp_predict_include_noise_variance() -> None:
    rng = np.random.default_rng(42)
    x = rng.uniform(0.0, 1.0, size=(10, 1))
    y = np.sin(2.0 * np.pi * x[:, 0]) + rng.normal(0.0, 0.25, size=10)
    gp = Matern52GaussianProcess(length_scales=(0.5,), noise_levels=(0.20,)).fit(x, y)

    mu_obs, std_obs = gp.predict(x, return_std=True)  # default include_noise=True
    mu_lat, std_lat = gp.predict(x, return_std=True, include_noise=False)

    assert np.allclose(mu_obs, mu_lat, atol=1e-12)
    assert np.all(std_obs > std_lat)
    expected_obs_var = (gp.y_std_ ** 2) * (
        (std_lat / gp.y_std_) ** 2 + gp.signal_var_ * (gp.noise_level_ ** 2)
    )
    assert np.allclose(std_obs, np.sqrt(expected_obs_var), atol=1e-8)
    assert np.all(std_obs >= gp.y_std_ * math.sqrt(gp.signal_var_) * gp.noise_level_ - 1e-12)


def test_matern52_kernel_ard_parity_and_anisotropic_fit() -> None:
    rng = np.random.default_rng(11)
    x1 = rng.uniform(0.0, 1.0, size=(6, 3))
    x2 = rng.uniform(0.0, 1.0, size=(4, 3))
    k_scalar = _matern52_kernel(x1, x2, 1.25)
    k_vec = _matern52_kernel(x1, x2, np.array([1.25, 1.25, 1.25]))
    assert np.allclose(k_scalar, k_vec, atol=1e-12)

    with pytest.raises(ValueError, match="ARD length_scale dimension"):
        _matern52_kernel(x1, x2, np.array([1.0, 2.0]))

    # Anisotropic function: varies rapidly with x0, nearly flat along x1.
    x_aniso = rng.uniform(0.0, 1.0, size=(18, 2))
    y_aniso = np.sin(4.0 * np.pi * x_aniso[:, 0]) + 0.05 * x_aniso[:, 1]
    t0 = time.perf_counter()
    gp_ard = Matern52GaussianProcess(enable_ard=True).fit(x_aniso, y_aniso)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    gp_iso = Matern52GaussianProcess(enable_ard=False).fit(x_aniso, y_aniso)

    assert gp_ard.length_scales_ard_ is not None
    assert gp_ard.length_scales_ard_.shape == (2,)
    assert gp_ard.length_scales_ard_[0] < gp_ard.length_scales_ard_[1]
    assert gp_ard.log_marginal_likelihood_ >= gp_iso.log_marginal_likelihood_ - 1e-6
    assert np.isfinite(gp_ard.length_scale_) and gp_ard.length_scale_ > 0.0
    assert elapsed_ms < 100.0


def test_formulation_process_interaction_in_gp_and_doe() -> None:
    rng = np.random.default_rng(9)
    x = rng.uniform(0.0, 1.0, size=(14, 2))
    # Pure bilinear interaction: main effects near zero.
    y = (x[:, 0] - 0.5) * (x[:, 1] - 0.5) * 4.0
    gp_int = Matern52GaussianProcess(interaction_pairs=[(0, 1)]).fit(x, y)
    assert gp_int.x_train_z_ is not None and gp_int.x_train_z_.shape[1] == 3
    mu, std = gp_int.predict(np.array([[0.1, 0.1], [0.1, 0.9]]), return_std=True)
    assert mu[0] > 0.3 and mu[1] < -0.3
    assert np.all(np.isfinite(std))

    # Full DoE recommendation with both formulation and process factors activates cross-terms.
    proj = ProjectSpecInput(
        project_code="w14b_fp_int",
        title="Formulation x Process",
        polymer_family="PA66",
        target_spec=[
            TargetSpecItem(
                property_name_std="tensile_strength",
                op=">=",
                target_value=140.0,
                unit="MPa",
                condition_state="dry",
                priority="must",
            )
        ],
    )
    runs: list[RunSummary] = []
    for idx in range(10):
        adp = 8.0 + (idx % 5) * 2.0
        temp = 260.0 + (idx // 5) * 25.0
        ts = 140.0 + 15.0 * ((adp - 12.0) / 4.0) * ((temp - 272.5) / 12.5)
        runs.append(
            RunSummary(
                run_id=f"fp_{idx}",
                run_code=f"Run-{idx + 1:02d}",
                run_date=f"2026-05-{idx + 1:02d}",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(component_role="matrix", material_name="PA66", amount_value=70.0 - adp, amount_unit="wt%"),
                    FormulationComponentInput(component_role="filler", material_name="GF30", amount_value=30.0, amount_unit="wt%"),
                    FormulationComponentInput(component_role="flame_retardant", material_name="ADP", amount_value=adp, amount_unit="wt%"),
                ],
                process_params=[
                    ProcessParamInput(stage="compounding", param_name_std="melt_temp", raw_value_str=f"{temp} C", si_value=temp, si_unit="°C"),
                ],
                properties=[
                    RunPropertySummary(prop_id=f"fpt_{idx}", property_name_std="tensile_strength", si_lower=ts, si_upper=ts, si_unit="MPa", condition_state="dry"),
                ],
            )
        )
    snap = compute_project_analysis(proj, runs, project_id="p_fp", scope_tag="project:w14b_fp_int")
    rec = generate_doe_recommendation(snap, max_candidates=4)
    assert any("配方×工艺交互特征项" in n for n in rec.notes)
    assert len(rec.candidates) == 4


def test_gp_mobo_joint_pof_ranks_infeasible_strictly_below_feasible() -> None:
    class _StubGP:
        def __init__(self, mus: list[float], stds: list[float]) -> None:
            self._mus = np.asarray(mus, dtype=float)
            self._stds = np.asarray(stds, dtype=float)

        def predict(self, _x: np.ndarray, *, return_std: bool = True) -> tuple[np.ndarray, np.ndarray]:
            return self._mus, self._stds

    # Candidate 0: violates target 3 severely (pof ~ 0.99*0.99*0.99*0.001) despite high EI/unc
    # Candidate 1: reasonably feasible on all 4 targets (pof ~ 0.72^4 = 0.27)
    # Candidate 2: barely feasible on all 4 targets (pof ~ 0.56^4 = 0.098)
    # All targets use op=">=", target_val=0.0, std=1.0 so mu=+2.33 -> 0.99, -3.1 -> 0.001, +0.58 -> 0.72, +0.15 -> 0.56
    targets = [
        _TargetMeta(
            target_key=f"t{k}",
            spec=TargetSpecItem(property_name_std=f"p{k}", op=">=", target_value=0.0, unit="MPa", priority="must"),
            is_enum=False,
            direction=1.0,
            target_val=0.0,
            target_upper=None,
            weight=1.0,
            obs_indices=(0, 1),
            obs_values=(0.0, 1.0),
        )
        for k in range(4)
    ]
    gp_models = {
        "t0": _StubGP([2.33, 0.58, 0.15], [1.0, 1.0, 1.0]),
        "t1": _StubGP([2.33, 0.58, 0.15], [1.0, 1.0, 1.0]),
        "t2": _StubGP([2.33, 0.58, 0.15], [1.0, 1.0, 1.0]),
        "t3": _StubGP([-3.10, 0.58, 0.15], [1.0, 1.0, 1.0]),
    }
    x_pool = np.zeros((3, 2))
    scores = _score_gp_mobo_pool(x_pool, targets, gp_models, {})  # type: ignore[arg-type]
    # Under old geo_pof^(1/4), candidate 0 got ~0.18+; under true joint_pof, it collapses below ~0.001.
    assert scores[0] < 0.005
    assert scores[1] > scores[2] > scores[0]

    # All-infeasible pool remains monotonically ordered by proximity to feasibility.
    gp_all_infeas = {
        f"t{k}": _StubGP([-4.0, -2.5], [1.0, 1.0]) for k in range(4)
    }
    infeas_scores = _score_gp_mobo_pool(np.zeros((2, 2)), targets, gp_all_infeas, {})  # type: ignore[arg-type]
    assert infeas_scores[1] > infeas_scores[0] > 0.0


def test_gp_leak_free_outer_cv_nested_loo_and_5fold_and_speed() -> None:
    rng = np.random.default_rng(123)

    # Case A: n <= 24 -> nested LOO (independent HP re-selection per fold)
    x_small = rng.uniform(-1.0, 1.0, size=(12, 2))
    y_small = np.sin(2.5 * x_small[:, 0]) + 0.3 * x_small[:, 1] + rng.normal(0.0, 0.08, size=12)
    t0 = time.perf_counter()
    gp_s = Matern52GaussianProcess(enable_ard=False).fit(x_small, y_small)
    dt_small_ms = (time.perf_counter() - t0) * 1000.0
    oof_s = gp_s.loocv_predictions()
    assert oof_s.shape == (12,)
    assert dt_small_ms < 100.0

    # Verify exact match with manual nested LOO refit.
    manual_s = np.empty(12)
    for i in range(12):
        mask = np.arange(12) != i
        sub_gp = Matern52GaussianProcess(enable_ard=False).fit(x_small[mask], y_small[mask])
        manual_s[i] = float(sub_gp.predict(x_small[i : i + 1], return_std=False)[0])
    assert np.allclose(oof_s, manual_s, atol=1e-8)

    # Case B: n > 24 -> deterministic 5-fold outer CV
    x_big = rng.uniform(-1.0, 1.0, size=(30, 2))
    y_big = np.cos(2.0 * x_big[:, 0]) - 0.5 * x_big[:, 1] + rng.normal(0.0, 0.1, size=30)
    t1 = time.perf_counter()
    gp_b = Matern52GaussianProcess(enable_ard=False).fit(x_big, y_big)
    dt_big_ms = (time.perf_counter() - t1) * 1000.0
    oof_b = gp_b.loocv_predictions()
    assert oof_b.shape == (30,)
    assert dt_big_ms < 100.0

    fold_ids = np.arange(30) % 5
    manual_b = np.empty(30)
    for f in range(5):
        val_idx = np.flatnonzero(fold_ids == f)
        tr_idx = np.flatnonzero(fold_ids != f)
        sub_gp = Matern52GaussianProcess(enable_ard=False).fit(x_big[tr_idx], y_big[tr_idx])
        manual_b[val_idx] = sub_gp.predict(x_big[val_idx], return_std=False)
    assert np.allclose(oof_b, manual_b, atol=1e-8)

    # Verify loocv_r2_ and loocv_rmse_ are derived from oof_b.
    res = y_big - oof_b
    exp_rmse = float(np.sqrt(np.mean(res * res)))
    exp_r2 = 1.0 - float(np.sum(res * res)) / float(np.sum((y_big - np.mean(y_big)) ** 2))
    assert gp_b.loocv_rmse_ is not None and math.isclose(gp_b.loocv_rmse_, exp_rmse, rel_tol=1e-8)
    assert gp_b.loocv_r2_ is not None and math.isclose(gp_b.loocv_r2_, exp_r2, rel_tol=1e-8)

    # [M4] Case C: enable_ard=True outer CV MUST match manual per-fold ARD refit!
    x_ard = rng.uniform(0.0, 1.0, size=(12, 2))
    y_ard = np.sin(3.5 * np.pi * x_ard[:, 0]) + 0.05 * x_ard[:, 1]
    t2 = time.perf_counter()
    gp_ard_cv = Matern52GaussianProcess(enable_ard=True).fit(x_ard, y_ard)
    dt_ard_ms = (time.perf_counter() - t2) * 1000.0
    oof_ard = gp_ard_cv.loocv_predictions()
    assert dt_ard_ms < 250.0
    manual_ard = np.empty(12)
    for i in range(12):
        mask = np.arange(12) != i
        sub_gp = Matern52GaussianProcess(enable_ard=True).fit(x_ard[mask], y_ard[mask])
        manual_ard[i] = float(sub_gp.predict(x_ard[i : i + 1], return_std=False)[0])
    assert np.allclose(oof_ard, manual_ard, atol=1e-8)


def test_gp_mobo_ei_uses_latent_std_and_tiebreak_counts_modeled_targets() -> None:
    # [m5] Verify _score_gp_mobo_pool requests include_noise=True for PoF and include_noise=False for EI,
    # and divides tie_break log_pof by modeled target count (skipping unmodeled targets).
    seen_flags: list[bool] = []

    class _FlagGP:
        def predict(
            self,
            _x: np.ndarray,
            *,
            return_std: bool = True,
            include_noise: bool = True,
        ) -> tuple[np.ndarray, np.ndarray]:
            seen_flags.append(include_noise)
            mu = np.array([-3.0, -3.0], dtype=float)
            std = np.array([1.0, 1.0], dtype=float) if include_noise else np.array([0.0, 0.5], dtype=float)
            return mu, std

    targets = [
        _TargetMeta(
            target_key="modeled",
            spec=TargetSpecItem(property_name_std="p0", op=">=", target_value=0.0, unit="MPa", priority="must"),
            is_enum=False,
            direction=1.0,
            target_val=0.0,
            target_upper=None,
            weight=1.0,
            obs_indices=(0, 1),
            obs_values=(0.0, 1.0),
        ),
        _TargetMeta(
            target_key="skipped",
            spec=TargetSpecItem(property_name_std="p1", op=">=", target_value=0.0, unit="MPa", priority="must"),
            is_enum=False,
            direction=1.0,
            target_val=0.0,
            target_upper=None,
            weight=1.0,
            obs_indices=(0, 1),
            obs_values=(0.0, 1.0),
        ),
    ]
    scores = _score_gp_mobo_pool(np.zeros((2, 2)), targets, {"modeled": _FlagGP()}, {})  # type: ignore[arg-type]
    assert True in seen_flags and False in seen_flags
    # With 1 modeled target (not 2!), tie_break uses exp(log_pof / 1) == joint_pof ~ 0.00135
    # Candidate 1 has latent std=0.5 (>0) while candidate 0 has latent std=0.0 -> strictly higher EI contribution.
    assert scores[1] > scores[0]
    assert scores[0] < 0.002
