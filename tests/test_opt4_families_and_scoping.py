"""Offline checks for the 17-family schema and paper-scoped sample labels."""

from __future__ import annotations

from pathlib import Path

import pytest

from polymer_kb.domain.families import POLYMER_FAMILIES, infer_polymer_family
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.grade_resolver import (
    DocumentGradeContext,
    GradeStore,
    make_grade_id,
    resolve_or_create_grade_id,
)
from polymer_kb.ingestion.pipeline import DocumentMetadata, _grade_context
from polymer_kb.query.router import StructuredParseError, parse_structured_query

_ROOT = Path(__file__).resolve().parents[1]
_FAMILIES = (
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
_SUPPORTED_QUERIES = (
    ("PLA tensile strength >= 60 MPa", "PLA", "tensile_strength"),
    ("PA6 干态拉伸强度大于 80 MPa 的牌号有哪些？", "PA6", "tensile_strength"),
    ("PEEK tensile modulus >= 3 GPa", "PEEK", "tensile_modulus"),
    ("TPU elongation at break >= 400%", "TPU", "elongation_at_break"),
    ("polysulfone glass-transition temperature >= 180 °C", "PSU", "glass_transition_temp"),
    ("PBAT elongation at break >= 300%", "PBAT", "elongation_at_break"),
    ("rPET tensile strength >= 50 MPa", "PET", "tensile_strength"),
    ("LLDPE tensile strength >= 20 MPa", "PE", "tensile_strength"),
    ("PP flexural modulus >= 1 GPa", "PP", "flexural_modulus"),
    ("polyimide Tg >= 200 °C", "PI", "glass_transition_temp"),
    ("硅橡胶 tensile strength >= 5 MPa", "PDMS", "tensile_strength"),
    ("PVDF melting point >= 160 °C", "PVDF", "melting_temp"),
)
_UNSUPPORTED_QUERIES = (
    "PVC tensile strength >= 50 MPa",
    "PEKK tensile modulus >= 3 GPa",
    "SBS tensile strength >= 15 MPa",
    "EPDM elongation at break >= 200%",
    "PA610 melting point >= 210 °C",
    "polystyrene Tg >= 90 °C",
    "Kevlar tensile strength >= 2 GPa",
)


def test_family_migration_expands_both_checks_and_leaves_init_alone() -> None:
    migration = (_ROOT / "sql" / "002_expand_polymer_families.sql").read_text(encoding="utf-8")
    init_sql = (_ROOT / "sql" / "001_init_schema.sql").read_text(encoding="utf-8")
    assert "DROP CONSTRAINT IF EXISTS chk_rd_polymer_family" in migration
    assert "DROP CONSTRAINT IF EXISTS chk_mg_polymer_family" in migration
    for family in _FAMILIES:
        assert migration.count(f"'{family}'") >= 2
    assert set(_FAMILIES).issubset(set(POLYMER_FAMILIES))
    assert len(POLYMER_FAMILIES) == 34
    assert "polymer_family IN ('PA66', 'PC', 'EPOXY', 'MULTI')" in init_sql
    assert "'PLA'" not in init_sql
    assert "'PVDF'" not in init_sql


@pytest.mark.parametrize(
    ("title", "file_name", "family"),
    [
        ("尼龙66的结晶行为", "001_pa.pdf", "PA66"),
        ("尼龙6的结晶行为", "pa6.pdf", "PA6"),
        ("聚乳酸水热全量解聚", "006_pla.pdf", "PLA"),
        ("聚醚醚酮复合材料", "peek.pdf", "PEEK"),
        ("TPU 改性场地胶", "tpu.pdf", "TPU"),
        ("聚氨酯弹性体", "pu.pdf", "PU"),
        ("polysulfone ultrafiltration membrane", "psu.pdf", "PSU"),
        ("PBAT 吹膜", "pbat.pdf", "PBAT"),
        ("rPET bottle grade", "rpet.pdf", "PET"),
        ("LLDPE 流延膜", "lldpe.pdf", "PE"),
        ("聚丙烯增韧", "pp.pdf", "PP"),
        ("聚酰亚胺薄膜", "pi.pdf", "PI"),
        ("加成型液体硅橡胶", "pdms.pdf", "PDMS"),
        ("聚偏氟乙烯隔膜", "pvdf.pdf", "PVDF"),
        ("无卤阻燃聚碳酸酯", "pc.pdf", "PC"),
        ("环氧树脂增韧", "epoxy.pdf", "EPOXY"),
        ("PCSPEC filler study", "pcspec.pdf", "MULTI"),
        # Wave 16: explicit Chinese dual-resin blends classify as MULTI.
        ("环氧树脂与聚碳酸酯共混", "", "MULTI"),
    ],
)
def test_infer_polymer_family_prefers_specific_tokens(
    title: str,
    file_name: str,
    family: str,
) -> None:
    assert infer_polymer_family(title, file_name) == family


def test_structured_queries_use_exact_family_or_fail_closed() -> None:
    for text, family, property_name in _SUPPORTED_QUERIES:
        parsed = parse_structured_query(text)
        assert parsed.polymer_family == family
        assert parsed.predicates[0].property_name_std == property_name
    for text in _UNSUPPORTED_QUERIES:
        with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
            parse_structured_query(text)


def _scoped(doc_id: str) -> DocumentGradeContext:
    return DocumentGradeContext(
        polymer_family="MULTI",
        doc_id=doc_id,
        allow_sample_codes=True,
        scope_generic_samples_by_doc=True,
    )


def test_generic_paper_samples_are_isolated_by_document() -> None:
    store = GradeStore()
    pairs = (
        ("S1", "S1 [doc_a]", "S1 [doc_b]"),
        ("E2", "E2 [doc_a]", "E2 [doc_b]"),
        ("PEEK", "PEEK [doc_a]", "PEEK [doc_b]"),
        ("EP", "EP [doc_a]", "EP [doc_b]"),
        ("Neat EP", "Neat EP [doc_a]", "Neat EP [doc_b]"),
    )
    for raw, left_name, right_name in pairs:
        left = resolve_or_create_grade_id(raw, _scoped("doc_a"), store)
        right = resolve_or_create_grade_id(raw, _scoped("doc_b"), store)
        assert left.canonical_grade == left_name
        assert right.canonical_grade == right_name
        assert left.grade_id == make_grade_id(left_name)
        assert right.grade_id == make_grade_id(right_name)
        assert left.grade_id != right.grade_id
        assert left.base_grade_code == raw
        blob = (left.exact_tokens or "").casefold()
        assert raw.casefold() in blob
        assert "doc_a" in blob

    for raw in ("EP/10TEOPP", "PPTA-40", "PI2542-MSCA1-GF", "Zytel 70G33L"):
        resolved = resolve_or_create_grade_id(raw, _scoped("doc_a"), GradeStore())
        assert resolved.resolved is True
        assert resolved.canonical_grade == raw
        assert resolved.grade_id == make_grade_id(raw)


def test_default_context_keeps_ep_unscoped() -> None:
    context = DocumentGradeContext(
        polymer_family="EPOXY",
        is_single_grade_table=False,
        allow_sample_codes=True,
        doc_id="paper-1",
    )
    assert context.scope_generic_samples_by_doc is False
    resolved = resolve_or_create_grade_id("EP", context, GradeStore())
    assert resolved.canonical_grade == "EP"
    assert resolved.grade_id == make_grade_id("EP")


def test_paper_pipeline_scopes_generic_samples_and_tds_does_not() -> None:
    block = ParsedBlockDraft(
        doc_id="doc-paper",
        parser_run_id="run-1",
        block_type="text",
        page_no=1,
    )
    paper = _grade_context(
        block,
        DocumentMetadata(doc_id="doc-paper", doc_type="PAPER", polymer_family="PLA"),
        None,
    )
    tds = _grade_context(
        block,
        DocumentMetadata(doc_id="doc-tds", doc_type="TDS", polymer_family="PA66"),
        None,
    )
    assert paper.scope_generic_samples_by_doc is True
    assert paper.allow_sample_codes is True
    assert tds.scope_generic_samples_by_doc is False
    assert tds.allow_sample_codes is False
