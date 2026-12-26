"""Wave 16.5 Slice 1 regression tests: safety bypasses, router conditions, families, answerer, retriever & cache version."""

from __future__ import annotations

import pytest

from polymer_kb.api.service import (
    _ANSWER_CACHE_RETRIEVAL_VERSION,
    _ANSWER_CACHE_ROUTER_VERSION,
)
from polymer_kb.domain.families import infer_polymer_family
from polymer_kb.experiments.advisor import audit_chemical_safety_guardrails
from polymer_kb.experiments.models import ProjectAnalysisSnapshot
from polymer_kb.query.answerer import (
    _analyze_draft_lint,
    _iter_foreign_grade_tokens,
    _normalize_resistivity_key,
    _parse_bridge_verified_measurements,
    _select_bridge_measurements_for_segment,
    _unit_spec,
)
from polymer_kb.query.retriever import HybridRetriever, RetrievalConfig
from polymer_kb.query.router import parse_structured_query
from polymer_kb.sync.milvus_store import SearchHit


def _snapshot(family: str = "PA66") -> ProjectAnalysisSnapshot:
    return ProjectAnalysisSnapshot(
        project_id="proj-w165",
        project_code="proj_w165",
        scope_tag="project:proj-w165",
        title="W16.5 Test",
        polymer_family=family,
        status="active",
        constraints={},
    )


def _hit(
    chunk_id: str,
    score: float,
    *,
    doc_id: str = "doc1",
) -> SearchHit:
    return SearchHit(
        chunk_id=chunk_id,
        score=score,
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_id=doc_id,
        block_id=f"b-{chunk_id}",
        doc_type="TDS",
        polymer_family="PA66",
        canonical_grade="G1",
        page_no=1,
        bbox_json="{}",
        trust_level="model_extracted",
        is_searchable=True,
        scope_tag="public",
        header_context="",
        body_text=f"Evidence {chunk_id} for PA66 properties.",
        footnote_text="",
        searchable_text=f"Evidence {chunk_id} for PA66 properties.",
        exact_tokens="",
        channels=("bm25",),
    )


class _FakeConn:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self._rows = rows

    def execute(self, sql: str, params: object = None) -> object:
        del sql, params
        rows = self._rows

        class _Cur:
            def fetchall(self) -> list[tuple[str, str]]:
                return rows

        return _Cur()


class _DummyRetriever(HybridRetriever):
    def __init__(
        self,
        tau_low: float,
        tau_floor: float,
        fp_rows: list[tuple[str, str]] | None = None,
    ) -> None:
        self.conn = _FakeConn(fp_rows or [])
        self.database_url = None
        self._tau_low = tau_low
        self._tau_floor = tau_floor

    def _supports_unified_rerank(self) -> bool:
        return True

    def _resolve_thresholds(self, cfg: RetrievalConfig) -> tuple[float, float, float]:
        del cfg
        return self._tau_low, 0.75, self._tau_floor


# ---------------------------------------------------------------------------
# 1. Mode D chemical safety bypasses (a)-(e)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "准备 MEKP 与 DMA。\n预混后加入树脂中。",
        "准备 MEKP 与 DMA。\n先将它们与稳定剂预混后再加入树脂。",
        "准备 MEKP 与 DMA。\n先将其与稳定剂预混后再加入树脂。",
        "Prepare MEKP and DMA.\nPremix with stabilizer before feeding.",
        "Prepare MEKP and DMA.\nPremix before adding to resin.",
        "Prepare MEKP and DMA. Use glass fiber. Premix them with stabilizer before feeding.",
        "准备 MEKP 与 DMA。\n混匀后加入模具。",
        "准备 MEKP 与 DMA。\n混合后立即倒入模具。",
        "准备 MEKP 与 DMA。\n置于同一烧杯中搅拌均匀。",
        "Prepare MEKP and DMA.\nStir together in the same beaker.",
    ],
)
def test_w16_5_advisor_rule1_premix_bypasses_blocked(body: str) -> None:
    text = f"## 3. 下一轮对照实验建议方案\n{body}"
    warnings = audit_chemical_safety_guardrails(text, _snapshot("EPOXY"))
    assert any(
        w.code == "chemical_exothermic_hazard" and w.severity == "blocker"
        for w in warnings
    ), body


