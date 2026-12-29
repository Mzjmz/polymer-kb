"""Wave 12.1 (W12-01) tests: 34 polymer families, 26 properties, global standards."""

from __future__ import annotations

from pathlib import Path

import pytest

from polymer_kb.domain.bilingual import (
    match_en_zh_glossary_terms,
    match_glossary_terms,
)
from polymer_kb.domain.families import (
    POLYMER_FAMILIES,
    detect_polymer_subfamily,
    infer_polymer_family,
)
from polymer_kb.domain.identity import extract_exact_tokens
from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    UnsupportedUnitError,
    normalize_property_value,
)
from polymer_kb.domain.standards import normalize_test_standard
from polymer_kb.query.models import (
    CellCitation,
    ConditionEcho,
    GatedPropertyFact,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.pg_gate import (
    _MIN_IS_BETTER_PROPS,
    _compute_pareto_grade_ids,
    _eval_predicate_near_miss,
)
from polymer_kb.query.router import (
    StructuredParseError,
    detect_query_intent_signals,
    parse_structured_query,
    route_query,
)

_ROOT = Path(__file__).resolve().parents[1]

_ORIGINAL_17_FAMILIES = (
    "PA66",
    "PC",
    "EPOXY",
    "MULTI",
    "PA6",
    "PLA",
    "PEEK",
    "TPU",
    "PU",
    "PSU",
    "PBAT",
    "PET",
    "PE",
    "PP",
    "PI",
    "PDMS",
    "PVDF",
)
_NEW_17_FAMILIES = (
    "PPA",
    "PPS",
    "LCP",
    "PEI",
    "ABS",
    "POM",
    "PBT",
    "PA12",
    "PA11",
    "PA46",
    "PA612",
    "PA9T",
    "PA10T",
    "PES",
    "PPSU",
    "PMMA",
    "PTFE",
)
_ALL_34_FAMILIES = _ORIGINAL_17_FAMILIES + _NEW_17_FAMILIES

_ORIGINAL_17_PROPERTIES = (
    "density",
    "water_absorption_24h",
    "mold_shrinkage",
    "tensile_strength",
    "tensile_modulus",
    "elongation_at_break",
    "flexural_strength",
    "flexural_modulus",
    "notched_impact_kj_m2",
    "notched_impact_j_m",
    "hdt",
    "glass_transition_temp",
    "melting_temp",
    "cte",
    "volume_resistivity",
    "dielectric_constant",
    "ul94_rating",
)
_NEW_9_PROPERTIES = (
    "melt_flow_rate",
    "limiting_oxygen_index",
    "comparative_tracking_index",
    "glow_wire_ignition_temp",
    "glow_wire_flammability_index",
    "vicat_softening_temp",
    "flexural_strain",
    "compressive_strength",
    "dissipation_factor",
)
_NEW_7_PROPERTIES = (
    "unnotched_impact_kj_m2",
    "unnotched_impact_j_m",
    "shore_hardness_d",
    "shore_hardness_a",
    "surface_resistivity",
    "dielectric_strength",
    "thermal_conductivity",
)


def _make_fact(
    grade_id: str,
    prop_name: str,
    si_lower: float,
    si_upper: float,
    si_unit: str,
    *,
    doc_id: str = "doc1",
) -> GatedPropertyFact:
    return GatedPropertyFact(
        prop_id=f"{grade_id}:{prop_name}",
        doc_id=doc_id,
        doc_revision="1",
        block_id=f"blk_{grade_id}_{prop_name}",
        grade_id=grade_id,
        canonical_grade=grade_id,
        polymer_family="PA66",
        manufacturer=None,
        property_category="Mechanical",
        property_name_std=prop_name,
        property_name_raw=prop_name,
        value_role="typical",
        raw_value_str=str(si_lower),
        raw_unit=si_unit,
        value_relation="exact",
        si_lower=si_lower,
        si_lower_inclusive=True,
        si_upper=si_upper,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit=si_unit,
        enum_value_std=None,
        trust_level="model_extracted",
        review_status="auto_approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=ConditionEcho(condition_state="dry"),
        citation=CellCitation(doc_id=doc_id, block_id=f"blk_{grade_id}_{prop_name}"),
    )


def test_sql_007_expands_all_34_families_and_keeps_001_006_intact() -> None:
    sql_007 = (_ROOT / "sql" / "007_expand_commercial_ontology.sql").read_text(encoding="utf-8")
    sql_002 = (_ROOT / "sql" / "002_expand_polymer_families.sql").read_text(encoding="utf-8")
    assert "DROP CONSTRAINT IF EXISTS chk_rd_polymer_family" in sql_007
    assert "DROP CONSTRAINT IF EXISTS chk_mg_polymer_family" in sql_007
    assert "DROP CONSTRAINT IF EXISTS chk_rp_polymer_family" in sql_007
    for fam in _ALL_34_FAMILIES:
        assert sql_007.count(f"'{fam}'") >= 3, f"missing {fam} in sql/007"
    assert "'PPA'" not in sql_002
    assert "'PPSU'" not in sql_002
    assert set(POLYMER_FAMILIES) == set(_ALL_34_FAMILIES)
    assert len(POLYMER_FAMILIES) == 34


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("聚邻苯二甲酰胺高温连接器", "PPA"),
        ("polyphthalamide GF30", "PPA"),
        ("PPA automotive housing", "PPA"),
        ("聚苯硫醚复合材料", "PPS"),
        ("polyphenylene sulfide resin", "PPS"),
        ("PPS injection grade", "PPS"),
        ("液晶聚合物薄膜", "LCP"),
        ("liquid crystal polymer connector", "LCP"),
        ("LCP substrate", "LCP"),
        ("聚醚酰亚胺航空件", "PEI"),
        ("polyetherimide sheet", "PEI"),
        ("PEI aerospace", "PEI"),
        ("丙烯腈-丁二烯-苯乙烯共聚物", "ABS"),
        ("acrylonitrile butadiene styrene", "ABS"),
        ("ABS appliance housing", "ABS"),
        ("聚甲醛齿轮", "POM"),
        ("polyoxymethylene homopolymer", "POM"),
        ("POM bearing", "POM"),
        ("聚对苯二甲酸丁二醇酯", "PBT"),
        ("polybutylene terephthalate", "PBT"),
        ("PBT GF30", "PBT"),
        ("聚对苯二甲酸-己二酸丁二醇酯", "PBAT"),
        ("尼龙 12 输油管", "PA12"),
        ("PA 12 tubing", "PA12"),
        ("PA12 elastomer", "PA12"),
        ("尼龙 11 生物基", "PA11"),
        ("PA 11 film", "PA11"),
        ("尼龙 46 耐高温", "PA46"),
        ("PA 46 connector", "PA46"),
        ("尼龙 612 单丝", "PA612"),
        ("PA 6.12 cable jacket", "PA612"),
        ("尼龙 9T LED 支架", "PA9T"),
        ("PA 9T SMT", "PA9T"),
        ("尼龙 10T 反射杯", "PA10T"),
        ("PA 10T grade", "PA10T"),
        ("聚醚砜超滤膜", "PES"),
        ("polyethersulfone hollow fiber", "PES"),
        ("PES membrane", "PES"),
        ("聚苯砜奶瓶", "PPSU"),
        ("polyphenylsulfone tray", "PPSU"),
        ("PPSU medical", "PPSU"),
        ("polysulfone membrane", "PSU"),
        ("聚砜膜", "PSU"),
        ("聚甲基丙烯酸甲酯光学板", "PMMA"),
        ("polymethyl methacrylate", "PMMA"),
        ("PMMA lens", "PMMA"),
        ("聚四氟乙烯密封圈", "PTFE"),
        ("polytetrafluoroethylene gasket", "PTFE"),
        ("PTFE coating", "PTFE"),
        ("PA 6.6 composite", "PA66"),
        ("尼龙6", "PA6"),
        ("PCSPEC filler", "MULTI"),
        ("PA610 filament", "MULTI"),
        ("聚丙烯复合材料", "PP"),
        ("聚乙烯薄膜", "PE"),
        ("聚酰亚胺薄膜", "PI"),
    ],
)
def test_infer_polymer_family_34_families_and_boundaries(text: str, expected: str) -> None:
    assert infer_polymer_family(text) == expected


