"""W10-01 tests: 8 scientific/domain bugfixes, Mode A screening upgrades, and comparison dual-target slot reservation."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Self

import pytest

from polymer_kb.domain.bilingual import QueryPlan
from polymer_kb.domain.families import (
    POLYMER_FAMILIES,
    detect_polymer_subfamily,
    infer_polymer_family,
)
from polymer_kb.domain.intervals import InvalidIntervalError, parse_value_expression
from polymer_kb.domain.properties import (
    UL94_ORDER,
    OutOfPhysicalBoundsError,
    UnsupportedUnitError,
    normalize_property_value,
    ul94_min_rating_set,
)
from polymer_kb.domain.standards import normalize_test_standard
from polymer_kb.ingestion.grade_resolver import (
    DocumentGradeContext,
    GradeStore,
    extract_anisotropy_direction,
    resolve_or_create_grade_id,
)
from polymer_kb.query.models import (
    CellCitation,
    ConditionEcho,
    GatedPropertyFact,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.pg_gate import (
    _apply_sort_and_top_n,
    _bucket_facts,
    _compute_pareto_grade_ids,
    _multi_condition_warning,
    execute_pg_gate,
)
from polymer_kb.query.retriever import (
    HybridRetriever,
    RetrievalConfig,
    _build_comparison_matchers,
    _mmr_deduplicate_ranked,
    select_diverse_ranked_hits,
)
from polymer_kb.query.router import (
    StructuredParseError,
    detect_query_intent_signals,
    parse_structured_query,
    route_query,
)
from polymer_kb.query.sql_builder import build_multi_property_query
from polymer_kb.sync.milvus_store import SearchHit

# ---------------------------------------------------------------------------
# 1. Domain & Scientific Bugfixes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "PA6.6 reinforced with glass fiber",
        "PA 6.6 crystallization study",
        "PA 6,6 thermal stability",
        "nylon 6.6 flame retardancy",
        "nylon 6,6 mechanical properties",
        "polyamide 6.6 datasheet",
        "polyamide 6,6 composite",
        "尼龙 6.6 增强复合材料",
        "聚酰胺 6,6 阻燃机理",
    ],
)
def test_pa66_variants_never_classify_as_pa6(title: str) -> None:
    assert infer_polymer_family(title) == "PA66"
    assert detect_query_intent_signals(title).soft_families == ("PA66",)


def test_pes_not_silently_collapsed_into_psu() -> None:
    assert len(POLYMER_FAMILIES) == 34
    assert detect_polymer_subfamily("PES membrane") == "PES"
    assert detect_polymer_subfamily("polyethersulfone hollow fiber") == "PES"
    assert detect_polymer_subfamily("聚醚砜超滤膜") == "PES"
    assert detect_polymer_subfamily("polysulfone membrane") == "PSU"
    assert detect_polymer_subfamily("PPSU medical tray") == "PPSU"
    assert detect_polymer_subfamily("polycarbonate blend") is None

    # W12-01 promoted PES and PPSU to first-class families distinct from PSU.
    assert infer_polymer_family("PES membrane") == "PES"
    assert infer_polymer_family("polyethersulfone hollow fiber") == "PES"
    assert infer_polymer_family("PPSU medical tray") == "PPSU"
    assert infer_polymer_family("PES membrane", allow_superfamily_fallback=True) == "PES"
    assert (
        infer_polymer_family("polyethersulfone hollow fiber", allow_superfamily_fallback=True)
        == "PES"
    )
    # Direct PSU still maps to PSU
    assert infer_polymer_family("polysulfone ultrafiltration membrane") == "PSU"


@pytest.mark.parametrize(
    "query",
    [
        "DSC heating rate 10 K/min during crystallization",
        "升温速率为 20 K min⁻¹ 时的热分解行为",
        "cooling rate 5 K/s effect on morphology",
        "TGA ramp at 10 K/h under nitrogen",
        "20 K min^-1 降温曲线分析",
        "10 K·min⁻¹ 玻璃化转变温度分析",
    ],
)
def test_kelvin_regex_ignores_heating_cooling_rates(query: str) -> None:
    decision = route_query(query)
    assert decision.mode == "B"
    assert decision.triggered_mode_a is False


def test_kelvin_regex_still_triggers_real_temperature() -> None:
    decision = route_query("HDT >= 493.15 K 的 PA66")
    assert decision.mode == "A"
    parsed = parse_structured_query("HDT >= 493.15 K 的 PA66")
    assert parsed.predicates[0].property_name_std == "hdt"
    assert parsed.predicates[0].value_si == pytest.approx(220.0)


def test_dielectric_constant_dimensionless_deterministic_parsing() -> None:
    q1 = parse_structured_query("介电常数 <= 3.0")
    assert len(q1.predicates) == 1
    p1 = q1.predicates[0]
    assert p1.property_name_std == "dielectric_constant"
    assert p1.comparator == "lte"
    assert p1.value_si == pytest.approx(3.0)

    q2 = parse_structured_query("dielectric constant < 2.8 at 1 MHz")
    assert len(q2.predicates) == 1
    p2 = q2.predicates[0]
    assert p2.property_name_std == "dielectric_constant"
    assert p2.comparator == "lt"
    assert p2.value_si == pytest.approx(2.8)
    assert p2.condition_frequency_hz == pytest.approx(1_000_000.0)

    # Unitless non-dielectric numeric filters MUST still fail closed!
    with pytest.raises(StructuredParseError):
        parse_structured_query("拉伸强度 <= 150")
    with pytest.raises(StructuredParseError):
        parse_structured_query("LOI >= 30")


def test_specialty_polymer_physical_bounds_and_unit_aliases() -> None:
    # Default bounds stay strict PRD §3.5 for commodity resins (fixes PA66 600 MPa regression)
    assert normalize_property_value("tensile_strength", "600", "MPa").ok is False
    assert normalize_property_value("glass_transition_temp", "400", "°C").ok is False
    assert normalize_property_value("volume_resistivity", "0.1", "Ω·cm").ok is False

    # PI / PEEK / PBI high Tg up to 450 °C via polymer_family OR allow_specialty_bounds=True
    tg_pi = normalize_property_value("glass_transition_temp", "400", "°C", polymer_family="PI")
    assert tg_pi.ok is True
    assert tg_pi.si_lower == pytest.approx(400.0)
    assert (
        normalize_property_value("glass_transition_temp", "400", "°C", polymer_family="PEEK").ok
        is True
    )
    assert (
        normalize_property_value("glass_transition_temp", "450", "°C", allow_specialty_bounds=True).ok
        is True
    )
    assert (
        normalize_property_value("glass_transition_temp", "500", "°C", allow_specialty_bounds=True).ok
        is False
    )
    strict_tg = normalize_property_value(
        "glass_transition_temp", "400", "°C", allow_specialty_bounds=False
    )
    assert strict_tg.ok is False
    with pytest.raises(OutOfPhysicalBoundsError):
        strict_tg.raise_for_status()

    # CNT/graphene conductive polymer composites down to 1e-2 Ohm*cm
    vr_cnt = normalize_property_value("volume_resistivity", "0.1", "Ω·cm", polymer_family="CNT")
    assert vr_cnt.ok is True
    assert vr_cnt.si_lower == pytest.approx(0.1)
    assert (
        normalize_property_value("volume_resistivity", "1e-2", "Ohm*cm", allow_specialty_bounds=True).ok
        is True
    )
    assert (
        normalize_property_value("volume_resistivity", "1e-3", "Ohm*cm", allow_specialty_bounds=True).ok
        is False
    )
    # Ω·m / Ohm·m / Ohm*m alias conversions (×100)
    assert normalize_property_value("volume_resistivity", "1", "Ω·m").si_lower == pytest.approx(100.0)
    assert normalize_property_value("volume_resistivity", "1", "Ohm·m").si_lower == pytest.approx(100.0)
    assert normalize_property_value("volume_resistivity", "1", "Ohm*m").si_lower == pytest.approx(100.0)

    # Unidirectional CFRP ranges
    assert (
        normalize_property_value("tensile_strength", "2500", "MPa", polymer_family="CFRP").ok
        is True
    )
    assert (
        normalize_property_value("tensile_strength", "3500", "MPa", allow_specialty_bounds=True).ok
        is True
    )
    assert (
        normalize_property_value("tensile_strength", "50000", "MPa", allow_specialty_bounds=True).ok
        is False
    )

    assert (
        normalize_property_value("tensile_modulus", "200", "GPa", allow_specialty_bounds=True).ok
        is True
    )
    assert (
        normalize_property_value("tensile_modulus", "300", "GPa", allow_specialty_bounds=True).ok
        is True
    )
    assert (
        normalize_property_value("tensile_modulus", "400", "GPa", allow_specialty_bounds=True).ok
        is False
    )

    assert (
        normalize_property_value("flexural_modulus", "180", "GPa", allow_specialty_bounds=True).ok
        is True
    )
    assert (
        normalize_property_value("flexural_modulus", "250", "GPa", allow_specialty_bounds=True).ok
        is True
    )
    assert (
        normalize_property_value("flexural_modulus", "350", "GPa", allow_specialty_bounds=True).ok
        is False
    )

    # Density unit aliases
    assert normalize_property_value("density", "1140", "kg/m³").si_lower == pytest.approx(1.14)
    assert normalize_property_value("density", "1140", "kg/m3").si_lower == pytest.approx(1.14)
    assert normalize_property_value("density", "1.14", "g/cc").si_lower == pytest.approx(1.14)

    # Impact unit mutual rejection stays strict
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("notched_impact_kj_m2", "50", "J/m")
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("notched_impact_j_m", "5", "kJ/m²")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$10^{15}$", 1e15),
        ("$1.5 \\times 10^{14}$", 1.5e14),
        ("10^{15}", 1e15),
        ("1.5×10^{14}", 1.5e14),
        ("1.2 \\cdot 10^{-2}", 0.012),
    ],
)
def test_intervals_latex_scientific_notation(raw: str, expected: float) -> None:
    parsed = parse_value_expression(raw)
    assert parsed.value_relation == "exact"
    assert parsed.raw_lower == pytest.approx(expected)
    assert parsed.raw_upper == pytest.approx(expected)


@pytest.mark.parametrize(
    ("raw", "lo", "hi"),
    [
        ("180 ~ 200", 180.0, 200.0),
        ("180～200", 180.0, 200.0),
        ("180 至 200", 180.0, 200.0),
        ("180 到 200", 180.0, 200.0),
        ("180 MPa ~ 200 MPa", 180.0, 200.0),
        ("180℃ 至 200°C", 180.0, 200.0),
        ("1.2 g/cm³ ～ 1.4 g/cm3", 1.2, 1.4),
        ("$10^{12}$ ~ $10^{15}$", 1e12, 1e15),
    ],
)
def test_intervals_chinese_ranges_and_unit_endpoints(raw: str, lo: float, hi: float) -> None:
    parsed = parse_value_expression(raw)
    assert parsed.value_relation == "range_closed"
    assert parsed.raw_lower == pytest.approx(lo)
    assert parsed.raw_upper == pytest.approx(hi)
    assert parsed.lower_inc is True
    assert parsed.upper_inc is True


def test_intervals_mismatched_units_and_prd_rejections_preserved() -> None:
    with pytest.raises(InvalidIntervalError):
        parse_value_expression("180 MPa 至 200 °C")
    pm = parse_value_expression("185 ± 5")
    assert pm.value_relation == "plus_minus_unsupported"
    assert pm.raw_lower is None and pm.raw_upper is None
    op = parse_value_expression("(100, 200]")
    assert op.value_relation == "bounded_open_unsupported"
    assert op.raw_lower is None and op.raw_upper is None


@pytest.mark.parametrize(
    ("raw", "family", "specimen"),
    [
        ("ISO 527-2/1A/50", "ISO 527", "1A"),
        ("ISO 527-2/1B/5", "ISO 527", "1B"),
        ("ISO 527-2/5A/50", "ISO 527", "5A"),
        ("ISO 527-2/1A", "ISO 527", "1A"),
        ("ISO 527-2/1B", "ISO 527", "1B"),
    ],
)
def test_iso_extended_specimen_with_test_speed(raw: str, family: str, specimen: str) -> None:
    norm = normalize_test_standard(raw)
    assert norm.family == family
    assert norm.specimen_code == specimen


def test_anisotropy_direction_extraction_and_grade_exclusion() -> None:
    assert extract_anisotropy_direction("Tensile Strength (MD)") == "MD"
    assert extract_anisotropy_direction("machine direction") == "MD"
    assert extract_anisotropy_direction("纵向拉伸强度") == "MD"
    assert extract_anisotropy_direction("流动方向") == "MD"
    assert extract_anisotropy_direction("Tensile Strength (TD)") == "TD"
    assert extract_anisotropy_direction("transverse direction") == "TD"
    assert extract_anisotropy_direction("横向拉伸模量") == "TD"
    assert extract_anisotropy_direction("垂直方向") == "TD"
    # Ambiguous or non-matching
    assert extract_anisotropy_direction("MD/TD") is None
    assert extract_anisotropy_direction("PDMS CMD LTD") is None
    assert extract_anisotropy_direction(None) is None

    # MD/TD remain excluded as bogus grades
    ctx = DocumentGradeContext(polymer_family="PA66", allow_sample_codes=True)
    store = GradeStore()
    assert resolve_or_create_grade_id("MD", ctx, store).resolved is False
    assert resolve_or_create_grade_id("TD", ctx, store).resolved is False


def test_md_vs_td_do_not_merge_into_same_bucket() -> None:
    def _mk(prop_id: str, direction: str, val: float) -> GatedPropertyFact:
        return GatedPropertyFact(
            prop_id=prop_id,
            doc_id="d1",
            doc_revision="v1",
            block_id="b1",
            grade_id="g1",
            canonical_grade="FilmGrade",
            polymer_family="PE",
            property_category="Mechanical",
            property_name_std="tensile_strength",
            value_role="typical",
            value_relation="exact",
            si_lower=val,
            si_lower_inclusive=True,
            si_upper=val,
            si_upper_inclusive=True,
            is_approximate=False,
            si_unit="MPa",
            trust_level="model_extracted",
            review_status="auto_approved",
            scope_tag="public",
            match_certainty="strict_guaranteed",
            predicate_idx=0,
            conditions=ConditionEcho(
                condition_state="dry",
                condition_extra_json={"direction": direction},
            ),
            citation=CellCitation(doc_id="d1", block_id="b1", evidence_quote=str(val)),
        )

    f_md = _mk("p1", "MD", 45.0)
    f_td = _mk("p2", "TD", 32.0)
    buckets = _bucket_facts([f_md, f_td])
    assert len(buckets) == 2
    assert _multi_condition_warning(buckets) is True


# ---------------------------------------------------------------------------
# 2. Mode A Screening Upgrades
# ---------------------------------------------------------------------------


def test_ul94_partial_order_and_or_enum_and_thickness_envelope() -> None:
    assert UL94_ORDER == {"5VA": 5, "5VB": 4, "V-0": 3, "V-1": 2, "V-2": 1, "HB": 0}
    assert ul94_min_rating_set("V-0") == ("5VA", "5VB", "V-0")
    assert ul94_min_rating_set("V-1") == ("5VA", "5VB", "V-0", "V-1")
    assert ul94_min_rating_set("5VB") == ("5VA", "5VB")

    p_at_least = PropertyPredicate(
        property_name_std="ul94_rating",
        enum_value_std="V-0",
        ul94_at_least=True,
        condition_thickness_mm=1.6,
        thickness_envelope_max=True,
    )
    assert p_at_least.enum_values_std == ["5VA", "5VB", "V-0"]

    built = build_multi_property_query(MultiPropertyFilterQuery(predicates=[p_at_least]))
    assert "v.enum_value_std IN (" in built.sql
    assert "v.condition_thickness_mm <=" in built.sql
    assert "ABS(v.condition_thickness_mm" not in built.sql

    # Router wiring
    r_at_least = parse_structured_query("筛选 UL94 >= V-0 且厚度 <= 1.6 mm 的 PC 牌号")
    assert r_at_least.polymer_family == "PC"
    pr = r_at_least.predicates[0]
    assert pr.ul94_at_least is True
    assert pr.enum_values_std == ["5VA", "5VB", "V-0"]
    assert pr.condition_thickness_mm == pytest.approx(1.6)
    assert pr.thickness_envelope_max is True

    r_cn_at_least = parse_structured_query("筛选阻燃等级达到 V-0 及以上 且 1.6 mm 及以下 的 PC 牌号")
    assert r_cn_at_least.predicates[0].ul94_at_least is True
    assert r_cn_at_least.predicates[0].enum_values_std == ["5VA", "5VB", "V-0"]
    assert r_cn_at_least.predicates[0].thickness_envelope_max is True

    r_or = parse_structured_query("筛选 UL94 V-0 或 V-1 的 PC 牌号")
    assert r_or.predicates[0].enum_values_std == ["V-0", "V-1"]
    assert r_or.predicates[0].ul94_at_least is False

    r_or_en = parse_structured_query("Filter PC grades with UL94 V-0 or V-1")
    assert r_or_en.predicates[0].enum_values_std == ["V-0", "V-1"]


def test_cross_family_partial_grade_compare_and_multi_scope_raw_fact_isolation() -> None:
    q = MultiPropertyFilterQuery(
        polymer_families=["PC", "PA66"],
        grades=["GradeA", "GradeB"],
        allow_partial_grade_comparison=True,
        caller_scope_filter="project:alpha",
        extra_scope_filters=["public"],
        predicates=[
            PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=60.0),
            PropertyPredicate(property_name_std="hdt", comparator="gte", value_si=120.0),
        ],
    )
    built = build_multi_property_query(q)
    # Cross-family IN clause
    assert "UPPER(v.polymer_family) IN (" in built.sql
    assert built.params["polymer_family_0"] == "PC"
    assert built.params["polymer_family_1"] == "PA66"
    # UNION instead of INTERSECT for partial named-grade comparison
    assert "\n    UNION\n" in built.sql
    assert "\n    INTERSECT\n" not in built.sql
    # Strict per-scope raw_fact isolation!
    assert (
        "(v.scope_tag = %(caller_scope_filter)s AND v.trust_level IN ('raw_fact', 'model_extracted', 'expert_verified'))"
        in built.sql
    )
    assert (
        "(v.scope_tag = %(extra_scope_0)s AND v.trust_level IN ('model_extracted', 'expert_verified'))"
        in built.sql
    )
    assert built.params["caller_scope_filter"] == "project:alpha"
    assert built.params["extra_scope_0"] == "public"


class _FakeCursor:
    def __init__(self, responses: list[list[dict[str, Any]]]) -> None:
        self._responses = responses
        self._current: list[dict[str, Any]] = []
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def execute(self, sql: str, params: dict[str, Any]) -> None:
        self.calls.append((sql, dict(params)))
        self._current = self._responses.pop(0) if self._responses else []

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._current)


class _FakeConn:
    def __init__(self, responses: list[list[dict[str, Any]]]) -> None:
        self._cursor = _FakeCursor(responses)

    def cursor(self, **_kwargs: Any) -> _FakeCursor:
        return self._cursor


def test_near_miss_diagnostic_keeps_abstained_and_rows_empty() -> None:
    q = MultiPropertyFilterQuery(
        polymer_family="PA66",
        predicates=[
            PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=185.0),
            PropertyPredicate(property_name_std="ul94_rating", enum_value_std="V-0"),
        ],
    )
    # Call 1 (hard gate) -> 0 rows; Call 2 (near-miss diagnostic) -> candidate rows
    near_rows = [
        {
            "grade_id": "g_close",
            "canonical_grade": "PA66-GF30-Close",
            "polymer_family": "PA66",
            "doc_id": "d1",
            "property_name_std": "tensile_strength",
            "value_role": "typical",
            "value_relation": "exact",
            "si_lower": 175.0,
            "si_upper": 175.0,
            "si_unit": "MPa",
            "enum_value_std": None,
            "is_approximate": False,
        },
        {
            "grade_id": "g_close",
            "canonical_grade": "PA66-GF30-Close",
            "polymer_family": "PA66",
            "doc_id": "d1",
            "property_name_std": "ul94_rating",
            "value_role": "typical",
            "value_relation": "enum",
            "si_lower": None,
            "si_upper": None,
            "si_unit": "enum",
            "enum_value_std": "V-0",
            "is_approximate": False,
        },
        {
            "grade_id": "g_far",
            "canonical_grade": "PA66-Unfilled",
            "polymer_family": "PA66",
            "doc_id": "d2",
            "property_name_std": "tensile_strength",
            "value_role": "typical",
            "value_relation": "exact",
            "si_lower": 80.0,
            "si_upper": 80.0,
            "si_unit": "MPa",
            "enum_value_std": None,
            "is_approximate": False,
        },
    ]
    conn = _FakeConn([[], near_rows])
    res = execute_pg_gate(q, conn=conn)
    assert res.abstained is True
    assert res.abstention_reason == "empty_intersection"
    assert res.rows == []
    assert res.allowed_block_ids == []
    assert len(res.near_miss_candidates) == 1
    cand = res.near_miss_candidates[0]
    assert cand["grade_id"] == "g_close"
    assert cand["satisfied_count"] == 1
    assert cand["total_predicates"] == 2
    assert any("175 MPa" in g and ">= 185 MPa" in g and "-5.4%" in g for g in cand["predicate_gaps"])


def test_top_n_sorting_and_skyline_pareto_frontier() -> None:
    def _fact(gid: str, prop: str, val: float, doc_id: str) -> GatedPropertyFact:
        return GatedPropertyFact(
            prop_id=f"{gid}-{prop}",
            doc_id=doc_id,
            doc_revision="v1",
            block_id=f"b-{doc_id}",
            grade_id=gid,
            canonical_grade=gid,
            polymer_family="PA66",
            property_category="Mechanical",
            property_name_std=prop,
            value_role="typical",
            value_relation="exact",
            si_lower=val,
            si_lower_inclusive=True,
            si_upper=val,
            si_upper_inclusive=True,
            is_approximate=False,
            si_unit="MPa" if prop == "tensile_strength" else "g/cm3",
            trust_level="model_extracted",
            review_status="auto_approved",
            scope_tag="public",
            match_certainty="strict_guaranteed",
            predicate_idx=0,
            conditions=ConditionEcho(),
            citation=CellCitation(doc_id=doc_id, block_id=f"b-{doc_id}"),
        )

    # Objective: maximize tensile_strength (gte), minimize density (lte)
    # gA: (200 MPa, 1.35) -> Pareto optimal
    # gB: (170 MPa, 1.20) -> Pareto optimal
    # gC: (160 MPa, 1.38) -> dominated by both gA and gB!
    facts = [
        _fact("gC", "tensile_strength", 160.0, "dC"),
        _fact("gC", "density", 1.38, "dC"),
        _fact("gB", "tensile_strength", 170.0, "dB"),
        _fact("gB", "density", 1.20, "dB"),
        _fact("gA", "tensile_strength", 200.0, "dA"),
        _fact("gA", "density", 1.35, "dA"),
    ]
    q = MultiPropertyFilterQuery(
        predicates=[
            PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=100.0),
            PropertyPredicate(property_name_std="density", comparator="lte", value_si=1.5),
        ],
        sort_by="tensile_strength",
        sort_direction="desc",
        top_n=2,
        compute_pareto=True,
    )
    pareto = _compute_pareto_grade_ids(facts, q)
    assert pareto == ["gA", "gB"]

    sorted_top2 = _apply_sort_and_top_n(facts, q)
    assert [f.grade_id for f in sorted_top2 if f.property_name_std == "tensile_strength"] == [
        "gA",
        "gB",
    ]


# ---------------------------------------------------------------------------
# 3. Comparison Dual-Target Slot Reservation
# ---------------------------------------------------------------------------


def _mk_hit(
    cid: str,
    doc_id: str,
    family: str,
    body: str,
    *,
    header: str = "",
    exact_tokens: str = "",
    score: float = 0.8,
) -> SearchHit:
    return SearchHit(
        chunk_id=cid,
        score=score,
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_id=doc_id,
        block_id=cid,
        doc_type="PAPER",
        polymer_family=family,
        canonical_grade="",
        page_no=1,
        bbox_json="[]",
        trust_level="model_extracted",
        is_searchable=True,
        scope_tag="public",
        header_context=header,
        body_text=body,
        footnote_text="",
        searchable_text=body,
        exact_tokens=exact_tokens,
        channels=("dense",),
    )


def test_comparison_slot_reservation_guarantees_both_targets_and_respects_floor() -> None:
    # Target A (PC) dominates top 5 scores, Target B (PA66) sits at rank 6 above floor.
    pc_hits = [
        (_mk_hit(f"pc_{i}", f"doc_pc_{i}", "PC", f"PC flame retardant mechanism {i}"), 0.95 - i * 0.01)
        for i in range(5)
    ]
    pa_hit = (
        _mk_hit("pa_1", "doc_pa_1", "PA66", "PA66 char formation flame retardant mechanism"),
        0.72,
    )
    ranked = pc_hits + [pa_hit]

    plan = QueryPlan(
        original_query="对比 PC 和 PA66 的阻燃机理",
        standalone_query="对比 PC 和 PA66 的阻燃机理",
        query_lang="zh",
        intent="comparison",
        zh_query="对比 PC 和 PA66 的阻燃机理",
        en_query="compare PC and PA66 flame retardant mechanism",
        sub_queries=("PC 阻燃机理", "PA66 阻燃机理"),
        soft_families=("PC", "PA66"),
    )
    matchers = _build_comparison_matchers(
        "对比 PC 和 PA66 的阻燃机理",
        plan,
        [("PC 阻燃机理", [h for h, _s in pc_hits]), ("PA66 阻燃机理", [pa_hit[0]])],
    )
    selected = select_diverse_ranked_hits(
        ranked,
        top_k=5,
        max_chunks_per_doc=2,
        min_relevance_score=0.65,
        comparison_target_matchers=matchers,
        comparison_floor_ratio=0.35,
        comparison_min_score_floor=0.42,
    )
    fams = {h.polymer_family for h, _s in selected}
    assert fams == {"PC", "PA66"}
    assert len(selected) == 5

    # Below tau_floor garbage MUST NEVER be injected!
    garbage_pa = (
        _mk_hit("pa_bad", "doc_pa_bad", "PA66", "unrelated PA66 text"),
        0.20,
    )
    selected_no_garbage = select_diverse_ranked_hits(
        pc_hits + [garbage_pa],
        top_k=5,
        max_chunks_per_doc=2,
        min_relevance_score=0.65,
        comparison_target_matchers=matchers,
        comparison_floor_ratio=0.35,
        comparison_min_score_floor=0.42,
    )
    assert all(h.chunk_id != "pa_bad" for h, _s in selected_no_garbage)

    # MMR must not drop a reserved comparison slot placed past index top_k-1
    near_dups = [
        (_mk_hit(f"dup_{i}", f"doc_pc_{i}", "PC", f"same alpha beta gamma delta text {i}"), 0.90)
        for i in range(6)
    ]
    reserved_b = (
        _mk_hit("target_b", "doc_pa", "PA66", "PA66 unique mechanism details"),
        0.70,
    )
    mmr_out = _mmr_deduplicate_ranked(
        near_dups + [reserved_b],
        jaccard_threshold=0.78,
        top_k=5,
        protected_chunk_ids=frozenset({"target_b"}),
    )
    assert any(h.chunk_id == "target_b" for h, _s in mmr_out)


class _DummyIndex:
    def __init__(self, by_query: dict[str, list[SearchHit]]) -> None:
        self._by_query = by_query

    def channel_search(self, query_text: str, **_kwargs: Any) -> dict[str, list[SearchHit]]:
        hits = self._by_query.get(query_text, [])
        return {"dense": hits, "bm25": [], "exact": []}

    def hybrid_search(self, query_text: str, **_kwargs: Any) -> list[SearchHit]:
        return self._by_query.get(query_text, [])


class _UnifiedFakeRerank:
    _supports_unified_cross_lingual = True
    _rerank_model_id = "qwen3.7-text-rerank"

    def __init__(self, score_map: dict[str, float]) -> None:
        self._score_map = score_map

    def __call__(
        self,
        _query: str,
        documents: Sequence[str],
        top_n: int | None = None,
    ) -> list[tuple[int, float]]:
        scored = []
        for idx, doc in enumerate(documents):
            score = 0.70
            for key, val in self._score_map.items():
                if key in doc:
                    score = val
                    break
            scored.append((idx, score))
        scored.sort(key=lambda item: -item[1])
        return scored[:top_n] if top_n is not None else scored


def test_planned_comparison_end_to_end_reserves_both_targets() -> None:
    alpi_hits = [
        _mk_hit(f"alpi_{i}", f"doc_alpi_{i}", "EPOXY", f"二乙基次磷酸铝 环氧树脂 阻燃性能 实验 {i}", score=0.95 - i * 0.01)
        for i in range(6)
    ]
    np_hit = _mk_hit("np_1", "doc_np_1", "EPOXY", "氮磷超支化阻燃剂 环氧树脂 协同阻燃机理", score=0.90)
    plan = QueryPlan(
        original_query="比较二乙基次磷酸铝与氮磷超支化阻燃剂在环氧树脂中的阻燃性能",
        standalone_query="比较二乙基次磷酸铝与氮磷超支化阻燃剂在环氧树脂中的阻燃性能",
        query_lang="zh",
        intent="comparison",
        zh_query="比较二乙基次磷酸铝与氮磷超支化阻燃剂在环氧树脂中的阻燃性能",
        en_query="compare AlPi and N-P hyperbranched flame retardant in epoxy resin",
        sub_queries=("二乙基次磷酸铝 环氧树脂 阻燃性能", "氮磷超支化阻燃剂 环氧树脂 阻燃性能"),
        soft_families=("EPOXY",),
    )
    index = _DummyIndex(
        {
            plan.zh_query: alpi_hits + [np_hit],
            plan.en_query: alpi_hits + [np_hit],
            plan.sub_queries[0]: alpi_hits,
            plan.sub_queries[1]: [np_hit],
        }
    )
    score_map = {"氮磷超支化": 0.76}
    for i in range(6):
        score_map[f"实验 {i}"] = 0.96 - i * 0.01
    retriever = HybridRetriever(
        index_store=index,  # type: ignore[arg-type]
        embed_fn=lambda texts: [[1.0] * 4 for _ in texts],
        rerank_fn=_UnifiedFakeRerank(score_map),
        query_planner=lambda _q: plan,
    )
    res = retriever.search_literature(
        plan.zh_query,
        config=RetrievalConfig(top_k=5, max_chunks_per_doc=2, enable_bilingual_retrieval=True),
    )
    assert res.abstained is False
    returned_docs = {item.doc_id for item in res.items}
    assert "doc_np_1" in returned_docs
    assert any(d.startswith("doc_alpi_") for d in returned_docs)


# ---------------------------------------------------------------------------
# 4. Helium XHigh Adversarial Review Regression Tests
# ---------------------------------------------------------------------------


def test_sec01_sec02_raw_scope_whitespace_wildcard_and_retriever_reset() -> None:
    # Trailing newline / NUL in caller_scope_filter MUST NOT be stripped or admit raw_fact.
    for bad_scope in ("project:pa66\n", "project:pa66\x00", "project:*"):
        built = build_multi_property_query(
            MultiPropertyFilterQuery(
                caller_scope_filter=bad_scope,
                predicates=[
                    PropertyPredicate(
                        property_name_std="tensile_strength", comparator="gte", value_si=100.0
                    )
                ],
            )
        )
        assert "raw_fact" not in built.sql.lower()
        assert built.params["caller_scope_filter"] == bad_scope

    # extra_scope_filters rejects whitespace, control chars, wildcards, and empty strings.
    for invalid_extra in (" public", "project:a\n", "project:a\x00", "project:*", ""):
        with pytest.raises(ValueError):
            MultiPropertyFilterQuery(
                extra_scope_filters=[invalid_extra],
                predicates=[
                    PropertyPredicate(
                        property_name_std="tensile_strength", comparator="gte", value_si=100.0
                    )
                ],
            )

    # HybridRetriever.query() strips extra_scope_filters when caller_scope_filter overrides.
    captured_queries: list[MultiPropertyFilterQuery] = []
    from polymer_kb.query import retriever as retriever_mod

    orig_gate = retriever_mod.execute_pg_gate

    def spy_gate(q: MultiPropertyFilterQuery, **_kwargs: Any) -> Any:
        captured_queries.append(q)
        return orig_gate(q, conn=_FakeConn([[]]))

    retriever_mod.execute_pg_gate = spy_gate  # type: ignore[assignment]
    try:
        r = HybridRetriever(
            index_store=_DummyIndex({}),  # type: ignore[arg-type]
            embed_fn=lambda texts: [[1.0] * 4 for _ in texts],
        )
        sq = MultiPropertyFilterQuery(
            caller_scope_filter="project:alpha",
            extra_scope_filters=["public"],
            predicates=[
                PropertyPredicate(
                    property_name_std="tensile_strength", comparator="gte", value_si=100.0
                )
            ],
        )
        r.query("PA66 tensile >= 100 MPa", structured_query=sq, caller_scope_filter="public")
        assert len(captured_queries) == 1
        assert captured_queries[0].caller_scope_filter == "public"
        assert captured_queries[0].extra_scope_filters is None
    finally:
        retriever_mod.execute_pg_gate = orig_gate


def test_sec_http_poc_public_key_rejected_403_on_extra_scope_filters() -> None:
    from fastapi.testclient import TestClient

    from polymer_kb.api.app import create_app
    from polymer_kb.api.auth import AuthPolicy, AuthPrincipal

    policy = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "pub-key": AuthPrincipal(
                caller_id="public_user",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            )
        },
    )
    app = create_app(auth_policy=policy)
    client = TestClient(app)
    headers = {"X-API-Key": "pub-key"}

    endpoints_and_payloads = [
        (
            "/api/v1/query/properties",
            {
                "caller_scope_filter": "public",
                "extra_scope_filters": ["project:secret"],
                "predicates": [
                    {"property_name_std": "tensile_strength", "comparator": "gte", "value_si": 100}
                ],
            },
        ),
        (
            "/api/v1/query",
            {
                "query": "PA66 tensile strength >= 100 MPa",
                "caller_scope_filter": "public",
                "extra_scope_filters": ["project:secret"],
            },
        ),
        (
            "/api/v1/answer",
            {
                "query": "PA66 tensile strength >= 100 MPa",
                "caller_scope_filter": "public",
                "extra_scope_filters": ["project:secret"],
            },
        ),
        (
            "/api/v1/answer/stream",
            {
                "query": "PA66 tensile strength >= 100 MPa",
                "caller_scope_filter": "public",
                "extra_scope_filters": ["project:secret"],
            },
        ),
    ]
    for path, body in endpoints_and_payloads:
        resp = client.post(path, json=body, headers=headers)
        assert resp.status_code == 403, f"Expected 403 on {path}, got {resp.status_code}: {resp.text}"


def test_mod01_mod02_near_miss_conditions_doc_join_zero_target_and_pareto_before_top_n() -> None:
    # 1. Condition mismatch (UL94 V-0 @ 3.2 mm vs required <= 1.6 mm) MUST NOT be satisfied!
    q_cond = MultiPropertyFilterQuery(
        polymer_family="PC",
        predicates=[
            PropertyPredicate(
                property_name_std="ul94_rating",
                enum_value_std="V-0",
                condition_thickness_mm=1.6,
                thickness_envelope_max=True,
            )
        ],
    )
    cond_rows = [
        {
            "grade_id": "g_thick",
            "canonical_grade": "PC-Thick",
            "polymer_family": "PC",
            "doc_id": "d1",
            "property_name_std": "ul94_rating",
            "value_role": "typical",
            "value_relation": "enum",
            "si_lower": None,
            "si_upper": None,
            "si_unit": "enum",
            "enum_value_std": "V-0",
            "is_approximate": False,
            "condition_thickness_mm": 3.2,
        }
    ]
    res_cond = execute_pg_gate(q_cond, conn=_FakeConn([[], cond_rows]))
    assert res_cond.abstained is True
    assert len(res_cond.near_miss_candidates) == 1
    assert res_cond.near_miss_candidates[0]["satisfied_count"] == 0
    assert any(
        "condition mismatch" in g and "3.2" in g
        for g in res_cond.near_miss_candidates[0]["predicate_gaps"]
    )

    # 2. allow_cross_doc_join=False: split across doc_A and doc_B MUST report satisfied_count=1 (NOT 2!)
    q_split = MultiPropertyFilterQuery(
        allow_cross_doc_join=False,
        predicates=[
            PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=150.0),
            PropertyPredicate(property_name_std="ul94_rating", enum_value_std="V-0"),
        ],
    )
    split_rows = [
        {
            "grade_id": "g_split",
            "canonical_grade": "PA66-Split",
            "polymer_family": "PA66",
            "doc_id": "doc_A",
            "property_name_std": "tensile_strength",
            "value_role": "typical",
            "value_relation": "exact",
            "si_lower": 180.0,
            "si_upper": 180.0,
            "si_unit": "MPa",
            "enum_value_std": None,
            "is_approximate": False,
        },
        {
            "grade_id": "g_split",
            "canonical_grade": "PA66-Split",
            "polymer_family": "PA66",
            "doc_id": "doc_B",
            "property_name_std": "ul94_rating",
            "value_role": "typical",
            "value_relation": "enum",
            "si_lower": None,
            "si_upper": None,
            "si_unit": "enum",
            "enum_value_std": "V-0",
            "is_approximate": False,
        },
    ]
    res_split = execute_pg_gate(q_split, conn=_FakeConn([[], split_rows]))
    assert len(res_split.near_miss_candidates) == 1
    assert res_split.near_miss_candidates[0]["satisfied_count"] == 1
    assert res_split.near_miss_candidates[0]["predicate_gaps"]

    # 3. target == 0.0 absolute delta formatting (no division by 1e-9!)
    q_zero = MultiPropertyFilterQuery(
        predicates=[
            PropertyPredicate(property_name_std="water_absorption_24h", comparator="lte", value_si=0.0),
            PropertyPredicate(property_name_std="ul94_rating", enum_value_std="V-0"),
        ]
    )
    zero_rows = [
        {
            "grade_id": "g_zero",
            "canonical_grade": "ZeroTest",
            "polymer_family": "PA66",
            "doc_id": "d1",
            "property_name_std": "water_absorption_24h",
            "value_role": "typical",
            "value_relation": "exact",
            "si_lower": 0.05,
            "si_upper": 0.05,
            "si_unit": "%",
            "enum_value_std": None,
            "is_approximate": False,
        },
        {
            "grade_id": "g_zero",
            "canonical_grade": "ZeroTest",
            "polymer_family": "PA66",
            "doc_id": "d1",
            "property_name_std": "ul94_rating",
            "value_role": "typical",
            "value_relation": "enum",
            "si_lower": None,
            "si_upper": None,
            "si_unit": "enum",
            "enum_value_std": "V-0",
            "is_approximate": False,
        },
    ]
    res_zero = execute_pg_gate(q_zero, conn=_FakeConn([[], zero_rows]))
    gaps = " ".join(res_zero.near_miss_candidates[0]["predicate_gaps"])
    assert "+0.05 %" in gaps
    assert "5000000" not in gaps

    # 4. Pareto computed BEFORE top_n slicing (so top_n=1 still reports both Pareto-optimal grades!)
    def _row(gid: str, doc_id: str, prop: str, lo: float, hi: float) -> dict[str, Any]:
        return {
            "prop_id": f"{gid}-{doc_id}-{prop}",
            "doc_id": doc_id,
            "doc_revision": "v1",
            "block_id": f"b-{doc_id}",
            "grade_id": gid,
            "canonical_grade": gid,
            "polymer_family": "PA66",
            "manufacturer": None,
            "property_category": "Mechanical",
            "property_name_std": prop,
            "property_name_raw": prop,
            "value_role": "typical",
            "raw_value_str": str(lo),
            "raw_unit": "MPa" if prop == "tensile_strength" else "g/cm3",
            "value_relation": "range_closed" if lo != hi else "exact",
            "si_lower": lo,
            "si_lower_inclusive": True,
            "si_upper": hi,
            "si_upper_inclusive": True,
            "is_approximate": False,
            "si_unit": "MPa" if prop == "tensile_strength" else "g/cm3",
            "enum_value_std": None,
            "trust_level": "model_extracted",
            "review_status": "auto_approved",
            "scope_tag": "public",
            "test_standard_raw": None,
            "test_standard_family": None,
            "specimen_code": None,
            "condition_state": "dry",
            "condition_temp_c": None,
            "condition_humidity_pct": None,
            "condition_load_mpa": None,
            "condition_thickness_mm": None,
            "condition_frequency_hz": None,
            "condition_extra_json": {},
            "evidence_quote": str(lo),
            "evidence_page": 1,
            "evidence_bbox": None,
            "source_row_idx": 1,
            "source_col_idx": 1,
            "bound_col_header": prop,
            "bound_footnote_markers": [],
            "match_certainty": "strict_guaranteed",
            "predicate_idx": 0,
        }

    q_pareto = MultiPropertyFilterQuery(
        predicates=[
            PropertyPredicate(property_name_std="tensile_strength", comparator="gte", value_si=100.0),
            PropertyPredicate(property_name_std="density", comparator="lte", value_si=1.5),
        ],
        sort_by="tensile_strength",
        sort_direction="desc",
        top_n=1,
        compute_pareto=True,
    )
    gate_rows = [
        _row("gA", "dA", "tensile_strength", 180.0, 220.0),  # conservative desc lower=180
        _row("gA", "dA", "density", 1.35, 1.35),
        _row("gB", "dB", "tensile_strength", 190.0, 195.0),  # conservative desc lower=190 -> wins sort!
        _row("gB", "dB", "density", 1.20, 1.20),
    ]
    res_pareto = execute_pg_gate(q_pareto, conn=_FakeConn([gate_rows]))
    # Both gA and gB are Pareto-optimal (or gB dominates gA under conservative lower=180 vs 190 & density 1.20 vs 1.35)
    assert res_pareto.rows and {r.grade_id for r in res_pareto.rows} == {"gB"}
    # Now with trade-off: gA lower=200 density=1.35, gB lower=190 density=1.20 -> BOTH Pareto, top_n=1 keeps gA!
    gate_rows_tradeoff = [
        _row("gA", "dA", "tensile_strength", 200.0, 210.0),
        _row("gA", "dA", "density", 1.35, 1.35),
        _row("gB", "dB", "tensile_strength", 190.0, 250.0),
        _row("gB", "dB", "density", 1.20, 1.20),
    ]
    res_trade = execute_pg_gate(q_pareto, conn=_FakeConn([gate_rows_tradeoff]))
    assert res_trade.pareto_grade_ids == ["gA", "gB"]
    assert {r.grade_id for r in res_trade.rows} == {"gA"}


def test_ret01_ret02_top1_preserved_at_topk2_and_ascii_word_boundaries() -> None:
    # RET-01: top_k=2 MUST preserve ranked[0] even when neither target matcher matches ranked[0].
    h_top1 = (_mk_hit("top1", "doc_top1", "MULTI", "overall best overview"), 0.99)
    h_a = (_mk_hit("h_a", "doc_a", "PC", "PC target details"), 0.80)
    h_b = (_mk_hit("h_b", "doc_b", "PA66", "PA66 target details"), 0.78)
    selected = select_diverse_ranked_hits(
        [h_top1, h_a, h_b],
        top_k=2,
        max_chunks_per_doc=2,
        min_relevance_score=0.25,
        comparison_target_matchers=[
            lambda h: h.polymer_family == "PC",
            lambda h: h.polymer_family == "PA66",
        ],
    )
    assert len(selected) == 2
    assert selected[0][0].chunk_id == "top1"

    # RET-02: "PE" must NOT match "performance"; "PP" must NOT match "application".
    plan = QueryPlan(
        original_query="Compare PE and PP thermal stability",
        standalone_query="Compare PE and PP thermal stability",
        query_lang="en",
        intent="comparison",
        zh_query="对比 PE 和 PP 的热稳定性",
        en_query="Compare PE and PP thermal stability",
        sub_queries=("PE thermal stability", "PP thermal stability"),
        soft_families=("PE", "PP"),
    )
    matchers = _build_comparison_matchers(
        "Compare PE and PP thermal stability",
        plan,
        [("PE thermal stability", []), ("PP thermal stability", [])],
    )
    h_perf = _mk_hit("perf", "doc_x", "MULTI", "high performance application polymer")
    assert matchers[0](h_perf) is False
    assert matchers[1](h_perf) is False
    assert matchers[0](_mk_hit("pe_ok", "doc_pe", "MULTI", "blended PE film")) is True
    assert matchers[1](_mk_hit("pp_ok", "doc_pp", "MULTI", "isotactic PP sheet")) is True


def test_rtr01_rtr02_dom01_ul94_or_at_least_units_and_overflow() -> None:
    # RTR-01: "UL94 >= V-1 或 V-0" expands union to include 5VA and 5VB.
    r_union = parse_structured_query("筛选 UL94 >= V-1 或 V-0 的 PC 牌号")
    assert r_union.predicates[0].enum_values_std == ["5VA", "5VB", "V-0", "V-1"]

    # RTR-02: kg/m³ and Ω·m parse cleanly in Mode A.
    r_dens = parse_structured_query("密度 <= 1200 kg/m³")
    assert r_dens.predicates[0].property_name_std == "density"
    assert r_dens.predicates[0].comparator == "lte"
    assert r_dens.predicates[0].value_si == pytest.approx(1.2)

    r_vr = parse_structured_query("体积电阻率 >= 100000 Ω·m")
    assert r_vr.predicates[0].property_name_std == "volume_resistivity"
    assert r_vr.predicates[0].comparator == "gte"
    assert r_vr.predicates[0].value_si == pytest.approx(1e7)

    # DOM-01: Ohm·cm / Ohm·m endpoints and overflow protection.
    parsed_ohm = parse_value_expression("1 Ohm·cm ~ 10 Ohm·cm")
    assert parsed_ohm.value_relation == "range_closed"
    assert parsed_ohm.raw_lower == pytest.approx(1.0)
    assert parsed_ohm.raw_upper == pytest.approx(10.0)

    with pytest.raises(InvalidIntervalError):
        parse_value_expression("10^{999}")
    with pytest.raises(InvalidIntervalError):
        parse_value_expression("2.0×10^{999}")