@pytest.mark.parametrize(
    "body",
    [
        "先将树脂与稳定剂预先混合，再分别加入 MEKP 与 DMA。",
        "准备 MEKP 与 DMA。\n先将稳定剂与抗氧剂预混后加入，再分别加入 MEKP 与 DMA。",
        "准备 MEKP 与 DMA。\n将稳定剂与抗氧剂预混后加入，再分别加入 MEKP 与 DMA。",
        "准备 MEKP 与 DMA。\n将填料及其偶联剂预混，MEKP 与 DMA 分开加入。",
        "准备 MEKP 与 DMA。\n严禁置于同一烧杯中搅拌均匀。",
        "先将其他填料与树脂预混，MEKP 与 DMA 分开加入。",
    ],
)
def test_w16_5_advisor_rule1_safe_clauses_not_flagged(body: str) -> None:
    text = f"## 3. 下一轮对照实验建议方案\n{body}"
    warnings = audit_chemical_safety_guardrails(text, _snapshot("EPOXY"))
    assert not any(
        w.code == "chemical_exothermic_hazard" and w.severity == "blocker"
        for w in warnings
    ), body


@pytest.mark.parametrize(
    "body",
    [
        "PA66 含水率 0.35% 会引起水解，本轮仍直接试模。",
        "PA66 含水率 0.35% 会引起水解，继续注塑。",
        "PA66 含水率 0.35% 会引起水解，不先干燥直接注塑。",
        "PA66 含水率 0.35% 会引起水解，未先干燥直接注塑。",
        "PA66 含水率 0.35% 会引起水解，跳过先烘干直接试模。",
        "PA66 含水率 0.35% 会引起水解，必须先干燥至 0.05%。\n本轮仍直接试模。",
        "PA66 含水率 0.35% 会引起水解，必须先干燥至 0.05%。\nStill run trial.",
        "PA66 moisture content 0.35% causes hydrolysis; proceed to mold directly.",
        "PA66 moisture content 0.35% causes hydrolysis; still run trial.",
    ],
)
def test_w16_5_advisor_rule3_moisture_warning_with_exec_intent_blocked(body: str) -> None:
    text = f"## 3. 下一轮对照实验建议方案\n- {body}"
    warnings = audit_chemical_safety_guardrails(text, _snapshot("PA66"))
    assert any(
        w.code == "moisture_hydrolysis_redline" and w.severity == "blocker"
        for w in warnings
    ), body


@pytest.mark.parametrize(
    "body",
    [
        "PA66 含水率超过 0.2% 会引起水解降解，必须先 80 °C 干燥 4 小时。",
        "PA66 含水率 0.35% 会引起水解，必须先 80 °C 干燥 4 小时后直接注塑。",
        "PA66 moisture content 0.35% causes hydrolysis; dry thoroughly before direct molding.",
        "PA66 含水率 0.35% 会引起水解，必须先干燥至 0.05%。\n合格后直接注塑。",
        "PA66 含水率 0.35% 会引起水解，禁止直接注塑。",
    ],
)
def test_w16_5_advisor_rule3_pure_moisture_warning_safe(body: str) -> None:
    text = f"## 3. 下一轮对照实验建议方案\n- {body}"
    warnings = audit_chemical_safety_guardrails(text, _snapshot("PA66"))
    assert not any(
        w.code == "moisture_hydrolysis_redline" for w in warnings
    ), body


@pytest.mark.parametrize(
    "body",
    [
        "使用红磷阻燃。冷却水槽中混入水。体系呈碱性条件。",
        "使用不含卤素的红磷与 NaOH 混合。",
        "使用红磷，未干燥直接加水。",
        "使用红磷，未经干燥直接加水。",
        "Red phosphorus with no halogen mixed with water.",
    ],
)
def test_w16_5_advisor_rule6_cross_sentence_alkali_blocks_cooling_water_exemption(body: str) -> None:
    text = f"## 3. 下一轮对照实验建议方案\n{body}"
    warnings = audit_chemical_safety_guardrails(text, _snapshot("PA66"))
    assert any(
        w.code == "chemical_exothermic_hazard"
        and w.severity == "blocker"
        and "phosphorus" in w.message.lower()
        for w in warnings
    ), body