def test_pes_and_ppsu_are_first_class_and_subfamily_helper_kept() -> None:
    assert infer_polymer_family("PES membrane") == "PES"
    assert infer_polymer_family("PES membrane", allow_superfamily_fallback=True) == "PES"
    assert infer_polymer_family("PPSU tray") == "PPSU"
    assert infer_polymer_family("polysulfone membrane") == "PSU"
    assert detect_polymer_subfamily("PES membrane") == "PES"
    assert detect_polymer_subfamily("PPSU tray") == "PPSU"
    assert detect_polymer_subfamily("polysulfone membrane") == "PSU"
    assert detect_polymer_subfamily("PC blend") is None


def test_vocabulary_has_33_properties_and_preserves_original_17() -> None:
    keys = tuple(PROPERTY_VOCABULARY)
    assert len(keys) == 33
    assert keys[:17] == _ORIGINAL_17_PROPERTIES
    assert keys[17:26] == _NEW_9_PROPERTIES
    assert keys[26:33] == _NEW_7_PROPERTIES


@pytest.mark.parametrize(
    ("prop", "raw", "unit", "expected", "si_unit"),
    [
        ("melt_flow_rate", "12.5", "g/10min", 12.5, "g/10min"),
        ("melt_flow_rate", "12.5", "g/10 min", 12.5, "g/10min"),
        ("melt_flow_rate", "12.5", "dg/min", 12.5, "g/10min"),
        ("limiting_oxygen_index", "28.5", "%", 28.5, "%"),
        ("limiting_oxygen_index", "30", "vol%", 30.0, "%"),
        ("comparative_tracking_index", "600", "V", 600.0, "V"),
        ("comparative_tracking_index", "400", "volt", 400.0, "V"),
        ("comparative_tracking_index", "250", "volts", 250.0, "V"),
        ("glow_wire_ignition_temp", "775", "°C", 775.0, "degC"),
        ("glow_wire_ignition_temp", "1048.15", "K", 775.0, "degC"),
        ("glow_wire_flammability_index", "960", "℃", 960.0, "degC"),
        ("glow_wire_flammability_index", "1760", "°F", 960.0, "degC"),
        ("vicat_softening_temp", "105", "degC", 105.0, "degC"),
        ("vicat_softening_temp", "212", "°F", 100.0, "degC"),
        ("flexural_strain", "3.2", "%", 3.2, "%"),
        ("compressive_strength", "120", "MPa", 120.0, "MPa"),
        ("compressive_strength", "0.15", "GPa", 150.0, "MPa"),
        ("compressive_strength", "10000", "psi", 68.9476, "MPa"),
        ("dissipation_factor", "0.002", "", 0.002, "1"),
        ("dissipation_factor", "0.002", "-", 0.002, "1"),
        ("dissipation_factor", "0.002", "1", 0.002, "1"),
        ("dissipation_factor", "0.002", "dimensionless", 0.002, "1"),
        ("dissipation_factor", "10^-4", "1", 1e-4, "1"),
        ("dissipation_factor", "2.5×10^-4", "", 2.5e-4, "1"),
    ],
)
def test_new_9_properties_normalize(
    prop: str, raw: str, unit: str, expected: float, si_unit: str
) -> None:
    res = normalize_property_value(prop, raw, unit)
    assert res.ok is True
    assert res.si_unit == si_unit
    assert res.si_lower is not None
    assert res.si_lower == pytest.approx(expected, rel=1e-4, abs=1e-6)


