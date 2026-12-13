"""Offline S2-02 checks for grade boundaries, cell binding, and verification.

DashScope calls use ``httpx.MockTransport`` and ``tmp_path``. Nothing in this
module opens a socket.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import httpx
import pytest

from polymer_kb import ingestion
from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.domain.conditions import value_role_bucket
from polymer_kb.ingestion import (
    DocumentGradeContext,
    ExtractedPropertyCandidate,
    GradeStore,
    ParsedBlockDraft,
    VerifiedPropertyDraft,
    extract_block_properties,
    make_grade_id,
    resolve_or_create_grade_id,
    verify_block_extraction,
    verify_extracted_candidate,
)

_PRIMARY = "Zytel 70G33L"
_PRIMARY_ID = "grade_primary"
_COMPARISON = "Zytel 70G30HSL"
_SAFE_REASONS = frozenset(
    {
        "headerless_table_unmerged",
        "table_caption_condition_deferred",
    }
)
_RELATIONS = frozenset(
    {
        "exact",
        "range_closed",
        "gt",
        "gte",
        "lt",
        "lte",
        "approx",
        "enum",
        "plus_minus_unsupported",
        "bounded_open_unsupported",
    }
)


def _context(*, single: bool) -> DocumentGradeContext:
    return DocumentGradeContext(
        primary_grade_id=_PRIMARY_ID,
        primary_canonical_grade=_PRIMARY,
        is_single_grade_table=single,
        polymer_family="PA66",
        manufacturer="DuPont",
        doc_id="doc-1",
    )


def _cell(
    text: str,
    *,
    row_headers: list[str] | None = None,
    col_headers: list[str] | None = None,
    markers: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "text": text,
        "row_headers": list(row_headers or []),
        "col_headers": list(col_headers or []),
        "footnote_markers": list(markers or []),
    }


def _table(
    rows: list[list[dict[str, Any]]],
    *,
    caption: str | None = None,
    content_text: str | None = None,
    has_valid_header: bool = True,
    header_row_count: int = 1,
    footnote_map: dict[str, str] | None = None,
    safe_deferral: bool = False,
    content_hash: str = "hash-s202",
    block_id: str = "block-s202",
    page_no: int = 2,
) -> ParsedBlockDraft:
    width = len(rows[0]) if rows else 0
    return ParsedBlockDraft(
        doc_id="doc-1",
        parser_run_id="run-1",
        block_type="table",
        page_no=page_no,
        block_id=block_id,
        content_hash=content_hash,
        table_grid_json={
            "has_valid_header": has_valid_header,
            "header_row_count": header_row_count,
            "num_rows": len(rows),
            "num_cols": width,
            "cells": rows,
            "footnote_map": dict(footnote_map or {}),
        },
        caption=caption,
        content_text=content_text,
        safe_deferral=safe_deferral,
    )


def _value_table(
    header: str,
    value: str,
    *,
    unit: str = "MPa",
    property_label: str = "Tensile Strength",
    value_markers: list[str] | None = None,
    header_markers: list[str] | None = None,
    row_markers: list[str] | None = None,
    caption: str | None = None,
    content_text: str | None = None,
    has_valid_header: bool = True,
    footnote_map: dict[str, str] | None = None,
    safe_deferral: bool = False,
    content_hash: str = "hash-s202",
    block_id: str = "block-s202",
) -> ParsedBlockDraft:
    rows = [
        [
            _cell("Property"),
            _cell(header, markers=header_markers),
            _cell("Unit"),
        ],
        [
            _cell(property_label, markers=row_markers),
            _cell(
                value,
                row_headers=[property_label],
                col_headers=[header],
                markers=value_markers,
            ),
            _cell(unit, row_headers=[property_label], col_headers=["Unit"]),
        ],
    ]
    return _table(
        rows,
        caption=caption,
        content_text=content_text,
        has_valid_header=has_valid_header,
        footnote_map=footnote_map,
        safe_deferral=safe_deferral,
        content_hash=content_hash,
        block_id=block_id,
    )


def _grade_table(
    left_header: str,
    right_header: str,
    left_value: str,
    right_value: str,
) -> ParsedBlockDraft:
    label = "Tensile Strength"
    rows = [
        [
            _cell("Property"),
            _cell(left_header),
            _cell(right_header),
        ],
        [
            _cell(label),
            _cell(left_value, row_headers=[label], col_headers=[left_header]),
            _cell(right_value, row_headers=[label], col_headers=[right_header]),
        ],
    ]
    return _table(rows)


def _candidate(**overrides: Any) -> ExtractedPropertyCandidate:
    payload: dict[str, Any] = {
        "property_name_std": "tensile_strength",
        "property_name_raw": "Tensile Strength",
        "raw_value_str": "185",
        "raw_unit": "MPa",
        "source_row_idx": 1,
        "source_col_idx": 1,
        "evidence_page": 2,
    }
    payload.update(overrides)
    return ExtractedPropertyCandidate.model_validate(payload)


def _assert_searchable(draft: VerifiedPropertyDraft) -> None:
    relation = draft.value_relation
    lower = draft.si_lower
    upper = draft.si_upper
    if relation == "enum":
        assert draft.enum_value_std
        assert lower is None and upper is None
        return
    if relation == "exact":
        assert lower is not None and upper == lower
        assert draft.si_lower_inclusive and draft.si_upper_inclusive
        return
    if relation == "range_closed":
        assert lower is not None and upper is not None
        assert draft.si_lower_inclusive and draft.si_upper_inclusive
        return
    if relation == "gt":
        assert lower is not None and not draft.si_lower_inclusive and upper is None
        return
    if relation == "gte":
        assert lower is not None and draft.si_lower_inclusive and upper is None
        return
    if relation == "lt":
        assert lower is None and upper is not None and not draft.si_upper_inclusive
        return
    if relation == "lte":
        assert lower is None and upper is not None and draft.si_upper_inclusive
        return
    if relation == "approx":
        assert lower is not None and upper == lower and draft.is_approximate
        return
    raise AssertionError(relation)


def _assert_pg_check(draft: VerifiedPropertyDraft) -> None:
    """Mirror ``chk_mp_state_trust_matrix`` and ``chk_mp_searchable_value_valid``."""

    assert draft.trust_level == "model_extracted"
    assert draft.review_status in {"auto_approved", "pending_review"}
    assert draft.conflict_group_id is None
    assert draft.value_role in {"typical", "nominal", "min", "max", "unspecified"}
    assert draft.value_relation in _RELATIONS
    assert draft.condition_state in {"dry", "conditioned", "unspecified"}
    assert isinstance(draft.si_lower_inclusive, bool)
    assert isinstance(draft.si_upper_inclusive, bool)
    if draft.si_lower is not None and draft.si_upper is not None:
        assert draft.si_lower <= draft.si_upper
    if draft.evidence_page is not None:
        assert draft.evidence_page >= 1
    report = draft.verifier_report_json
    assert report["reason_codes"] == draft.reason_codes
    assert report["is_safe_deferral"] is draft.is_safe_deferral
    if draft.review_status == "auto_approved":
        assert draft.value_role != "unspecified"
        assert draft.value_relation not in {
            "plus_minus_unsupported",
            "bounded_open_unsupported",
        }
        assert draft.is_safe_deferral is False
        assert draft.reason_codes == []
        assert draft.grade_id
        _assert_searchable(draft)
    if draft.is_safe_deferral:
        assert draft.review_status == "pending_review"
        assert set(draft.reason_codes) <= _SAFE_REASONS
        assert draft.reason_codes


def _run(
    candidate: ExtractedPropertyCandidate,
    block: ParsedBlockDraft,
    *,
    single: bool = True,
    store: GradeStore | None = None,
    allow_auto_approve_min_max: bool = False,
) -> tuple[VerifiedPropertyDraft, GradeStore]:
    grade_store = store if store is not None else GradeStore()
    draft = verify_extracted_candidate(
        candidate,
        block,
        _context(single=single),
        grade_store,
        allow_auto_approve_min_max=allow_auto_approve_min_max,
    )
    _assert_pg_check(draft)
    return draft, grade_store


def _register_primary(store: GradeStore) -> None:
    store.register_grade(
        grade_id=_PRIMARY_ID,
        canonical_grade=_PRIMARY,
        polymer_family="PA66",
        manufacturer="DuPont",
        base_grade_code="70G33L",
    )


def test_s2_02_public_surface_keeps_s2_01_exports() -> None:
    expected = {
        "AliasRecord",
        "BlockExtractionResult",
        "DocumentGradeContext",
        "ExtractedPropertyCandidate",
        "GradeRecord",
        "GradeResolution",
        "GradeStore",
        "ParsedBlockDraft",
        "VerifiedPropertyDraft",
        "VerifierReport",
        "extract_block_properties",
        "make_grade_id",
        "resolve_or_create_grade_id",
        "verify_block_extraction",
        "verify_extracted_candidate",
        "bind_page_footnotes",
        "build_parsed_blocks",
        "merge_continuation_tables",
        "parse_table_html",
    }
    assert expected <= set(ingestion.__all__)


def test_same_core_token_completes_the_document_trademark() -> None:
    store = GradeStore()
    context = _context(single=False)
    resolutions = [
        resolve_or_create_grade_id(raw, context, store)
        for raw in ("70G33L", "Zytel® 70G33L", "zytel  70g33l", "70G33L Dry")
    ]
    assert {item.grade_id for item in resolutions} == {_PRIMARY_ID}
    for item in resolutions:
        assert item.resolved is True
        assert item.match_kind == "trademark_completion"
        assert item.canonical_grade == _PRIMARY
        assert item.base_grade_code == "70G33L"
        assert item.color_variant_code is None
        assert item.exact_tokens == "70G33L"
        assert item.polymer_family == "PA66"
    assert resolutions[0].created is True
    assert resolutions[1].created is False
    record = store.get(_PRIMARY_ID)
    assert record is not None
    assert record.manufacturer == "DuPont"


def test_comparison_grade_is_not_swallowed_by_the_primary() -> None:
    store = GradeStore()
    context = _context(single=False)
    expected_id = make_grade_id(_COMPARISON)
    digest = hashlib.sha256(b"zytel 70g30hsl").hexdigest()[:12]
    assert expected_id == f"grade_{digest}"
    bare = resolve_or_create_grade_id("70G30HSL", context, store)
    branded = resolve_or_create_grade_id("Zytel 70G30HSL", context, store)
    assert bare.grade_id == branded.grade_id == expected_id
    assert bare.grade_id != _PRIMARY_ID
    assert bare.canonical_grade == _COMPARISON
    assert bare.base_grade_code == "70G30HSL"
    assert bare.color_variant_code is None
    assert bare.exact_tokens == "70G30HSL"
    assert bare.match_kind == "independent_grade"
    assert bare.created is True
    assert branded.created is False
    assert bare.polymer_family == "PA66"
    assert bare.manufacturer == "DuPont"
    other_brand = resolve_or_create_grade_id("Delrin 70G33L", context, store)
    assert other_brand.grade_id == make_grade_id("Delrin 70G33L")
    assert other_brand.canonical_grade == "Delrin 70G33L"
    assert other_brand.grade_id not in {expected_id, _PRIMARY_ID}


def test_unregistered_color_suffix_stays_independent() -> None:
    store = GradeStore()
    context = _context(single=True)
    natural = resolve_or_create_grade_id("Zytel 70G33L NC010", context, store)
    bare = resolve_or_create_grade_id("70G33L NC010", context, store)
    hyphen = resolve_or_create_grade_id("70G33L-BK031", context, store)
    spaced = resolve_or_create_grade_id("Zytel 70G33L BK031", context, store)
    assert natural.grade_id == bare.grade_id == make_grade_id("Zytel 70G33L NC010")
    assert natural.grade_id != _PRIMARY_ID
    assert natural.canonical_grade == "Zytel 70G33L NC010"
    assert natural.base_grade_code == "70G33L"
    assert natural.color_variant_code == "NC010"
    assert natural.exact_tokens == "70G33L NC010"
    assert natural.match_kind == "independent_grade"
    assert hyphen.grade_id == spaced.grade_id == make_grade_id("Zytel 70G33L BK031")
    assert hyphen.grade_id not in {natural.grade_id, _PRIMARY_ID}
    assert hyphen.canonical_grade == "Zytel 70G33L BK031"
    assert hyphen.base_grade_code == "70G33L"
    assert hyphen.color_variant_code == "BK031"
    assert hyphen.exact_tokens == "70G33L BK031"
    assert store.get(_PRIMARY_ID) is None


def test_approved_alias_maps_a_color_grade_and_unapproved_does_not() -> None:
    approved_store = GradeStore()
    _register_primary(approved_store)
    created = resolve_or_create_grade_id(
        "Zytel 70G33L NC010",
        _context(single=False),
        approved_store,
    )
    assert created.match_kind == "independent_grade"
    approved_store.register_alias("Zytel® 70G33L NC010", _PRIMARY_ID, approved=True)
    mapped = resolve_or_create_grade_id(
        "Zytel 70G33L NC010",
        _context(single=False),
        approved_store,
    )
    marked = resolve_or_create_grade_id(
        "zytel  70g33l nc010",
        _context(single=False),
        approved_store,
    )
    assert mapped.grade_id == marked.grade_id == _PRIMARY_ID
    assert mapped.match_kind == "approved_alias"
    assert mapped.created is False
    assert mapped.canonical_grade == _PRIMARY
    assert approved_store.get(created.grade_id or "") is not None

    rejected_store = GradeStore()
    _register_primary(rejected_store)
    rejected_store.register_alias("Zytel 70G33L NC010", _PRIMARY_ID, approved=False)
    kept = resolve_or_create_grade_id(
        "Zytel 70G33L NC010",
        _context(single=False),
        rejected_store,
    )
    assert kept.match_kind == "independent_grade"
    assert kept.grade_id != _PRIMARY_ID
    assert kept.color_variant_code == "NC010"
    assert kept.base_grade_code == "70G33L"


def test_generic_column_binds_only_a_single_grade_table() -> None:
    single = GradeStore()
    context = _context(single=True)
    first = resolve_or_create_grade_id("Typical", context, single)
    second = resolve_or_create_grade_id("", context, single)
    third = resolve_or_create_grade_id(None, context, single)
    fourth = resolve_or_create_grade_id("Value", context, single)
    fifth = resolve_or_create_grade_id("Min / Max", context, single)
    for item in (first, second, third, fourth, fifth):
        assert item.resolved is True
        assert item.grade_id == _PRIMARY_ID
        assert item.canonical_grade == _PRIMARY
        assert item.match_kind == "generic_column"
    assert first.created is True
    assert second.created is False

    multi = GradeStore()
    multi_context = _context(single=False)
    for raw in ("Typical", "Value", "", None, "Typ.", "Dry", "典型值", "湿态"):
        missed = resolve_or_create_grade_id(raw, multi_context, multi)
        assert missed.resolved is False
        assert missed.grade_id is None
        assert missed.match_kind == "unresolved"
        assert missed.failure_reason == "missing_grade_identifier"
    assert multi.export_rows() == {"material_grades": [], "entity_aliases": []}

    values = resolve_or_create_grade_id("Values", context, GradeStore())
    assert values.resolved is False
    assert values.grade_id is None


def test_unlabeled_single_value_column_is_typical_and_auto_approved() -> None:
    draft, store = _run(_candidate(), _value_table("Value", "185"))
    assert draft.review_status == "auto_approved"
    assert draft.value_role == "typical"
    assert value_role_bucket(draft.value_role) == "typical_or_nominal"
    assert draft.grade_id == _PRIMARY_ID
    assert draft.canonical_grade == _PRIMARY
    assert draft.bound_col_header == "Value"
    assert draft.evidence_quote == "185"
    assert draft.si_lower == pytest.approx(185.0)
    assert draft.si_upper == pytest.approx(185.0)
    assert draft.si_unit == "MPa"
    assert draft.property_category == "Mechanical"
    assert draft.conflict_group_id is None
    assert store.get(_PRIMARY_ID) is not None


def test_nominal_column_is_auto_approved_in_the_typical_bucket() -> None:
    draft, _store = _run(_candidate(), _value_table("Nominal", "185"))
    assert draft.review_status == "auto_approved"
    assert draft.value_role == "nominal"
    assert value_role_bucket(draft.value_role) == "typical_or_nominal"
    assert draft.grade_id == _PRIMARY_ID


def test_contradictory_role_header_is_unspecified_and_pending() -> None:
    both, _store = _run(_candidate(value_role="typical"), _value_table("Min / Max", "185"))
    assert both.review_status == "pending_review"
    assert both.value_role == "unspecified"
    assert both.reason_codes == ["value_role_header_contradiction"]
    assert "min_max_requires_review" not in both.reason_codes
    assert both.grade_id == _PRIMARY_ID
    assert both.is_safe_deferral is False

    declared, _store = _run(_candidate(value_role="typical"), _value_table("Min", "185"))
    assert declared.value_role == "unspecified"
    assert declared.reason_codes == ["value_role_header_contradiction"]
    assert declared.review_status == "pending_review"


def test_min_and_max_stay_pending_unless_explicitly_allowed() -> None:
    minimum, _store = _run(_candidate(), _value_table("Min", "185"))
    maximum, _store = _run(_candidate(), _value_table("Maximum", "185"))
    assert minimum.value_role == "min"
    assert maximum.value_role == "max"
    assert minimum.reason_codes == ["min_max_requires_review"]
    assert maximum.reason_codes == ["min_max_requires_review"]
    assert minimum.review_status == "pending_review"
    assert minimum.si_lower == pytest.approx(185.0)
    assert minimum.is_safe_deferral is False

    allowed, _store = _run(
        _candidate(),
        _value_table("Min", "185"),
        allow_auto_approve_min_max=True,
    )
    assert allowed.review_status == "auto_approved"
    assert allowed.value_role == "min"
    assert value_role_bucket(allowed.value_role) == "min"


def test_cell_value_must_match_the_cited_cell_exactly() -> None:
    wrong, _store = _run(_candidate(raw_value_str="186"), _value_table("Value", "185"))
    assert wrong.review_status == "pending_review"
    assert wrong.reason_codes == ["cell_value_mismatch"]
    assert wrong.evidence_quote == "185"
    assert wrong.raw_value_str == "186"
    assert wrong.is_safe_deferral is False

    decimal, _store = _run(_candidate(raw_value_str="185.0"), _value_table("Value", "185"))
    assert decimal.reason_codes == ["cell_value_mismatch"]

    embedded, _store = _run(_candidate(raw_value_str="185"), _value_table("Value", "1185"))
    assert embedded.reason_codes == ["cell_value_mismatch"]
    assert embedded.evidence_quote == "1185"


def test_cross_cell_number_is_not_borrowed() -> None:
    block = _grade_table("Value", "Typical", "185", "90")
    draft, _store = _run(_candidate(source_col_idx=2, raw_value_str="185"), block)
    assert draft.review_status == "pending_review"
    assert draft.reason_codes == ["cell_value_mismatch"]
    assert draft.evidence_quote == "90"
    assert draft.grade_id == _PRIMARY_ID


def test_headerless_table_skips_the_model_and_defers(tmp_path: Any) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise AssertionError("headerless table must not call DashScope")

    client = DashScopeClient(
        tmp_path,
        api_key="sk-test",
        base_url="https://dashscope.test/compatible-mode/v1",
        transport=httpx.MockTransport(handler),
    )
    headerless = _value_table("Value", "185", has_valid_header=False, content_hash="headerless")
    flagged = _value_table(
        "Value",
        "185",
        safe_deferral=True,
        content_hash="flagged",
        block_id="block-flagged",
    )
    with client:
        for block in (headerless, flagged):
            result = extract_block_properties(block, _context(single=True), client)
            assert result.safe_deferral is True
            assert result.deferral_reason == "headerless_table_unmerged"
            assert result.candidates == []
            assert result.from_cache is False
            assert result.cache_key is None
            drafts = verify_block_extraction(result, block, _context(single=True), GradeStore())
            assert len(drafts) == 1
            _assert_pg_check(drafts[0])
            assert drafts[0].reason_codes == ["headerless_table_unmerged"]
            assert drafts[0].is_safe_deferral is True
            assert drafts[0].review_status == "pending_review"

    store = GradeStore()
    draft, _store = _run(_candidate(), headerless, store=store)
    assert draft.reason_codes == ["headerless_table_unmerged"]
    assert draft.is_safe_deferral is True
    assert store.export_rows()["material_grades"] == []


def test_condition_state_must_agree_with_the_column_header() -> None:
    dry_on_cond, _store = _run(
        _candidate(condition_state="dry"),
        _value_table("Cond.", "185", property_label="Tensile Strength, dry"),
    )
    assert dry_on_cond.reason_codes == ["condition_state_header_mismatch"]
    assert dry_on_cond.review_status == "pending_review"
    assert dry_on_cond.is_safe_deferral is False

    wet_on_dry, _store = _run(
        _candidate(condition_state="conditioned"),
        _value_table("Dry", "185", property_label="Tensile Strength, conditioned"),
    )
    assert wet_on_dry.reason_codes == ["condition_state_header_mismatch"]

    adopted, _store = _run(_candidate(), _value_table("Cond.", "185"))
    assert adopted.review_status == "auto_approved"
    assert adopted.condition_state == "conditioned"
    assert adopted.condition_provenance_json["condition_state"] == "col_header"


def test_verifier_keeps_a_comparison_column_when_the_model_names_the_primary() -> None:
    block = _grade_table("70G33L", "70G30HSL", "185", "185")
    comparison_id = make_grade_id(_COMPARISON)
    swallowed, store = _run(
        _candidate(source_col_idx=2, grade_raw="Zytel 70G33L"),
        block,
        single=False,
    )
    assert swallowed.review_status == "pending_review"
    assert swallowed.reason_codes == ["grade_header_mismatch"]
    assert swallowed.grade_id == comparison_id
    assert swallowed.canonical_grade == _COMPARISON
    assert swallowed.grade_id != _PRIMARY_ID
    assert swallowed.is_safe_deferral is False
    assert store.get(_PRIMARY_ID) is not None
    assert store.get(comparison_id) is not None

    own, _store = _run(_candidate(source_col_idx=2), block, single=False, store=store)
    assert own.review_status == "auto_approved"
    assert own.grade_id == comparison_id
    assert own.canonical_grade == _COMPARISON

    primary, _store = _run(
        _candidate(source_col_idx=1, raw_value_str="185"),
        block,
        single=False,
        store=store,
    )
    assert primary.review_status == "auto_approved"
    assert primary.grade_id == _PRIMARY_ID
    assert primary.evidence_quote == "185"


@pytest.mark.parametrize("anchor", ["cell", "row_header", "col_header"])
def test_exclusive_footnote_condition_records_provenance(anchor: str) -> None:
    kwargs: dict[str, Any] = {
        "footnote_map": {"1": "1) measured at 23°C", "2": "2) 50% RH"},
    }
    if anchor == "cell":
        kwargs["value_markers"] = ["1"]
    elif anchor == "row_header":
        kwargs["row_markers"] = ["1"]
    else:
        kwargs["header_markers"] = ["1"]
    draft, _store = _run(
        _candidate(condition_temp_c=23),
        _value_table("Value", "185", **kwargs),
    )
    assert draft.review_status == "auto_approved"
    assert draft.condition_provenance_json["condition_temp_c"] == "footnote:1"
    assert draft.bound_footnote_markers == ["1"]
    assert "unrelated_footnote_leak" not in draft.reason_codes


def test_cell_row_and_column_text_can_ground_a_condition() -> None:
    from_cell, _store = _run(
        _candidate(raw_value_str="185", condition_temp_c=23),
        _value_table("Value", "185 at 23°C"),
    )
    assert from_cell.review_status == "auto_approved"
    assert from_cell.condition_provenance_json["condition_temp_c"] == "cell"

    from_row, _store = _run(
        _candidate(condition_temp_c=23),
        _value_table("Value", "185", property_label="Tensile Strength at 23°C"),
    )
    assert from_row.review_status == "auto_approved"
    assert from_row.condition_provenance_json["condition_temp_c"] == "row_header"


def test_unrelated_footnote_is_a_hard_failure() -> None:
    block = _value_table(
        "Value",
        "185",
        value_markers=["1"],
        footnote_map={"1": "1) method note", "2": "2) 50% RH"},
    )
    draft, _store = _run(_candidate(condition_humidity_pct=50), block)
    assert draft.review_status == "pending_review"
    assert draft.reason_codes == ["unrelated_footnote_leak"]
    assert draft.is_safe_deferral is False
    assert "condition_humidity_pct" not in draft.condition_provenance_json


def test_caption_only_condition_is_safe_deferral() -> None:
    block = _value_table(
        "Value",
        "185",
        caption="All values measured at 23°C",
        content_text="narrative without a temperature",
    )
    draft, _store = _run(_candidate(condition_temp_c=23), block)
    assert draft.review_status == "pending_review"
    assert draft.reason_codes == ["table_caption_condition_deferred"]
    assert draft.is_safe_deferral is True
    assert draft.trust_level == "model_extracted"
    assert draft.conflict_group_id is None

    invented, _store = _run(
        _candidate(condition_temp_c=23),
        _value_table("Value", "185", content_text="tested at 23°C"),
    )
    assert invented.reason_codes == ["ungrounded_condition"]
    assert invented.is_safe_deferral is False

    mixed, _store = _run(
        _candidate(raw_value_str="186", condition_temp_c=23),
        _value_table("Value", "185", caption="All values measured at 23°C"),
    )
    assert "cell_value_mismatch" in mixed.reason_codes
    assert "table_caption_condition_deferred" in mixed.reason_codes
    assert mixed.is_safe_deferral is False


def test_unsupported_expressions_and_units_stay_pending_with_null_si() -> None:
    plus_minus, _store = _run(
        _candidate(raw_value_str="185 ± 5"),
        _value_table("Value", "185 ± 5"),
    )
    assert plus_minus.reason_codes == ["plus_minus_unsupported"]
    assert plus_minus.value_relation == "plus_minus_unsupported"
    assert plus_minus.si_lower is None and plus_minus.si_upper is None
    assert plus_minus.review_status == "pending_review"

    opened, _store = _run(
        _candidate(raw_value_str="(100, 200]"),
        _value_table("Value", "(100, 200]"),
    )
    assert opened.reason_codes == ["bounded_open_unsupported"]
    assert opened.value_relation == "bounded_open_unsupported"
    assert opened.si_lower is None and opened.si_upper is None

    impact, _store = _run(
        _candidate(
            property_name_std="notched_impact_kj_m2",
            raw_value_str="10",
            raw_unit="J/m",
        ),
        _value_table("Value", "10", unit="J/m"),
    )
    assert impact.reason_codes == ["unsupported_unit"]
    assert impact.si_lower is None and impact.si_upper is None
    assert impact.value_relation == "exact"

    for unit in ("/K", "1/K"):
        cte, _store = _run(
            _candidate(property_name_std="cte", raw_value_str="20", raw_unit=unit),
            _value_table("Value", "20", unit=unit),
        )
        assert cte.reason_codes == ["cte_scale_missing"]
        assert cte.si_lower is None and cte.si_upper is None
        assert cte.review_status == "pending_review"
        assert cte.is_safe_deferral is False


def test_physical_bounds_keep_si_and_route_to_review() -> None:
    high, _store = _run(_candidate(raw_value_str="600"), _value_table("Value", "600"))
    low, _store = _run(_candidate(raw_value_str="1"), _value_table("Value", "1"))
    assert high.reason_codes == ["out_of_physical_bounds"]
    assert low.reason_codes == ["out_of_physical_bounds"]
    assert high.si_lower == pytest.approx(600.0)
    assert high.si_upper == pytest.approx(600.0)
    assert low.si_lower == pytest.approx(1.0)
    assert high.review_status == "pending_review"
    assert high.grade_id == _PRIMARY_ID


@pytest.mark.parametrize(
    ("name", "raw", "unit", "value"),
    [
        ("hdt", "200", "°C", "200"),
        ("ul94_rating", "V-0", None, "V-0"),
        ("dielectric_constant", "3.2", None, "3.2"),
    ],
)
def test_missing_mandatory_condition_is_pending(
    name: str,
    raw: str,
    unit: str | None,
    value: str,
) -> None:
    draft, _store = _run(
        _candidate(property_name_std=name, raw_value_str=raw, raw_unit=unit),
        _value_table("Value", value, unit=unit or ""),
    )
    assert draft.review_status == "pending_review"
    assert draft.reason_codes == ["missing_mandatory_condition"]
    assert draft.is_safe_deferral is False
    if name == "hdt":
        assert draft.si_lower == pytest.approx(200.0)
    if name == "ul94_rating":
        assert draft.enum_value_std == "V-0"
        assert draft.value_relation == "enum"
        assert draft.si_lower is None


def test_grounded_hdt_load_is_auto_approved_and_a_near_number_is_not() -> None:
    grounded, _store = _run(
        _candidate(
            property_name_std="hdt",
            raw_value_str="200",
            raw_unit="°C",
            condition_load_mpa=1.8,
        ),
        _value_table(
            "Value",
            "200",
            unit="°C",
            value_markers=["1"],
            footnote_map={"1": "1) load 1.8 MPa"},
        ),
    )
    assert grounded.review_status == "auto_approved"
    assert grounded.condition_provenance_json["condition_load_mpa"] == "footnote:1"
    assert grounded.si_lower == pytest.approx(200.0)
    assert grounded.condition_load_mpa == pytest.approx(1.8)

    near, _store = _run(
        _candidate(
            property_name_std="hdt",
            raw_value_str="200",
            raw_unit="°C",
            condition_load_mpa=1.8,
        ),
        _value_table(
            "Value",
            "200",
            unit="°C",
            value_markers=["1"],
            footnote_map={"1": "1) load 1.82 MPa"},
        ),
    )
    assert near.reason_codes == ["ungrounded_condition"]
    assert near.review_status == "pending_review"


def test_extract_block_properties_caches_temperature_zero(tmp_path: Any) -> None:
    calls: list[httpx.Request] = []
    content = json.dumps(
        {
            "candidates": [
                {
                    "property_name_std": "tensile_strength",
                    "property_name_raw": "Tensile Strength",
                    "raw_value_str": "185",
                    "raw_unit": "MPa",
                    "source_row_idx": 1,
                    "source_col_idx": 1,
                }
            ]
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = {
            "choices": [{"message": {"role": "assistant", "content": content}}],
        }
        return httpx.Response(200, json=body)

    block = _value_table(
        "Value",
        "185",
        content_hash="cache-block-s202",
        block_id="block-cache",
        footnote_map={"1": "1) 23°C"},
        value_markers=["1"],
    )
    context = _context(single=True)

    def _client() -> DashScopeClient:
        return DashScopeClient(
            tmp_path,
            api_key="sk-test",
            base_url="https://dashscope.test/compatible-mode/v1",
            transport=httpx.MockTransport(handler),
        )

    with _client() as client:
        first = extract_block_properties(block, context, client)
        second = extract_block_properties(block, context, client)
    assert len(calls) == 1
    raw = calls[0].content.decode("utf-8")
    body = json.loads(raw)
    assert body["temperature"] == 0
    assert isinstance(body["temperature"], int)
    assert '"temperature": 0' in raw
    assert body["response_format"] == {"type": "json_object"}
    user = body["messages"][1]["content"]
    assert "footnote_map" in user
    assert "table_grid_json" in user
    assert "1) 23°C" in user
    assert "185" in user
    assert first.from_cache is False
    assert second.from_cache is True
    assert second.cache_key == first.cache_key
    assert second.cache_key is not None and len(second.cache_key) == 64
    assert len(second.candidates) == 1
    assert second.candidates[0].raw_value_str == "185"
    assert second.extraction_meta_json["temperature"] == 0
    assert second.extraction_meta_json["from_cache"] is True

    with _client() as client:
        third = extract_block_properties(block, context, client)
    assert len(calls) == 1
    assert third.from_cache is True
    assert third.cache_key == first.cache_key
    drafts = verify_block_extraction(third, block, context, GradeStore())
    assert len(drafts) == 1
    _assert_pg_check(drafts[0])
    assert drafts[0].review_status == "auto_approved"
    assert drafts[0].extraction_meta_json["cache_key"] == first.cache_key
    assert drafts[0].grade_id == _PRIMARY_ID


@pytest.mark.parametrize(
    ("evidence", "temp", "source"),
    [
        ("1) notched impact at -30 °C", -30.0, "footnote:1"),
        ("1) conditioned at -40℃", -40.0, "footnote:1"),
        ("1) tested at −30 °C", -30.0, "footnote:1"),
    ],
)
def test_negative_temperature_is_grounded(evidence: str, temp: float, source: str) -> None:
    draft, _store = _run(
        _candidate(condition_temp_c=temp),
        _value_table(
            "Value",
            "185",
            value_markers=["1"],
            footnote_map={"1": evidence},
        ),
    )
    assert draft.review_status == "auto_approved"
    assert draft.condition_temp_c == pytest.approx(temp)
    assert draft.condition_provenance_json["condition_temp_c"] == source


def test_range_hyphen_is_not_read_as_a_negative_temperature() -> None:
    block = _value_table(
        "Value",
        "185",
        value_markers=["1"],
        footnote_map={"1": "1) annealed at 23-25 °C"},
    )
    negative, _store = _run(_candidate(condition_temp_c=-25), block)
    assert negative.review_status == "pending_review"
    assert negative.reason_codes == ["ungrounded_condition"]
    assert "condition_temp_c" not in negative.condition_provenance_json

    lower, _store = _run(_candidate(condition_temp_c=23), block)
    assert lower.review_status == "auto_approved"
    assert lower.condition_provenance_json["condition_temp_c"] == "footnote:1"

    upper, _store = _run(_candidate(condition_temp_c=25), block)
    assert upper.review_status == "auto_approved"
    assert upper.condition_provenance_json["condition_temp_c"] == "footnote:1"


def test_row_grade_survives_a_property_column_and_rejects_the_wrong_raw_grade() -> None:
    label = "Tensile Strength (MPa)"
    rows = [
        [_cell("Sample"), _cell(label)],
        [
            _cell("70G30HSL"),
            _cell("185", row_headers=["70G30HSL"], col_headers=[label]),
        ],
    ]
    block = _table(rows)
    comparison_id = make_grade_id(_COMPARISON)
    owned, _store = _run(_candidate(), block, single=False)
    assert owned.review_status == "auto_approved"
    assert owned.grade_id == comparison_id
    assert owned.canonical_grade == _COMPARISON
    assert owned.grade_id != _PRIMARY_ID
    assert owned.bound_col_header == label

    swapped, _store = _run(
        _candidate(grade_raw="Zytel 70G33L"),
        block,
        single=False,
    )
    assert swapped.review_status == "pending_review"
    assert swapped.reason_codes == ["grade_header_mismatch"]
    assert swapped.grade_id == comparison_id
    assert swapped.canonical_grade == _COMPARISON
    assert swapped.is_safe_deferral is False

    guessed = _table(
        [
            [_cell("Sample"), _cell(label)],
            [
                _cell("Control"),
                _cell("185", row_headers=["Control"], col_headers=[label]),
            ],
        ]
    )
    refused, store = _run(
        _candidate(grade_raw="Zytel 70G33L"),
        guessed,
        single=False,
    )
    assert refused.review_status == "pending_review"
    assert refused.reason_codes == ["unresolved_grade"]
    assert refused.grade_id is None
    assert store.get(_PRIMARY_ID) is None


def test_text_block_resolves_grade_raw_without_a_column() -> None:
    block = ParsedBlockDraft(
        doc_id="doc-1",
        parser_run_id="run-1",
        block_type="text",
        page_no=2,
        block_id="block-text",
        content_hash="hash-text",
        content_text="Zytel 70G33L has a tensile strength of 185 MPa.",
    )
    draft, store = _run(
        _candidate(grade_raw="Zytel 70G33L", evidence_quote="185 MPa"),
        block,
        single=False,
    )
    assert draft.review_status == "auto_approved"
    assert draft.grade_id == _PRIMARY_ID
    assert draft.canonical_grade == _PRIMARY
    assert draft.evidence_quote == "185 MPa"
    assert store.get(_PRIMARY_ID) is not None

    missing, empty = _run(_candidate(evidence_quote="185 MPa"), block, single=False)
    assert missing.review_status == "pending_review"
    assert missing.reason_codes == ["unresolved_grade"]
    assert missing.grade_id is None
    assert empty.get(_PRIMARY_ID) is None