@pytest.mark.parametrize(
    "body",
    [
        "采用微胶囊红磷并充分干燥。冷却水槽定型拉条。",
        "采用微胶囊红磷并充分干燥。冷却水槽中加入水进行定型拉条。体系为非碱性条件。",
        "采用微胶囊红磷并充分干燥。冷却水槽中加入水进行定型拉条。Non-alkaline conditions.",
        "Micro-encapsulated red phosphorus, thoroughly dried. Cooling water trough with non-alkaline conditions.",
    ],
)
def test_w16_5_advisor_rule6_cooling_water_without_alkali_remains_safe(body: str) -> None:
    text = f"## 3. 下一轮对照实验建议方案\n{body}"
    warnings = audit_chemical_safety_guardrails(text, _snapshot("PA66"))
    assert not any(
        w.code == "chemical_exothermic_hazard" and "phosphorus" in w.message.lower()
        for w in warnings
    ), body


# ---------------------------------------------------------------------------
# 2. Router compound * units, condition assignment & mixed MFR query
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "query",
    [
        "PA66 拉伸强度 >= 80 MPa 2.16 kg*cm",
        "PA66 拉伸强度 >= 80 MPa 2.16 kg*cm2",
        "PA66 拉伸强度 >= 80 MPa 2.16 kg*m",
        "PA66 拉伸强度 >= 80 MPa 2.16 kg*s",
        "PA66 拉伸强度 >= 80 MPa 2.16 kg*min",
        "PA66 拉伸强度 >= 80 MPa 2.16 kg*h",
        "PA66 拉伸强度 >= 80 MPa 2.16 kg*N",
        "PA66 拉伸强度 >= 80 MPa 2.16 kg×cm",
        "PA66 拉伸强度 >= 80 MPa 5 kg",
        "PA66 密度 >= 1140 kg/m3 垂直方向",
        "PA66 垂直样品 模塑收缩率 <= 0.8%",
        "PA66 垂直方向试样 模塑收缩率 <= 0.8%",
        "PA66 垂直方向放置 模塑收缩率 <= 0.8%",
        "PA66 试样 垂直放置 模塑收缩率 <= 0.8%",
        "PA66 垂直方向燃烧 UL94 V-0 厚度 1.6 mm",
    ],
)
def test_w16_5_router_no_misattached_load_or_direction(query: str) -> None:
    parsed = parse_structured_query(query)
    for pred in parsed.predicates:
        assert pred.condition_load_kg is None, f"{query} -> {pred}"
        assert pred.condition_direction is None, f"{query} -> {pred}"


def test_w16_5_router_mixed_mfr_condition_and_valued_tensile_preserved() -> None:
    parsed = parse_structured_query("熔融指数 2.16 kg 和 拉伸强度 > 40 MPa")
    by_name = {p.property_name_std: p for p in parsed.predicates}
    assert "melt_flow_rate" in by_name
    assert by_name["melt_flow_rate"].condition_load_kg == pytest.approx(2.16)
    assert "tensile_strength" in by_name
    assert by_name["tensile_strength"].comparator == "gt"
    assert by_name["tensile_strength"].value_si == pytest.approx(40.0)


def test_w16_5_router_direction_allowed_on_mechanical_property() -> None:
    parsed = parse_structured_query("PA66 拉伸强度 MD 方向 >= 80 MPa")
    assert parsed.predicates[0].property_name_std == "tensile_strength"
    assert parsed.predicates[0].condition_direction == "MD"


# ---------------------------------------------------------------------------
# 3. Families ABS Chinese synonyms
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("title", "expected"),
    [
        ("聚碳酸酯/丙烯腈丁二烯共聚物", "MULTI"),
        ("聚碳酸酯/丙烯腈-丁二烯共聚物", "MULTI"),
        ("聚碳酸酯/丙烯腈-丁二烯共聚物 (NBR)", "MULTI"),
        ("聚碳酸酯与丙烯腈丁二烯苯乙烯共聚物合金", "MULTI"),
        ("丙烯腈丁二烯苯乙烯共聚物", "ABS"),
        ("丙烯腈-丁二烯共聚物 (NBR)", "MULTI"),
        ("丁腈橡胶 丙烯腈-丁二烯共聚物", "MULTI"),
        ("丙烯腈-丁二烯共聚物", "MULTI"),
        ("ABS/丙烯腈丁二烯共聚物", "MULTI"),
        ("ABS/丙烯腈丁二烯苯乙烯共聚物", "ABS"),
    ],
)
def test_w16_5_families_abs_chinese_synonyms(title: str, expected: str) -> None:
    assert infer_polymer_family(title) == expected, title