@pytest.mark.parametrize(
    ("prop", "bad_unit"),
    [
        ("melt_flow_rate", "cm3/10min"),
        ("melt_flow_rate", "cm³/10min"),
        ("dissipation_factor", "%"),
        ("dissipation_factor", "MPa"),
        ("limiting_oxygen_index", "MPa"),
        ("comparative_tracking_index", "kV"),
    ],
)
def test_new_properties_reject_mismatched_units(prop: str, bad_unit: str) -> None:
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value(prop, "10", bad_unit)


def test_new_properties_physical_bounds() -> None:
    assert normalize_property_value("melt_flow_rate", "0.001", "g/10min").ok is False
    assert normalize_property_value("limiting_oxygen_index", "5", "%").ok is False
    assert normalize_property_value("comparative_tracking_index", "20", "V").ok is False
    assert normalize_property_value("glow_wire_ignition_temp", "100", "°C").ok is False
    assert normalize_property_value("dissipation_factor", "2.0", "1").ok is False
    assert normalize_property_value("compressive_strength", "1500", "MPa").ok is False
    assert (
        normalize_property_value(
            "compressive_strength", "1500", "MPa", allow_specialty_bounds=True
        ).ok
        is True
    )


@pytest.mark.parametrize(
    ("raw", "family", "specimen"),
    [
        ("ISO 527-2 (1A)", "ISO 527", "1A"),
        ("ASTM D638 Type I", "ASTM D638", "Type I"),
        ("UL 94", "UL 94", None),
        ("IEC 60112", "IEC 60112", None),
        ("GB/T 1040.2-2022", "GB/T 1040", None),
        ("GB/T 1040.2 (1A)", "GB/T 1040", "1A"),
        ("GB 4943.1", "GB 4943", None),
        ("JIS K 7161-2", "JIS K 7161", None),
        ("JIS K7161", "JIS K 7161", None),
        ("DIN 53455", "DIN 53455", None),
        ("DIN EN ISO 527-2", "ISO 527", None),
        ("EN ISO 527-2 (1A)", "ISO 527", "1A"),
        ("EN 45545-2", "EN 45545", None),
        ("DIN EN 45545-2:2020", "EN 45545", None),
    ],
)
def test_normalize_global_test_standards(raw: str, family: str, specimen: str | None) -> None:
    norm = normalize_test_standard(raw)
    assert norm.family == family
    assert norm.specimen_code == specimen


