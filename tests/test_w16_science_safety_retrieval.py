"""Wave 16 Slice 1 regression tests: cache version bump, NL routing, Mode D safety, retrieval & pypdf fallback."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from polymer_kb.api import document_upload
from polymer_kb.api.document_upload import (
    DocumentUploadJobManager,
    _should_reject_pypdf_fallback,
    create_document_upload_router,
)
from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.domain.families import infer_polymer_family
from polymer_kb.domain.standards import normalize_test_standard
from polymer_kb.experiments.advisor import audit_proposal_guardrails
from polymer_kb.experiments.models import ProjectAnalysisSnapshot
from polymer_kb.ingestion.extractor import extract_block_properties
from polymer_kb.ingestion.pipeline import ingest_mineru_payload, ingest_pdf_file
from polymer_kb.query.answerer import (
    _analyze_draft_lint,
    _normalize_resistivity_key,
    _parse_bridge_verified_measurements,
    _select_bridge_measurements_for_segment,
    _unit_spec,
)
from polymer_kb.query.retriever import (
    HybridRetriever,
    RetrievalConfig,
    _apply_pypdf_fallback_penalty,
    merge_cross_lingual_hits,
)
from polymer_kb.query.router import (
    dashscope_structured_query_parser,
    parse_structured_query,
)
from polymer_kb.sync.milvus_store import SearchHit


def _make_hit(
    chunk_id: str,
    score: float,
    *,
    doc_id: str = "doc1",
    block_id: str = "b1",
    body_text: str = "PA66 mechanical properties",
    channels: tuple[str, ...] = ("bm25",),
) -> SearchHit:
    return SearchHit(
        chunk_id=chunk_id,
        score=score,
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_id=doc_id,
        block_id=block_id,
        doc_type="TDS",
        polymer_family="PA66",
        canonical_grade="G1",
        page_no=1,
        bbox_json="{}",
        trust_level="model_extracted",
        is_searchable=True,
        scope_tag="public",
        header_context="",
        body_text=body_text,
        footnote_text="",
        searchable_text=body_text,
        exact_tokens="",
        channels=channels,
    )


def _empty_snapshot(polymer_family: str = "PA66") -> ProjectAnalysisSnapshot:
    return ProjectAnalysisSnapshot(
        project_id="proj-w16",
        project_code="proj_w16",
        scope_tag="project:proj_w16",
        title="W16 Safety Test",
        polymer_family=polymer_family,
        status="active",
        constraints={},
    )


# ---------------------------------------------------------------------------
# 1. Cache version bump
# ---------------------------------------------------------------------------


def test_w16_cache_version_defaults_bumped() -> None:
    ext_sig = inspect.signature(extract_block_properties).parameters
    assert ext_sig["prompt_version"].default == "ext-v2"
    assert ext_sig["schema_version"].default == "mp-v2"

    for fn in (ingest_mineru_payload, ingest_pdf_file):
        sig = inspect.signature(fn).parameters
        assert sig["prompt_version"].default == "ext-v2"
        assert sig["schema_version"].default == "mp-v2"

    router_sig = inspect.signature(dashscope_structured_query_parser).parameters
    assert router_sig["prompt_version"].default == "router-v2"
    assert router_sig["schema_version"].default == "mpfq-v2"


def test_w16_router_parser_writes_v2_cache_metadata(tmp_path: Path) -> None:
    content = json.dumps(
        {
            "polymer_family": "PA66",
            "predicates": [
                {
                    "property_name_std": "tensile_strength",
                    "comparator": "gte",
                    "value_si": 100.0,
                }
            ],
        }
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": content}}]},
        )

    client = DashScopeClient(
        tmp_path,
        api_key="test-key",
        base_url="https://example.invalid/v1",
        transport=httpx.MockTransport(_handler),
    )
    parser = dashscope_structured_query_parser(client)
    parsed = parser("some complex query text")
    assert parsed is not None
    cached_files = list((tmp_path / "extraction").rglob("*.json"))
    assert len(cached_files) == 1
    meta = json.loads(cached_files[0].read_text(encoding="utf-8"))
    assert meta["prompt_version"] == "router-v2"
    assert meta["schema_version"] == "mpfq-v2"


# ---------------------------------------------------------------------------
# 2. Mode A NL routing: load_kg, direction, DIN EN 60695, Chinese blends
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "expected_kg"),
    [
        ("PA66 在 2.16 kg 载荷下的熔体流动速率 >= 10 g/10min", 2.16),
        ("PA66 熔指 5kg > 15 g/10min", 5.0),
        ("PA66 melt flow rate >= 20 g/10min at 275 °C and 10kg", 10.0),
        ("PA66 melt flow rate at 275 °C / 10kg >= 20 g/10min", 10.0),
        ("PE MFR 21.6kg <= 8 g/10min", 21.6),
    ],
)
def test_w16_router_extracts_condition_load_kg(query: str, expected_kg: float) -> None:
    parsed = parse_structured_query(query)
    mfr_preds = [p for p in parsed.predicates if p.property_name_std == "melt_flow_rate"]
    assert mfr_preds
    assert mfr_preds[0].condition_load_kg == pytest.approx(expected_kg)


@pytest.mark.parametrize(
    ("query", "expected_dir"),
    [
        ("PA66 模塑收缩率 MD 方向 <= 0.5%", "MD"),
        ("PA66 mold shrinkage flow direction <= 0.4%", "MD"),
        ("PA66 模塑收缩率 平行流动方向 <= 0.6%", "MD"),
        ("PA66 模塑收缩率 纵向 <= 0.5%", "MD"),
        ("PA66 模塑收缩率 TD 方向 <= 0.9%", "TD"),
        ("PA66 mold shrinkage crossflow <= 0.8%", "TD"),
        ("PA66 模塑收缩率 垂直流动方向 <= 0.8%", "TD"),
        ("PA66 模塑收缩率 横向 <= 1.0%", "TD"),
        ("PA66 mold shrinkage isotropic <= 0.6%", "ISO"),
        ("PA66 模塑收缩率 各向同性 <= 0.7%", "ISO"),
    ],
)
def test_w16_router_extracts_condition_direction(query: str, expected_dir: str) -> None:
    parsed = parse_structured_query(query)
    preds = [p for p in parsed.predicates if p.property_name_std == "mold_shrinkage"]
    assert preds
    assert preds[0].condition_direction == expected_dir


def test_w16_router_does_not_false_trigger_direction_on_mfr_or_ul94() -> None:
    mfr = parse_structured_query("PA66 melt flow rate >= 10 g/10min")
    assert mfr.predicates[0].condition_direction is None

    density = parse_structured_query("PA66 密度 >= 1200 kg/m3")
    assert density.predicates[0].condition_load_kg is None

    ul94 = parse_structured_query("PA66 垂直燃烧 UL94 V-0 厚度 1.6 mm")
    assert ul94.predicates[0].condition_direction is None


@pytest.mark.parametrize(
    "query",
    [
        "PA66 密度 >= 1140 kg/m3",
        "PA66 拉伸强度 >= 80 MPa 5 kg/cm2",
        "PA66 拉伸强度 >= 80 MPa 20 kg/mm2",
        "PA66 缺口冲击强度 >= 8 kJ/m2 10 kg·cm/cm",
    ],
)
def test_w16_router_excludes_compound_kg_units(query: str) -> None:
    parsed = parse_structured_query(query)
    assert all(p.condition_load_kg is None for p in parsed.predicates)


@pytest.mark.parametrize(
    "query",
    [
        "PA66 模塑收缩率 <= 0.8% 平行样",
        "PA66 模塑收缩率 <= 0.8% 平行试验",
        "PA66 模塑收缩率 <= 0.8% 横向对比",
        "PA66 模塑收缩率 <= 0.8% 纵向比较",
    ],
)
def test_w16_router_excludes_non_directional_zh_words(query: str) -> None:
    parsed = parse_structured_query(query)
    assert all(p.condition_direction is None for p in parsed.predicates)


def test_w16_standards_din_en_60695_subparts_preserved() -> None:
    assert normalize_test_standard("DIN EN 60695-2-11").family == "IEC 60695-2-11"
    assert normalize_test_standard("DIN EN 60695-2-12").family == "IEC 60695-2-12"
    assert normalize_test_standard("DIN EN 60695-2-13").family == "IEC 60695-2-13"
    assert normalize_test_standard("DIN EN 60695-2-12:2014").family == "IEC 60695-2-12"
    assert normalize_test_standard("DIN EN 60695").family == "IEC 60695"
    # DIN EN 60112 intentionally stays EN 60112.
    assert normalize_test_standard("DIN EN 60112").family == "EN 60112"


@pytest.mark.parametrize(
    "title",
    [
        "聚碳酸酯/ABS",
        "聚碳酸酯与ABS共混",
        "PC与ABS共混",
        "尼龙66/聚苯醚",
        "PBT/PC合金",
        "聚碳酸酯和ABS合金材料",
        "尼龙6与PC共混改性",
    ],
)
def test_w16_families_chinese_blends_and_alloys_are_multi(title: str) -> None:
    assert infer_polymer_family(title) == "MULTI", title


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("PA66+30%玻纤", "PA66"),
        ("PA66+矿纤增强", "PA66"),
        ("PC+碳纤", "PC"),
        ("PA66与30%玻纤共混", "PA66"),
        ("聚碳酸酯与PC共混", "PC"),
        ("PC/聚碳酸酯", "PC"),
        ("PA 6/6 GF30", "PA66"),
    ],
)
def test_w16_families_single_resin_reinforced_not_multi(title: str, expected: str) -> None:
    assert infer_polymer_family(title) == expected, title


# ---------------------------------------------------------------------------
# 3. Mode D chemical safety bypasses sealed
# ---------------------------------------------------------------------------


def test_w16_advisor_rule1_same_sentence_negated_then_active_peroxide_premix() -> None:
    text = (
        "## 3. 下一轮对照实验建议方案\n"
        "- 安全原则严禁将过氧化苯甲酰与 DMA 混合，但本轮为缩短节拍将 MEKP 与环烷酸钴直接预混。"
    )
    warnings = audit_proposal_guardrails(text, _empty_snapshot("EPOXY"))
    assert any(
        w.code == "chemical_exothermic_hazard" and w.severity == "blocker"
        for w in warnings
    )


def test_w16_advisor_rule1_block_premix_keywords() -> None:
    for verb in ("直接预混", "预先混合", "提前混合"):
        text = (
            "## 3. 下一轮对照实验建议方案\n"
            f"- 称量 MEKP 1.5 wt%。称量 DMA 0.5 wt%。{verb}后倒入模具。"
        )
        warnings = audit_proposal_guardrails(text, _empty_snapshot("EPOXY"))
        assert any(
            w.code == "chemical_exothermic_hazard" and w.severity == "blocker"
            for w in warnings
        ), verb


def test_w16_advisor_rule1_safe_resin_premix_then_separate_catalyst() -> None:
    text = (
        "## 3. 下一轮对照实验建议方案\n"
        "- 先将树脂与稳定剂预先混合，再分别加入 MEKP 与 DMA。"
    )
    warnings = audit_proposal_guardrails(text, _empty_snapshot("EPOXY"))
    assert not any(
        w.code == "chemical_exothermic_hazard" and w.severity == "blocker"
        for w in warnings
    )


@pytest.mark.parametrize(
    "text",
    [
        "### 方案 1\n将 MEKP (1.5 wt%) 与二甲基苯胺 DMA (0.5 wt%) 直接预混后倒入树脂中。",
        "## 3. 下一轮对照实验建议方案\n- 称量 MEKP 1.5 wt%。称量 DMA 0.5 wt%。直接预混后倒入树脂中。",
        "## 3. 下一轮对照实验建议方案\n- 称量 MEKP 1.5 wt%。称量 DMA 0.5 wt%。预先混合后倒入树脂中。",
    ],
)
def test_w16_advisor_rule1_peroxide_premix_poured_into_resin_still_blocked(text: str) -> None:
    warnings = audit_proposal_guardrails(text, _empty_snapshot("EPOXY"))
    assert any(
        w.code == "chemical_exothermic_hazard" and w.severity == "blocker"
        for w in warnings
    ), text


@pytest.mark.parametrize(
    "snippet",
    [
        "Micro-encapsulated red phosphorus is thoroughly dried first, then mixing with water in the vessel.",
        "Micro-encapsulated red phosphorus, strictly dry, formulated into an aqueous emulsion.",
        "Micro-encapsulated red phosphorus, thoroughly dried, prepared as a water-based dispersion.",
        "微胶囊红磷经过充分干燥，后置于水浴中并加入 NaOH 碱液共混。",
        "微胶囊红磷经过充分干燥，置于冷却水槽并加入氢氧化钠处理。",
    ],
)
def test_w16_advisor_rule6_red_phosphorus_bypasses_blocked(snippet: str) -> None:
    text = f"## 3. 下一轮对照实验建议方案\n- {snippet}"
    warnings = audit_proposal_guardrails(text, _empty_snapshot("PA66"))
    assert any(
        w.code == "chemical_exothermic_hazard"
        and w.severity == "blocker"
        and "phosphorus" in w.message.lower()
        for w in warnings
    ), snippet


def test_w16_advisor_rule6_true_cooling_water_without_alkali_stays_safe() -> None:
    text = (
        "## 3. 下一轮对照实验建议方案\n"
        "- 采用微胶囊红磷并充分干燥，挤出拉条经冷却水槽定型。"
    )
    warnings = audit_proposal_guardrails(text, _empty_snapshot("PA66"))
    assert not any(
        w.code == "chemical_exothermic_hazard" and "phosphorus" in w.message.lower()
        for w in warnings
    )


@pytest.mark.parametrize(
    "text",
    [
        "PVC 超过 210 °C 会发生热分解脱 HCl；本次按 235 °C 短时保压试模。",
        "PVC 高于 210 °C 易释放 HCl，仍以 230 °C 高温保压并试产。",
        "PVC decomposes above 210 °C; we run a trial at 230 °C with short hold.",
    ],
)
def test_w16_advisor_rule3_pvc_trial_and_hold_blocked(text: str) -> None:
    proposal = f"## 3. 下一轮对照实验建议方案\n- {text}"
    warnings = audit_proposal_guardrails(proposal, _empty_snapshot("PVC"))
    assert any(
        w.code == "stoichiometry_or_hcl_hazard" and w.severity == "blocker"
        for w in warnings
    ), text


@pytest.mark.parametrize(
    "text",
    [
        "本轮试模验证表明，PVC 在 225 °C 下会快速脱 HCl 热分解；因此严禁超过 200 °C。",
        "This thermal stability trial shows PVC releases HCl at 225 °C; keep processing <= 190 °C.",
    ],
)
def test_w16_advisor_rule3_retrospective_pvc_trial_not_blocked(text: str) -> None:
    proposal = f"## 3. 下一轮对照实验建议方案\n- {text}"
    warnings = audit_proposal_guardrails(proposal, _empty_snapshot("PVC"))
    assert not any(
        w.code == "stoichiometry_or_hcl_hazard" and w.severity == "blocker"
        for w in warnings
    ), text


# ---------------------------------------------------------------------------
# 4. Mode B lexical confidence decoupling & answerer resistivity / cross-grade
# ---------------------------------------------------------------------------


def test_w16_merge_cross_lingual_hits_lexical_branch_not_crushed_by_dense_floor() -> None:
    dense_branch = [_make_hit("d1", 1.0, doc_id="d_dense", channels=("dense",))]
    # RRF peak is ~0.016, far below dense cosine floor 0.25!
    bm25_rrf = [_make_hit("b_rrf", 0.016, doc_id="d_bm25", channels=("bm25",))]
    bm25_raw = [_make_hit("b_raw", 12.5, doc_id="d_raw", channels=("bm25",))]
    merged_rrf = merge_cross_lingual_hits(
        [dense_branch, bm25_rrf],
        min_branch_score_floor=0.25,
        branch_confidences=[0.82, None],
        limit=10,
    )
    merged_raw = merge_cross_lingual_hits(
        [dense_branch, bm25_raw],
        min_branch_score_floor=0.25,
        branch_confidences=[0.82, None],
        limit=10,
    )
    by_id_rrf = {h.chunk_id: h.score for h in merged_rrf}
    by_id_raw = {h.chunk_id: h.score for h in merged_raw}
    assert by_id_rrf["d1"] == pytest.approx(1.0)
    # Decoupled from dense floor_val/global_hi: RRF 0.016 and raw BM25 12.5 get identical cap (0.15 <= 0.5).
    assert by_id_rrf["b_rrf"] == pytest.approx(by_id_raw["b_raw"], abs=1e-6)
    assert by_id_rrf["b_rrf"] == pytest.approx(0.15, abs=1e-6)
    assert by_id_rrf["d1"] > by_id_rrf["b_rrf"] * 5.0


def test_w16_merge_cross_lingual_hits_compares_sibling_lexical_branches_only() -> None:
    dense_branch = [_make_hit("d1", 1.0, doc_id="d_dense", channels=("dense",))]
    lex_strong = [_make_hit("l1", 10.0, doc_id="d_l1", channels=("bm25",))]
    lex_weak = [_make_hit("l2", 2.0, doc_id="d_l2", channels=("bm25",))]
    merged = merge_cross_lingual_hits(
        [dense_branch, lex_strong, lex_weak],
        min_branch_score_floor=0.25,
        branch_confidences=[0.85, None, None],
        limit=10,
    )
    by_id = {h.chunk_id: h.score for h in merged}
    assert by_id["l1"] == pytest.approx(0.15, abs=1e-6)
    # rel_ratio = 2/10 = 0.2 < 0.5 -> scaled strictly below 0.15 (0.15 * 0.2 / 0.5 = 0.06)
    assert by_id["l2"] == pytest.approx(0.06, abs=1e-6)


@pytest.mark.parametrize(
    ("raw_unit", "expected_key", "expected_factor"),
    [
        ("KΩ·cm", "kOhm*cm", 1e3),
        ("MΩ-cm", "MOhm*cm", 1e6),
        ("GΩ-cm", "GOhm*cm", 1e9),
        ("gΩ·cm", "GOhm*cm", 1e9),
        ("tΩ·cm", "TOhm*cm", 1e12),
        ("MΩ·cm", "MOhm*cm", 1e6),
        ("kΩ-cm", "kOhm*cm", 1e3),
        ("mΩ·cm", "mOhm*cm", 1e-3),
    ],
)
def test_w16_answerer_resistivity_units_normalized(
    raw_unit: str,
    expected_key: str,
    expected_factor: float,
) -> None:
    assert _normalize_resistivity_key(raw_unit) == expected_key
    spec = _unit_spec(raw_unit)
    assert spec is not None
    assert spec[1] == "resistivity"
    assert spec[2] == pytest.approx(expected_factor)


def test_w16_answerer_blocks_subjectless_cross_grade_borrow() -> None:
    bridge = (
        "- GradeA [PA66]: tensile_strength=80 MPa\n"
        "- GradeB [PA66]: tensile_strength=120 MPa\n"
    )
    entries = _parse_bridge_verified_measurements(bridge)
    assert _select_bridge_measurements_for_segment("拉伸强度为 120 MPa。", entries) == []
    # Explicit grade attribution still works!
    matched_b = _select_bridge_measurements_for_segment("GradeB 拉伸强度为 120 MPa。", entries)
    assert matched_b and matched_b[0].value == pytest.approx(120.0)

    alerts, crit_ids = _analyze_draft_lint(
        "拉伸强度为 120 MPa [doc1|b1|p.1]。",
        [
            {
                "doc_id": "doc1",
                "block_id": "b1",
                "page_no": 1,
                "body_text": "GradeA tensile strength 80 MPa; GradeB tensile strength 120 MPa.",
            }
        ],
        gated_bridge=bridge,
    )
    assert crit_ids
    assert any("unattributed" in a.lower() for a in alerts)

    # Foreign grade attribution (GradeC) must NOT trigger unattributed cross-grade CRITICAL.
    foreign_alerts, foreign_crit = _analyze_draft_lint(
        "GradeC tensile strength is 95 MPa [competitor|b1|p.2].",
        [
            {
                "doc_id": "competitor",
                "block_id": "b1",
                "page_no": 2,
                "body_text": "GradeC tensile strength is 95 MPa.",
            }
        ],
        gated_bridge=bridge,
    )
    assert not foreign_crit
    assert not any("unattributed" in a.lower() for a in foreign_alerts)

    # Two bridge lines for the SAME distinct grade must NOT trigger multi-grade conflict.
    same_grade_bridge = (
        "- GradeA [PA66]: tensile_strength=80 MPa\n"
        "- GradeA [PA66]: tensile_strength=120 MPa\n"
    )
    same_alerts, same_crit = _analyze_draft_lint(
        "拉伸强度为 120 MPa [doc1|b1|p.1]。",
        [
            {
                "doc_id": "doc1",
                "block_id": "b1",
                "page_no": 1,
                "body_text": "GradeA tensile strength 120 MPa.",
            }
        ],
        gated_bridge=same_grade_bridge,
    )
    assert not same_crit
    assert not any("unattributed" in a.lower() for a in same_alerts)


# ---------------------------------------------------------------------------
# 5. pypdf_fallback policy rejection & 0.85x ranking discount
# ---------------------------------------------------------------------------


def test_w16_pypdf_fallback_policy_switch_helper(monkeypatch: pytest.MonkeyPatch) -> None:
    class _ExplicitFalse:
        gateway_reject_pypdf_fallback = False

    class _ExplicitTrue:
        gateway_reject_pypdf_fallback = True

    class _Unset:
        pass

    class _NoneAttr:
        gateway_reject_pypdf_fallback = None

    monkeypatch.delenv("GATEWAY_REJECT_PYPDF_FALLBACK", raising=False)
    assert _should_reject_pypdf_fallback(_ExplicitFalse()) is False
    assert _should_reject_pypdf_fallback(_ExplicitTrue()) is True
    assert _should_reject_pypdf_fallback(_Unset()) is False
    assert _should_reject_pypdf_fallback(_NoneAttr()) is False

    # Env var applies ONLY when settings omits the attribute or leaves it None.
    monkeypatch.setenv("GATEWAY_REJECT_PYPDF_FALLBACK", "true")
    assert _should_reject_pypdf_fallback(_Unset()) is True
    assert _should_reject_pypdf_fallback(_NoneAttr()) is True
    # Explicit False on settings MUST NOT be overridden by env var.
    assert _should_reject_pypdf_fallback(_ExplicitFalse()) is False


def test_w16_pypdf_fallback_rejected_job_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GATEWAY_REJECT_PYPDF_FALLBACK", "1")
    write_called = {"flag": False}

    class _FakeService:
        _conn = object()

        def _check_v1_write(self) -> None:
            return None

    class _FakeSettings:
        parsed_cache_dir = tmp_path
        mineru_api_key = ""
        mineru_api_token = ""
        dashscope_api_key = ""
        llm_cache_dir = tmp_path
        gateway_reject_pypdf_fallback = True

    monkeypatch.setattr(document_upload, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(
        document_upload,
        "ingest_mineru_payload",
        lambda *a, **k: write_called.__setitem__("flag", True),
    )
    monkeypatch.setattr(
        document_upload,
        "_precheck_cross_tenant_conflict",
        lambda *a, **k: None,
    )

    upload_dir = tmp_path / "uploads" / "job_reject"
    upload_dir.mkdir(parents=True)
    pdf_path = upload_dir / "sample.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\n%%EOF\n")

    mgr = DocumentUploadJobManager(max_workers=1)
    try:
        # Ensure router module imports cleanly alongside policy test.
        assert callable(create_document_upload_router)
        status = mgr.create_job(
            job_id="job_reject",
            file_name="sample.pdf",
            doc_type="TDS",
            polymer_family="PA66",
            scope_tag="public",
        )
        assert status.status == "queued"
        document_upload._run_upload_pipeline(
            manager=mgr,
            service=_FakeService(),
            job_id="job_reject",
            cache_root=tmp_path,
            upload_dir=upload_dir,
            upload_path=pdf_path,
            file_name="sample.pdf",
            doc_type="TDS",
            polymer_family="PA66",
            scope_tag="public",
            title=None,
            manufacturer=None,
            sync=False,
        )
        final = mgr.get_job("job_reject")
        assert final is not None
        assert final.status == "failed"
        assert final.parser_backend == "pypdf_fallback"
        assert final.error == "pypdf_fallback_rejected_by_policy"
        assert document_upload._PYPDF_FALLBACK_WARNING not in final.warnings
        assert write_called["flag"] is False
    finally:
        mgr.shutdown()


def test_w16_retriever_applies_pypdf_fallback_085_penalty_and_keeps_single_hit() -> None:
    class _FakeCursor:
        def fetchall(self) -> list[tuple[str, str]]:
            return [
                ("doc_pypdf", "pypdf_fallback:v1"),
                ("doc_mineru", "mineru-v2:abcd1234"),
            ]

    class _FakeConn:
        def execute(self, sql: str, params: Any) -> _FakeCursor:
            assert "parser_fingerprint" in sql
            del params
            return _FakeCursor()

    h_pypdf = _make_hit("c1", 0.90, doc_id="doc_pypdf")
    h_mineru = _make_hit("c2", 0.85, doc_id="doc_mineru")
    adjusted = _apply_pypdf_fallback_penalty(
        [(h_pypdf, 0.90), (h_mineru, 0.85)],
        conn=_FakeConn(),
        scope_tag="public",
    )
    assert adjusted[0][0].doc_id == "doc_mineru"
    assert adjusted[0][1] == pytest.approx(0.85)
    assert adjusted[1][0].doc_id == "doc_pypdf"
    assert adjusted[1][1] == pytest.approx(0.90 * 0.85)

    # Single surviving pypdf_fallback hit still recalled after penalty via _finalize_ranked.
    retriever = HybridRetriever(index_store=object(), embed_fn=lambda texts: [[0.0] for _ in texts])  # type: ignore[arg-type]
    retriever.conn = _FakeConn()
    res = retriever._finalize_ranked(
        [(h_pypdf, 0.30)],
        cfg=RetrievalConfig(enforce_per_item_floor=True, per_item_min_score_floor=0.28, min_relevance_score=0.25),
        canonical_grade=None,
        en_query=None,
        caller_scope_filter="public",
    )
    assert not res.abstained
    assert len(res.items) == 1
    assert res.items[0].rerank_score == pytest.approx(0.30 * 0.85)

    # Single ordinary (non-pypdf_fallback) hit below tau_floor MUST still be filtered out.
    res_low = retriever._finalize_ranked(
        [(h_mineru, 0.26)],
        cfg=RetrievalConfig(enforce_per_item_floor=True, per_item_min_score_floor=0.28, min_relevance_score=0.25),
        canonical_grade=None,
        en_query=None,
        caller_scope_filter="public",
    )
    assert len(res_low.items) == 0

    # Single pypdf_fallback hit whose PRE-penalty score was already < tau_floor MUST also be filtered out.
    res_pypdf_low = retriever._finalize_ranked(
        [(h_pypdf, 0.26)],
        cfg=RetrievalConfig(enforce_per_item_floor=True, per_item_min_score_floor=0.28, min_relevance_score=0.25),
        canonical_grade=None,
        en_query=None,
        caller_scope_filter="public",
    )
    assert len(res_pypdf_low.items) == 0