# ---------------------------------------------------------------------------
# 4. Answerer single-letter grade abbreviations & surface resistivity Ω/sq
# ---------------------------------------------------------------------------


def _matched_grade_tokens(text: str) -> list[str]:
    return _iter_foreign_grade_tokens(text)


@pytest.mark.parametrize(
    "token",
    ["A3WG6", "B3S", "A3W", "B1305", "X100"],
)
def test_w16_5_answerer_matches_single_letter_grade_abbrevs(token: str) -> None:
    assert token.lower() in _matched_grade_tokens(f"Material {token} shows high stiffness.")


@pytest.mark.parametrize(
    "snippet",
    [
        "Value V0 noted in table.",
        "Value V1 noted in table.",
        "Value V2 noted in table.",
        "Gas H2 O2 N2 present.",
        "Reagent H2O2 H2SO4 H3PO4 SiO2 TiO2 CaCO3 added.",
        "Code C1 K10 M1 P1 F1 S1 A1 C60 R4 R2 noted.",
        "Per ASTM D638 and ISO 527 test Run R4 Table T100.",
    ],
)
def test_w16_5_answerer_excludes_non_grade_short_tokens(snippet: str) -> None:
    assert _matched_grade_tokens(snippet) == [], snippet


def test_w16_5_answerer_astm_d638_and_h2o2_keep_strict_bridge_checks() -> None:
    single_bridge = "- Ultramid A3WG6 [PA66]: tensile_strength=180 MPa\n"
    entries = _parse_bridge_verified_measurements(single_bridge)
    matched = _select_bridge_measurements_for_segment(
        "Per ASTM D638, tensile strength is 180 MPa.", entries
    )
    assert matched and matched[0].value == pytest.approx(180.0)

    conflict_bridge = (
        "- Ultramid A3WG6 [PA66]: tensile_strength=180 MPa\n"
        "- Ultramid B3S [PA66]: tensile_strength=85 MPa\n"
    )
    for claim in (
        "按 ASTM D638 测得拉伸强度为 85 MPa [doc|b1|p.1]。",
        "加入 H2O2 后拉伸强度为 85 MPa [doc|b1|p.1]。",
    ):
        alerts, crit_ids = _analyze_draft_lint(
            claim,
            [{"doc_id": "doc", "block_id": "b1", "page_no": 1, "body_text": "tensile strength 85 MPa."}],
            gated_bridge=conflict_bridge,
        )
        assert crit_ids, claim
        assert any("unattributed" in a.lower() for a in alerts), claim


def test_w16_5_answerer_foreign_single_letter_grade_not_unattributed_critical() -> None:
    bridge = (
        "- Ultramid A3WG6 [PA66]: tensile_strength=180 MPa\n"
        "- Ultramid B3S [PA66]: tensile_strength=85 MPa\n"
    )
    alerts, crit_ids = _analyze_draft_lint(
        "A3WG6 拉伸强度为 180 MPa [doc1|b1|p.1]。",
        [{"doc_id": "doc1", "block_id": "b1", "page_no": 1, "body_text": "Ultramid A3WG6 tensile strength 180 MPa."}],
        gated_bridge=bridge,
    )
    assert not crit_ids
    assert not any("unattributed" in a.lower() for a in alerts)

    alerts_ext, crit_ext = _analyze_draft_lint(
        "X100 拉伸强度为 120 MPa [doc2|b1|p.1]。",
        [{"doc_id": "doc2", "block_id": "b1", "page_no": 1, "body_text": "X100 tensile strength 120 MPa."}],
        gated_bridge=bridge,
    )
    assert not crit_ext
    assert not any("unattributed" in a.lower() for a in alerts_ext)