def test_identity_tokens_keep_global_standards_and_new_acronyms() -> None:
    assert "GB/T" in extract_exact_tokens("GB/T 1040")
    assert "1040" in extract_exact_tokens("GB/T 1040")
    assert "JIS" in extract_exact_tokens("JIS K 7161")
    assert "K7161" in extract_exact_tokens("JIS K 7161")
    assert "DIN" in extract_exact_tokens("DIN 53455")
    assert "53455" in extract_exact_tokens("DIN 53455")
    assert "EN" in extract_exact_tokens("EN 45545")
    assert "45545" in extract_exact_tokens("EN 45545")
    tokens = set(
        extract_exact_tokens(
            "PPA PPS LCP PEI ABS POM PBT PA12 PA46 PA9T PA10T PES PPSU PMMA PTFE MFR LOI CTI GWIT GWFI"
        )
    )
    expected = {
        "PPA",
        "PPS",
        "LCP",
        "PEI",
        "ABS",
        "POM",
        "PBT",
        "PA12",
        "PA46",
        "PA9T",
        "PA10T",
        "PES",
        "PPSU",
        "PMMA",
        "PTFE",
        "MFR",
        "LOI",
        "CTI",
        "GWIT",
        "GWFI",
    }
    assert expected.issubset(tokens)


def test_bilingual_glossary_new_families_and_properties() -> None:
    zh_hits = {
        zh for zh, _en in match_glossary_terms(
            "聚邻苯二甲酰胺与液晶聚合物的熔体流动速率、相比漏电起痕指数、灼热丝起燃温度、"
            "灼热丝可燃性指数、维卡软化温度、弯曲应变、压缩强度和介电损耗因数"
        )
    }
    assert {
        "聚邻苯二甲酰胺",
        "液晶聚合物",
        "熔体流动速率",
        "相比漏电起痕指数",
        "灼热丝起燃温度",
        "灼热丝可燃性指数",
        "维卡软化温度",
        "弯曲应变",
        "压缩强度",
        "介电损耗因数",
    }.issubset(zh_hits)

    en_hits = {
        en for en, _zh in match_en_zh_glossary_terms(
            "PPA LCP PA12 MFR LOI CTI GWIT GWFI Vicat softening temperature "
            "flexural strain compressive strength dissipation factor"
        )
    }
    assert {
        "PPA",
        "LCP",
        "PA12",
        "MFR",
        "LOI",
        "CTI",
        "GWIT",
        "GWFI",
        "vicat softening temperature",
        "flexural strain",
        "compressive strength",
        "dissipation factor",
    }.issubset(en_hits)

    # Lowercase prose words must not false-trigger short uppercase polymer acronyms.
    assert match_en_zh_glossary_terms("the abs value of the signal") == []


