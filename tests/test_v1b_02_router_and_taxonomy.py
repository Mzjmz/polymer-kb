"""Stage B Slice B2 tests: additive taxonomy DAG, query model extensions,
3-segment commercial grade parsing, and strict 6-guard property disjunction.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from polymer_kb.contracts import (
    TAXONOMY_NODES,
    TaxonomyNode,
    expand_taxonomy_terms,
    resolve_taxonomy_analogies,
)
from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.query.models import (
    CellCitation,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.router import (
    StructuredParseError,
    _find_grades,
    parse_structured_query,
    route_query,
)

ROOT = Path(__file__).resolve().parents[1]
TAXONOMY_PATH = ROOT / "src" / "polymer_kb" / "contracts" / "taxonomy.py"


# ---------------------------------------------------------------------------
# 1. contracts/taxonomy.py: zero reverse deps, DAG integrity, no family overlap
# ---------------------------------------------------------------------------


def test_taxonomy_zero_reverse_dependencies_ast() -> None:
    allowed_top = set(sys.stdlib_module_names) | {"pydantic", "typing", "__future__"}
    tree = ast.parse(TAXONOMY_PATH.read_text(encoding="utf-8"), filename=str(TAXONOMY_PATH))
    violations: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top not in allowed_top:
                    violations.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                violations.append((node.lineno, f"relative:{node.level}:{mod}"))
            else:
                top = mod.split(".", 1)[0]
                if top not in allowed_top:
                    violations.append((node.lineno, mod))
    assert not violations, f"Disallowed imports in taxonomy.py: {violations}"


def test_taxonomy_dag_structure_and_no_polymer_family_overlap() -> None:
    assert len(TAXONOMY_NODES) >= 35
    node_ids = [n.node_id for n in TAXONOMY_NODES]
    assert len(node_ids) == len(set(node_ids)), "Duplicate taxonomy node_id"
    by_id = {n.node_id: n for n in TAXONOMY_NODES}

    valid_tiers = {"commercial_or_specific", "chemical_subfamily", "functional_class"}
    family_upper = {f.upper() for f in POLYMER_FAMILIES}

    for node in TAXONOMY_NODES:
        assert isinstance(node, TaxonomyNode)
        assert node.tier in valid_tiers
        for pid in node.parents:
            assert pid in by_id, f"Missing parent {pid!r} for {node.node_id!r}"
        # Zero overlap with matrix polymer families (domain/families.py).
        assert node.node_id.upper() not in family_upper
        assert node.canonical_name.upper() not in family_upper
        for alias in node.aliases:
            assert alias.strip().upper() not in family_upper, (
                f"Additive alias {alias!r} overlaps polymer family"
            )

    # Acyclic check via DFS
    state: dict[str, int] = {}

    def _visit(nid: str) -> None:
        st = state.get(nid, 0)
        assert st != 1, f"Cycle detected at {nid!r}"
        if st == 2:
            return
        state[nid] = 1
        for pid in by_id[nid].parents:
            _visit(pid)
        state[nid] = 2

    for nid in node_ids:
        _visit(nid)


def test_taxonomy_resolve_analogies_and_expand_terms() -> None:
    hits = resolve_taxonomy_analogies("PA66 使用 Exolit OP1230 能否达到 UL94 V-0？")
    assert hits
    first = hits[0]
    assert first["node_id"] == "spec_exolit_op1230"
    assert first["canonical_name"] == "Exolit OP1230"
    assert "AlPi (二乙基次磷酸铝/次磷酸铝盐)" in first["parent_categories"]
    assert "无卤磷系阻燃剂" in first["parent_categories"]
    assert "Exolit OP1240" in first["sibling_candidates"]
    assert "Exolit OP1312" in first["sibling_candidates"]
    assert "OP1240" in first["sibling_aliases"]
    assert first["rationale"]

    # Chinese alias match for inorganic hydroxide & toughener & filler & antioxidant & nucleator
    mca_hits = resolve_taxonomy_analogies("三聚氰胺氰尿酸盐 阻燃改性")
    assert mca_hits and mca_hits[0]["node_id"] == "spec_mca"
    assert "氮磷协效/膨胀型阻燃剂" in mca_hits[0]["parent_categories"]
    assert "MPP" in mca_hits[0]["sibling_candidates"]
    assert "APP" in mca_hits[0]["sibling_candidates"]

    toughener_hits = resolve_taxonomy_analogies("POE-g-MAH 增韧相容")
    assert toughener_hits and toughener_hits[0]["node_id"] == "spec_poe_g_mah"
    assert "马来酸酐/环氧基接枝弹性体" in toughener_hits[0]["parent_categories"]
    assert "增韧相容剂" in toughener_hits[0]["parent_categories"]
    assert "EPDM-g-MAH" in toughener_hits[0]["sibling_candidates"]

    # Short acronym case-sensitivity: lowercase "app" / "depal" / "dmdbs" must not hit.
    assert resolve_taxonomy_analogies("mobile app performance") == []
    assert expand_taxonomy_terms("mobile app performance") == ()
    assert resolve_taxonomy_analogies("lowercase depal and dmdbs test") == []
    assert resolve_taxonomy_analogies("DEPAL 阻燃剂")[0]["node_id"] == "sub_alpi"
    assert resolve_taxonomy_analogies("DMDBS 成核剂")[0]["node_id"] == "spec_dmdbs"

    # Broad subfamily query returns children as candidates.
    alpi_hits = resolve_taxonomy_analogies("AlPi 阻燃体系")
    assert alpi_hits and alpi_hits[0]["node_id"] == "sub_alpi"
    assert "Exolit OP1230" in alpi_hits[0]["sibling_candidates"]

    # Mode B weak expansion: deduplicated, capped, excludes terms already present.
    expanded = expand_taxonomy_terms("Exolit OP1230 与 Exolit OP1240 阻燃对比", max_terms=6)
    assert expanded
    assert len(expanded) <= 6
    assert len(expanded) == len(set(expanded))
    lowered_expanded = {t.casefold() for t in expanded}
    assert "exolit op1230" not in lowered_expanded
    assert "exolit op1240" not in lowered_expanded
    assert "Exolit OP1312" in expanded

    assert resolve_taxonomy_analogies("Exolit OP1230", max_results=0) == []
    assert expand_taxonomy_terms("Exolit OP1230", max_terms=0) == ()


# ---------------------------------------------------------------------------
# 2. query/models.py backward-compatible contract extensions
# ---------------------------------------------------------------------------


def test_query_models_backward_compatible_defaults() -> None:
    q = MultiPropertyFilterQuery(
        grade="Delrin 500P NC010",
        predicates=[PropertyPredicate(property_name_std="density")],
    )
    assert q.property_disjunction is False
    assert q.include_conflicts is False

    q_or = MultiPropertyFilterQuery(
        grade="Delrin 500P NC010",
        predicates=[
            PropertyPredicate(property_name_std="tensile_modulus"),
            PropertyPredicate(property_name_std="density"),
        ],
        property_disjunction=True,
        include_conflicts=True,
    )
    assert q_or.property_disjunction is True
    assert q_or.include_conflicts is True

    fact = GatedPropertyFact(
        prop_id="p1",
        doc_id="d1",
        doc_revision="r1",
        block_id="b1",
        grade_id="g1",
        canonical_grade="Delrin 500P NC010",
        polymer_family="POM",
        property_category="mechanical",
        property_name_std="tensile_modulus",
        value_role="typical",
        value_relation="eq",
        si_lower=3100.0,
        si_lower_inclusive=True,
        si_upper=3100.0,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="MPa",
        trust_level="model_extracted",
        review_status="auto_approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=ConditionEcho(),
        citation=CellCitation(doc_id="d1", block_id="b1"),
    )
    assert fact.doc_type is None
    assert fact.authority_tier is None

    res = GatedQueryResult(
        abstained=True,
        abstention_reason="no_match",
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[],
        allowed_block_ids=[],
        buckets=[],
    )
    assert res.conflict_alternatives == []
    assert res.fallback_mode is None
    assert res.analogy_suggestions == []


# ---------------------------------------------------------------------------
# 3. router.py: 3-segment commercial grades & brand preservation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "expected_grade"),
    [
        ("VICTREX PEEK 450G 的拉伸强度是多少", "VICTREX PEEK 450G"),
        ("What is the tensile strength of VICTREX PEEK 450G?", "VICTREX PEEK 450G"),
        ("VICTREX PEEK 450GL30 的弯曲模量", "VICTREX PEEK 450GL30"),
        ("Delrin 500P NC010 的拉伸模量是多少", "Delrin 500P NC010"),
        ("What is the density of Delrin 500P NC010 tensile strength?", "Delrin 500P NC010"),
        ("Zytel FR50 NC010 的密度是多少", "Zytel FR50 NC010"),
        ("Crastin S600F20 NC010 的熔点是多少", "Crastin S600F20 NC010"),
        ("Ultradur B4300G6 Q151 的密度", "Ultradur B4300G6 Q151"),
        ("Araldite LY 556 的拉伸强度", "Araldite LY 556"),
    ],
)
def test_three_segment_commercial_grades_without_registry(
    query: str, expected_grade: str
) -> None:
    grades = _find_grades(query, None)
    assert grades == [expected_grade]
    decision = route_query(query)
    assert decision.mode == "A"
    parsed = parse_structured_query(query)
    assert parsed.grade == expected_grade
    assert parsed.grades is None


@pytest.mark.parametrize(
    ("query", "registry", "expected_grade"),
    [
        (
            "VICTREX PEEK 450G 的拉伸强度是多少",
            {"VICTREX PEEK 450G": "VICTREX PEEK 450G", "PEEK 450G": "PEEK 450G"},
            "VICTREX PEEK 450G",
        ),
        (
            "Delrin 500P NC010 的拉伸模量是多少",
            {"Delrin 500P NC010": "Delrin 500P NC010", "Delrin 500P": "Delrin 500P", "NC010": "NC010"},
            "Delrin 500P NC010",
        ),
        (
            "Zytel FR50 NC010 的密度是多少",
            {"Zytel FR50 NC010": "Zytel FR50 NC010", "Zytel FR50": "Zytel FR50"},
            "Zytel FR50 NC010",
        ),
        (
            "Crastin S600F20 NC010 的熔点是多少",
            {"Crastin S600F20 NC010": "Crastin S600F20 NC010"},
            "Crastin S600F20 NC010",
        ),
        (
            "Delrin  500P   NC010 tensile strength",
            {"Delrin 500P NC010": "Delrin 500P NC010"},
            "Delrin 500P NC010",
        ),
    ],
)
def test_three_segment_commercial_grades_with_registry(
    query: str, registry: dict[str, str], expected_grade: str
) -> None:
    grades = _find_grades(query, registry)
    assert grades == [expected_grade]
    parsed = parse_structured_query(query, alias_registry=registry)
    assert parsed.grade == expected_grade
    assert parsed.grades is None


def test_three_segment_does_not_swallow_following_words() -> None:
    assert _find_grades("VICTREX PEEK 450G tensile strength", None) == ["VICTREX PEEK 450G"]
    assert _find_grades("Delrin 500P NC010 modulus and density", None) == ["Delrin 500P NC010"]
    assert _find_grades("Delrin 500P UL94 V-0", None) == ["Delrin 500P"]
    assert _find_grades("Delrin 500P ISO 527", None) == ["Delrin 500P"]
    assert _find_grades("VICTREX PEEK 200 MPa", None) == []
    # [m1] concatenated number+unit tokens and unit-followed color suffixes must not be read as grades.
    assert _find_grades("VICTREX PEEK 200MPA", None) == []
    assert _find_grades("DuPont PA 100GHZ", None) == []
    assert _find_grades("Delrin POM 300GPA", None) == []
    assert _find_grades("PA66 GF 300MPA", None) == []
    assert _find_grades("PBT FR 200HZ", None) == []
    assert _find_grades("Delrin 500P Q1000 MPa", None) == ["Delrin 500P"]


# ---------------------------------------------------------------------------
# 4. router.py: strict 6-guard property disjunction ("或" / "or")
# ---------------------------------------------------------------------------


def test_property_disjunction_positive_cases() -> None:
    q1 = parse_structured_query("查询 Delrin 500P NC010 的拉伸模量或密度是多少")
    assert q1.property_disjunction is True
    assert q1.grade == "Delrin 500P NC010"
    assert q1.grades is None
    assert {p.property_name_std for p in q1.predicates} == {"tensile_modulus", "density"}

    q2 = parse_structured_query("查询 Crastin S600F20 的熔点或密度是多少")
    assert q2.property_disjunction is True
    assert q2.grade == "Crastin S600F20"
    assert q2.grades is None
    assert {p.property_name_std for p in q2.predicates} == {"melting_temp", "density"}

    q3 = parse_structured_query("What is the tensile modulus or density of Delrin 500P NC010?")
    assert q3.property_disjunction is True
    assert q3.grade == "Delrin 500P NC010"
    assert {p.property_name_std for p in q3.predicates} == {"tensile_modulus", "density"}

    q4 = parse_structured_query("查询 Zytel FR50 NC010 的拉伸模量、拉伸强度或密度是多少".replace("、", "或"))
    assert q4.property_disjunction is True
    assert q4.grade == "Zytel FR50 NC010"
    assert {p.property_name_std for p in q4.predicates} == {
        "tensile_modulus",
        "tensile_strength",
        "density",
    }


@pytest.mark.parametrize(
    "query",
    [
        # Guard 1: comparator present
        "筛选拉伸强度 >= 120 MPa 或 HDT >= 200 °C",
        "查询 Delrin 500P NC010 的拉伸模量 >= 2000 MPa 或密度是多少",
        "查询 Delrin 500P NC010 的拉伸模量大于 2000 MPa 或密度",
        "查询 Delrin 500P NC010 的拉伸模量以上或密度",
        "查询 Delrin 500P NC010 的拉伸模量 = 3000 MPa 或密度",
        "查询 Delrin 500P NC010 的阻燃等级 V-0 或密度是多少",
        # Guard 2: numeric quantity with unit (no comparator word) or stray digit
        "查询 Delrin 500P NC010 的拉伸模量 2000 MPa 或密度是多少",
        "查询 Delrin 500P NC010 的拉伸模量 2000 或密度是多少",
        "What is the flexural strength or tensile modulus of Delrin 500P NC010 at 23 C?",
        "查询 Delrin 500P NC010 的拉伸模量或密度 2",
        # Guard 3: interval / range
        "查询 Delrin 500P NC010 的拉伸模量 2000~3000 MPa 或密度是多少",
        "What is Delrin 500P NC010 tensile modulus between 2000 and 3000 MPa or density?",
        # Guard 4: multiple grades or no grade
        "查询 Delrin 500P NC010, Crastin S600F20 的拉伸模量或密度是多少",
        "拉伸模量或密度是多少",
        # Guard 5: screening / ranking trigger words
        "筛选 Delrin 500P NC010 的拉伸模量或密度",
        "寻找 Delrin 500P NC010 的拉伸模量或密度",
        "推荐 Delrin 500P NC010 的拉伸模量或密度",
        "filter Delrin 500P NC010 tensile modulus or density",
        "find Delrin 500P NC010 tensile modulus or density",
        "查询 Delrin 500P NC010 的拉伸模量或密度最高",
        "查询 Delrin 500P NC010 的拉伸模量或密度最低",
        "查询 Delrin 500P NC010 的拉伸模量或密度 Top 3",
        # Guard 6: mixed AND conjunction or non-property side or no OR
        "查询 Delrin 500P NC010 的拉伸强度且拉伸模量或密度是多少",
        "查询 Delrin 500P NC010 的拉伸强度和密度或熔点是多少",
        "What is the tensile strength and modulus or density of Delrin 500P NC010?",
        "查询 Delrin 500P NC010 的拉伸模量或价格是多少",
        "查询 Delrin 500P NC010 的拉伸模量是多少",
    ],
)
def test_property_disjunction_six_guards_reject(query: str) -> None:
    try:
        parsed = parse_structured_query(query)
    except StructuredParseError:
        # Fail-closed rejection also guarantees hard gate is never weakened.
        return
    assert parsed.property_disjunction is False, f"Should not trigger disjunction: {query!r}"