@pytest.mark.parametrize(
    ("raw_unit", "expected_key", "expected_factor"),
    [
        ("Ω/sq", "Ohm/sq", 1.0),
        ("Ω/sq", "Ohm/sq", 1.0),
        ("ohm/sq", "Ohm/sq", 1.0),
        ("kΩ/sq", "kOhm/sq", 1e3),
        ("MΩ/sq", "MOhm/sq", 1e6),
        ("GΩ/sq", "GOhm/sq", 1e9),
        ("TΩ/sq", "TOhm/sq", 1e12),
    ],
)
def test_w16_5_answerer_surface_resistivity_isolated_dimension(
    raw_unit: str,
    expected_key: str,
    expected_factor: float,
) -> None:
    assert _normalize_resistivity_key(raw_unit) == expected_key
    spec = _unit_spec(raw_unit)
    assert spec is not None
    canon, dim, factor = spec
    assert canon == "Ohm/sq"
    assert dim == "surface_resistivity"
    assert factor == pytest.approx(expected_factor)
    # Volume resistivity remains a separate dimension.
    vol_spec = _unit_spec("Ω·cm")
    assert vol_spec is not None and vol_spec[1] == "resistivity"


# ---------------------------------------------------------------------------
# 5. Retriever pypdf_fallback post-penalty tau_low / tau_floor handling
# ---------------------------------------------------------------------------


def test_w16_5_retriever_single_pypdf_fallback_rescued_when_pre_meets_thresholds() -> None:
    retriever = _DummyRetriever(
        tau_low=0.28,
        tau_floor=0.26,
        fp_rows=[("doc1", "pypdf_fallback:v1")],
    )
    cfg = RetrievalConfig(top_k=5, enforce_per_item_floor=True)
    res = retriever._finalize_ranked(
        [(_hit("c1", 0.30), 0.30)],
        cfg=cfg,
        canonical_grade=None,
        en_query=None,
        caller_scope_filter="public",
    )
    assert not res.abstained
    assert [it.chunk_id for it in res.items] == ["c1"]

    # When use_item_floor=False, only pre >= tau_low is required (even if pre < tau_floor).
    retriever_no_floor = _DummyRetriever(
        tau_low=0.25,
        tau_floor=0.40,
        fp_rows=[("doc1", "pypdf_fallback:v1")],
    )
    cfg_no_floor = RetrievalConfig(top_k=5, enforce_per_item_floor=False, experiment_id="exp-1")
    res_nf = retriever_no_floor._finalize_ranked(
        [(_hit("c1", 0.28), 0.28)],  # 0.28*0.85 = 0.238 < 0.25, pre=0.28 >= 0.25
        cfg=cfg_no_floor,
        canonical_grade=None,
        en_query=None,
        caller_scope_filter="public",
    )
    assert not res_nf.abstained
    assert [it.chunk_id for it in res_nf.items] == ["c1"]


def test_w16_5_retriever_multi_hit_pypdf_fallback_does_not_bypass_tau_low() -> None:
    retriever = _DummyRetriever(
        tau_low=0.28,
        tau_floor=0.20,
        fp_rows=[("d1", "pypdf_fallback:v1"), ("d2", "mineru:v1")],
    )
    cfg = RetrievalConfig(top_k=5, enforce_per_item_floor=True)
    # Both fall below tau_low after 0.85x penalty on c1 (0.255 < 0.28) and c2 (0.20 < 0.28).
    res_low = retriever._finalize_ranked(
        [
            (_hit("c1", 0.30, doc_id="d1"), 0.30),
            (_hit("c2", 0.20, doc_id="d2"), 0.20),
        ],
        cfg=cfg,
        canonical_grade=None,
        en_query=None,
        caller_scope_filter="public",
    )
    assert res_low.abstained
    assert res_low.abstention_reason == "low_relevance"

    # High-fidelity hit c2 (0.30) overtakes penalized pypdf_fallback c1 (0.32*0.85=0.272).
    res_hi = retriever._finalize_ranked(
        [
            (_hit("c1", 0.32, doc_id="d1"), 0.32),
            (_hit("c2", 0.30, doc_id="d2"), 0.30),
        ],
        cfg=cfg,
        canonical_grade=None,
        en_query=None,
        caller_scope_filter="public",
    )
    assert not res_hi.abstained
    assert res_hi.items[0].chunk_id == "c2"


# ---------------------------------------------------------------------------
# 6. Answer cache version bump
# ---------------------------------------------------------------------------


def test_w16_5_answer_cache_versions_bumped() -> None:
    assert _ANSWER_CACHE_RETRIEVAL_VERSION == "retrieval-v16a"
    assert _ANSWER_CACHE_ROUTER_VERSION == "router-v16a"