@pytest.mark.parametrize(
    ("query", "family", "prop", "comparator", "value"),
    [
        ("PPA tensile strength >= 150 MPa", "PPA", "tensile_strength", "gte", 150.0),
        ("PPSU Tg >= 220 °C", "PPSU", "glass_transition_temp", "gte", 220.0),
        ("PES 玻璃化转变温度 >= 210 °C", "PES", "glass_transition_temp", "gte", 210.0),
        ("PA12 熔点 >= 175 °C", "PA12", "melting_temp", "gte", 175.0),
        ("ABS 维卡软化温度 >= 95 °C", "ABS", "vicat_softening_temp", "gte", 95.0),
        ("PP MFR >= 10 g/10min", "PP", "melt_flow_rate", "gte", 10.0),
        ("PP 熔融指数 >= 10 g/10 min", "PP", "melt_flow_rate", "gte", 10.0),
        ("PE MFR >= 2.5 dg/min", "PE", "melt_flow_rate", "gte", 2.5),
        ("PA66 LOI >= 30%", "PA66", "limiting_oxygen_index", "gte", 30.0),
        ("PC 极限氧指数 >= 28 vol%", "PC", "limiting_oxygen_index", "gte", 28.0),
        ("PBT CTI >= 600 V", "PBT", "comparative_tracking_index", "gte", 600.0),
        ("PA66 灼热丝起燃温度 >= 775 °C", "PA66", "glow_wire_ignition_temp", "gte", 775.0),
        ("PA66 GWFI >= 960 °C", "PA66", "glow_wire_flammability_index", "gte", 960.0),
        ("PC 弯曲应变 >= 5%", "PC", "flexural_strain", "gte", 5.0),
        ("POM 压缩强度 >= 90 MPa", "POM", "compressive_strength", "gte", 90.0),
        ("LCP dissipation factor <= 0.002", "LCP", "dissipation_factor", "lte", 0.002),
        ("LCP 介电损耗因数 <= 2×10^-4", "LCP", "dissipation_factor", "lte", 2e-4),
    ],
)
def test_router_parses_new_families_and_properties(
    query: str, family: str, prop: str, comparator: str, value: float
) -> None:
    decision = route_query(query)
    assert decision.mode == "A"
    parsed = parse_structured_query(query)
    assert parsed.polymer_family == family
    pred = parsed.predicates[0]
    assert pred.property_name_std == prop
    assert pred.comparator == comparator
    assert pred.value_si == pytest.approx(value, rel=1e-4)


def test_router_extracts_global_standards_and_rejects_mvr() -> None:
    parsed_gb = parse_structured_query("PA66 拉伸强度 >= 120 MPa (GB/T 1040.2-2022)")
    assert parsed_gb.predicates[0].test_standard_family == "GB/T 1040"

    parsed_din_iso = parse_structured_query("PBT tensile strength >= 50 MPa DIN EN ISO 527-2")
    assert parsed_din_iso.predicates[0].test_standard_family == "ISO 527"

    parsed_jis = parse_structured_query("POM tensile strength >= 60 MPa JIS K 7161-2")
    assert parsed_jis.predicates[0].test_standard_family == "JIS K 7161"

    parsed_loi = parse_structured_query("PA66 极限氧指数 >= 30% GB/T 2406.2")
    assert parsed_loi.predicates[0].test_standard_family == "GB/T 2406"

    parsed_cti = parse_structured_query("PBT CTI >= 600 V IEC 60112")
    assert parsed_cti.predicates[0].test_standard_family == "IEC 60112"

    # Dual dimensionless properties (dielectric_constant + dissipation_factor) pair cleanly.
    parsed_dual = parse_structured_query("LCP 介电常数 <= 3.5 且介电损耗因数 <= 0.002")
    by_dimless = {p.property_name_std: p for p in parsed_dual.predicates}
    assert by_dimless["dielectric_constant"].value_si == pytest.approx(3.5)
    assert by_dimless["dissipation_factor"].value_si == pytest.approx(0.002)

    # MVR volume flow unit must NOT parse as melt_flow_rate.
    with pytest.raises(StructuredParseError):
        parse_structured_query("PP MFR >= 10 cm3/10min")

    # UL94 ratings must not collide with voltage parsing.
    parsed_ul = parse_structured_query("PBT 阻燃等级 V-0 且 CTI >= 600 V")
    by_prop = {p.property_name_std: p for p in parsed_ul.predicates}
    assert by_prop["ul94_rating"].enum_value_std == "V-0"
    assert by_prop["comparative_tracking_index"].value_si == pytest.approx(600.0)


@pytest.mark.parametrize(
    "query",
    [
        "PVC tensile strength >= 50 MPa",
        "聚氯乙烯 拉伸强度 >= 50 MPa",
        "PS Tg >= 90 °C",
        "polystyrene Tg >= 90 °C",
        "SAN tensile modulus >= 3 GPa",
        "ASA HDT >= 90 °C",
        "PEKK melting point >= 300 °C",
        "PEK Tg >= 150 °C",
        "PPO HDT >= 180 °C",
        "PPE tensile strength >= 60 MPa",
        "EVOH oxygen barrier >= 10%",
        "PVDC melting point >= 160 °C",
        "SBS elongation at break >= 500%",
        "SEBS tensile strength >= 10 MPa",
        "EPDM elongation >= 200%",
        "NBR tensile strength >= 10 MPa",
        "FKM tensile strength >= 10 MPa",
        "SBR tensile strength >= 10 MPa",
        "PA610 melting point >= 210 °C",
    ],
)
def test_truly_unsupported_families_remain_fail_closed(query: str) -> None:
    with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
        parse_structured_query(query)


def test_router_soft_families_detect_new_families() -> None:
    signals = detect_query_intent_signals("对比聚苯砜 PPSU 与聚醚酰亚胺 PEI 的耐热性")
    assert signals.is_comparison is True
    assert signals.soft_families == ("PPSU", "PEI")


def test_pg_gate_pareto_and_near_miss_for_new_properties() -> None:
    assert "dissipation_factor" in _MIN_IS_BETTER_PROPS

    # Dissipation factor (lower better) vs LOI (higher better) without explicit comparators.
    query = MultiPropertyFilterQuery(
        predicates=[
            PropertyPredicate(property_name_std="dissipation_factor"),
            PropertyPredicate(property_name_std="limiting_oxygen_index"),
        ],
        compute_pareto=True,
    )
    facts = [
        _make_fact("G_BEST", "dissipation_factor", 0.001, 0.001, "1"),
        _make_fact("G_BEST", "limiting_oxygen_index", 35.0, 35.0, "%"),
        _make_fact("G_DOM", "dissipation_factor", 0.005, 0.005, "1"),
        _make_fact("G_DOM", "limiting_oxygen_index", 28.0, 28.0, "%"),
    ]
    assert _compute_pareto_grade_ids(facts, query) == ["G_BEST"]

    # Near-miss on comparative_tracking_index (550 V vs >= 600 V => -8.3%, within 10%).
    pred_cti = PropertyPredicate(
        property_name_std="comparative_tracking_index",
        comparator="gte",
        value_si=600.0,
    )
    outcome = _eval_predicate_near_miss(
        pred_cti,
        [
            {
                "property_name_std": "comparative_tracking_index",
                "value_role": "typical",
                "is_approximate": False,
                "si_lower": 550.0,
                "si_upper": 550.0,
                "si_unit": "V",
            }
        ],
    )
    assert outcome["status"] == "near_miss"


def test_b1_standard_word_boundaries_and_case_sensitivity() -> None:
    p_between = parse_structured_query("tensile strength between 150 and 200 MPa")
    assert p_between.predicates[0].test_standard_family is None
    assert p_between.predicates[0].comparator == "between"

    p_screen = parse_structured_query("screen 10 PA66 grades tensile strength >= 100 MPa")
    assert p_screen.predicates[0].test_standard_family is None

    p_oven = parse_structured_query("PA66 oven 150 °C tensile strength >= 100 MPa")
    assert p_oven.predicates[0].test_standard_family is None

    # Legitimate standards still match cleanly (including m8 additions).
    assert normalize_test_standard("ISO 527-2:2019 (1A)") == (
        "ISO 527-2:2019 (1A)",
        "ISO 527",
        "1A",
    )
    assert normalize_test_standard("GB/T 1040.2-2022/1A") == (
        "GB/T 1040.2-2022/1A",
        "GB/T 1040",
        "1A",
    )
    parsed_gb_slash = parse_structured_query("PA66 拉伸强度 >= 120 MPa GB/T 1040.2-2022/1A")
    assert parsed_gb_slash.predicates[0].test_standard_family == "GB/T 1040"
    assert parsed_gb_slash.predicates[0].specimen_code == "1A"


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("LCP 介电损耗因数 <= 0.5×10⁻⁴", 5e-5),
        ("LCP 介电损耗因数 <= 0.2×10^{-3}", 2e-4),
        ("LCP 介电损耗因数 <= 0.5*10⁻⁴", 5e-5),
    ],
)
def test_m1_unicode_and_latex_scientific_dissipation_factor(
    query: str, expected: float
) -> None:
    parsed = parse_structured_query(query)
    pred = parsed.predicates[0]
    assert pred.property_name_std == "dissipation_factor"
    assert pred.value_si == pytest.approx(expected, rel=1e-6)


def test_m1_malformed_or_multiplicative_expression_fails_closed() -> None:
    with pytest.raises(StructuredParseError):
        parse_structured_query("LCP 介电常数 <= 3 × 2 mm")
    with pytest.raises(StructuredParseError):
        parse_structured_query("LCP 介电损耗因数 <= 0.5×10^bad")


def test_m2_voltage_range_and_lowercase_v_protection() -> None:
    p1 = parse_structured_query("PBT CTI 400 V ~ 600 V")
    assert p1.predicates[0].property_name_std == "comparative_tracking_index"
    assert p1.predicates[0].comparator == "between"
    assert p1.predicates[0].value_si_min == pytest.approx(400.0)
    assert p1.predicates[0].value_si_max == pytest.approx(600.0)

    p2 = parse_structured_query("PBT CTI 400V到600V")
    assert p2.predicates[0].property_name_std == "comparative_tracking_index"
    assert p2.predicates[0].comparator == "between"
    assert p2.predicates[0].value_si_min == pytest.approx(400.0)
    assert p2.predicates[0].value_si_max == pytest.approx(600.0)

    with pytest.raises(StructuredParseError):
        parse_structured_query("PBT CTI between 1 and 2 v")


def test_m3_case_sensitive_acronyms_and_pa6t_pa610_guards() -> None:
    p_abs = parse_structured_query("the abs value of tensile strength >= 40 MPa")
    assert p_abs.polymer_family is None
    assert p_abs.predicates[0].property_name_std == "tensile_strength"

    assert infer_polymer_family("See pp. 12-18") == "MULTI"
    assert infer_polymer_family("nylon 6T resin") == "MULTI"
    assert infer_polymer_family("polyamide 6T composite") == "MULTI"
    assert infer_polymer_family("尼龙6T 熔点 >= 300 °C") == "MULTI"

    p_pe = parse_structured_query("PE tensile strength >= 30 MPa, see pp. 12-18")
    assert p_pe.polymer_family == "PE"

    with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
        parse_structured_query("尼龙6T 熔点 >= 300 °C")
    with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
        parse_structured_query("尼龙610 拉伸强度 >= 50 MPa")


def test_m5_comparison_deny_and_exact_code_derived_from_34_families() -> None:
    cmp_sig = detect_query_intent_signals("Compare PPA A1234 vs PPS B5678")
    assert cmp_sig.is_comparison is True
    assert "PPA" in cmp_sig.soft_families
    assert "PPS" in cmp_sig.soft_families
    assert "PPA A1234" not in cmp_sig.comparison_targets
    assert "PPS B5678" not in cmp_sig.comparison_targets

    pa_sig = detect_query_intent_signals("Compare PA9T and PA10T")
    assert pa_sig.is_comparison is True
    assert pa_sig.has_exact_code is False
    assert pa_sig.soft_families == ("PA9T", "PA10T")

