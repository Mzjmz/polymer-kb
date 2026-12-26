"""W17-02 regression tests for safe deferral of non-persistable property drafts."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Self

import pytest

from polymer_kb.ingestion import conflicts, pipeline
from polymer_kb.ingestion.pipeline import DocumentMetadata, ingest_mineru_payload
from polymer_kb.ingestion.verifier import VerifiedPropertyDraft


class _FakeCursor:
    def __init__(self, row: dict[str, Any] | None = None) -> None:
        self._row = row

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    def execute(self, _sql: str, _params: Any = None) -> _FakeCursor:
        return self

    def fetchall(self) -> list[dict[str, Any]]:
        return [self._row] if self._row is not None else []

    def fetchone(self) -> dict[str, Any] | None:
        return self._row


class _DelegatingCursor:
    def __init__(self, conn: _RecordingConn) -> None:
        self._conn = conn
        self._cur = _FakeCursor()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    def execute(self, sql: str, params: Any = None) -> _FakeCursor:
        self._cur = self._conn.execute(sql, params)
        return self._cur

    def fetchall(self) -> list[dict[str, Any]]:
        return self._cur.fetchall()

    def fetchone(self) -> dict[str, Any] | None:
        return self._cur.fetchone()


class _RecordingConn:
    def __init__(self, *, dedupe_existing: set[tuple[str, str, str | None, str | None]] | None = None) -> None:
        self.review_rows: list[dict[str, Any]] = []
        self.status_updates: list[str] = []
        self._dedupe_existing = set(dedupe_existing or ())

    def execute(self, sql: str, params: Any = None) -> _FakeCursor:
        text = str(sql)
        if "SELECT review_id" in text and "FROM review_queue" in text and isinstance(params, dict):
            key = (
                str(params.get("block_id") or ""),
                str(params.get("reason") or ""),
                params.get("property_name_std"),
                params.get("raw_value_str"),
            )
            if key in self._dedupe_existing:
                return _FakeCursor({"review_id": 1})
            return _FakeCursor(None)
        if "INSERT INTO review_queue" in text and isinstance(params, dict):
            payload_obj = params.get("payload")
            payload = getattr(payload_obj, "obj", payload_obj)
            self.review_rows.append(
                {
                    "block_id": params.get("block_id"),
                    "doc_id": params.get("doc_id"),
                    "reason_code": params.get("reason"),
                    "is_safe_deferral": params.get("is_safe"),
                    "payload": payload,
                }
            )
        if "SET parse_status" in text and isinstance(params, dict):
            self.status_updates.append(str(params.get("status")))
        return _FakeCursor()

    def cursor(self, row_factory: Any = None) -> _DelegatingCursor:
        del row_factory
        return _DelegatingCursor(self)


class _MixedPropertiesClient:
    """Emit configured property candidates through the real verifier pipeline."""

    def __init__(self, candidates: list[dict[str, Any]]) -> None:
        self._candidates = candidates

    def extract_structured(self, **_kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            parsed_json={"candidates": self._candidates},
            content="{}",
            from_cache=False,
            cache_key="w" * 64,
        )


def _tds_payload() -> list[dict[str, Any]]:
    return [
        {
            "type": "table",
            "page_idx": 0,
            "table_body": (
                "<table>"
                "<tr><th>Property</th><th>ULTEM 2300</th><th>Unit</th><th>Standard</th></tr>"
                "<tr><td>Tensile strength</td><td>170</td><td>MPa</td><td>ASTM D638</td></tr>"
                "<tr><td>Dielectric strength</td><td>28</td><td>kV/mm</td><td>ASTM D149</td></tr>"
                "<tr><td>Refractive index</td><td>1.66</td><td>-</td><td>ASTM D542</td></tr>"
                "<tr><td>Compressive modulus</td><td>4200</td><td>MPa</td><td>ASTM D695</td></tr>"
                "<tr><td>Shear strength</td><td>96</td><td>MPa</td><td>ASTM D732</td></tr>"
                "</table>"
            ),
            "table_caption": ["Typical properties of ULTEM 2300"],
        }
    ]


def _mixed_candidates() -> list[dict[str, Any]]:
    return [
        {
            "property_name_std": "tensile_strength",
            "property_name_raw": "Tensile strength",
            "grade_raw": "ULTEM 2300",
            "value_role": "typical",
            "raw_value_str": "170",
            "raw_unit": "MPa",
            "test_standard_raw": "ASTM D638",
            "condition_state": "unspecified",
            "source_row_idx": 1,
            "source_col_idx": 1,
            "evidence_page": 1,
        },
        {
            "property_name_std": "dielectric_strength",
            "property_name_raw": "Dielectric strength",
            "grade_raw": "ULTEM 2300",
            "value_role": "typical",
            "raw_value_str": "28",
            "raw_unit": "kV/mm",
            "test_standard_raw": "ASTM D149",
            "condition_state": "unspecified",
            "source_row_idx": 2,
            "source_col_idx": 1,
            "evidence_page": 1,
        },
        {
            "property_name_std": "refractive_index",
            "property_name_raw": "Refractive index",
            "grade_raw": "ULTEM 2300",
            "value_role": "typical",
            "raw_value_str": "1.66",
            "raw_unit": None,
            "test_standard_raw": "ASTM D542",
            "condition_state": "unspecified",
            "source_row_idx": 3,
            "source_col_idx": 1,
            "evidence_page": 1,
        },
        {
            "property_name_std": "compressive_modulus",
            "property_name_raw": "Compressive modulus",
            "grade_raw": "ULTEM 2300",
            "value_role": "typical",
            "raw_value_str": "4200",
            "raw_unit": "MPa",
            "test_standard_raw": "ASTM D695",
            "condition_state": "unspecified",
            "source_row_idx": 4,
            "source_col_idx": 1,
            "evidence_page": 1,
        },
        {
            "property_name_std": "shear_strength",
            "property_name_raw": "Shear strength",
            "grade_raw": "ULTEM 2300",
            "value_role": "typical",
            "raw_value_str": "96",
            "raw_unit": "MPa",
            "test_standard_raw": "ASTM D732",
            "condition_state": "unspecified",
            "source_row_idx": 5,
            "source_col_idx": 1,
            "evidence_page": 1,
        },
    ]


def _make_draft(**overrides: Any) -> VerifiedPropertyDraft:
    base: dict[str, Any] = {
        "doc_id": "doc-w1702",
        "block_id": "blk-1",
        "grade_id": "grade-1",
        "property_category": "Mechanical",
        "property_name_std": "tensile_strength",
        "raw_value_str": "170",
        "raw_unit": "MPa",
        "condition_state": "dry",
        "review_status": "auto_approved",
        "is_safe_deferral": False,
        "reason_codes": [],
        "verifier_report_json": {},
        "condition_extra_json": {},
        "bound_footnote_markers": [],
        "condition_provenance_json": {},
        "extraction_meta_json": {},
    }
    base.update(overrides)
    return VerifiedPropertyDraft.model_construct(**base)


def test_mixed_valid_and_unknown_properties_safely_deferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[VerifiedPropertyDraft] = []

    def _fake_persist(_conn: Any, drafts: list[VerifiedPropertyDraft]) -> list[Any]:
        for item in drafts:
            snap = conflicts._snapshot_from_draft(item)
            persisted.append(item)
            assert snap.property_name_std == "tensile_strength"
        return [SimpleNamespace(review_status=item.review_status) for item in drafts]

    monkeypatch.setattr(pipeline, "persist_verified_properties", _fake_persist)
    conn = _RecordingConn()
    result = ingest_mineru_payload(
        conn,  # type: ignore[arg-type]
        _tds_payload(),
        DocumentMetadata(
            doc_id="doc-w1702-ultem",
            doc_type="TDS",
            polymer_family="PEI",
            manufacturer="SABIC",
            primary_canonical_grade="ULTEM 2300",
        ),
        dashscope_client=_MixedPropertiesClient(_mixed_candidates()),  # type: ignore[arg-type]
        parser_run_id="w1702",
        enable_headerless_table_merge=False,
        extract_text_blocks="none",
    )

    assert result.parse_status == "ready_for_index"
    assert result.properties_inserted == 1
    assert [draft.property_name_std for draft in persisted] == ["tensile_strength"]

    unknown_reviews = [
        row for row in conn.review_rows if row["reason_code"] == "unknown_property"
    ]
    assert len(unknown_reviews) == 4
    for row in unknown_reviews:
        assert row["is_safe_deferral"] is True
        assert row["payload"]["is_safe_deferral"] is True
        assert row["payload"]["deferred_as_safe"] is True
        assert row["payload"]["verifier_report_json"]["is_safe_deferral"] is False
    assert {row["payload"]["property_name_std"] for row in unknown_reviews} == {
        "dielectric_strength",
        "refractive_index",
        "compressive_modulus",
        "shear_strength",
    }
    assert result.safe_deferral_count == 4
    assert result.pending_review_count == 0
    assert result.auto_approved_count == 1


def test_all_unknown_properties_skip_persistence(monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def _fail_if_called(_conn: Any, _drafts: list[VerifiedPropertyDraft]) -> list[Any]:
        nonlocal called
        called = True
        raise AssertionError("persist_verified_properties must not be called")

    monkeypatch.setattr(pipeline, "persist_verified_properties", _fail_if_called)
    conn = _RecordingConn()
    unknown_only = _mixed_candidates()[1:]
    result = ingest_mineru_payload(
        conn,  # type: ignore[arg-type]
        _tds_payload(),
        DocumentMetadata(
            doc_id="doc-w1702-all-unknown",
            doc_type="TDS",
            polymer_family="PEI",
            manufacturer="SABIC",
            primary_canonical_grade="ULTEM 2300",
        ),
        dashscope_client=_MixedPropertiesClient(unknown_only),  # type: ignore[arg-type]
        parser_run_id="w1702-all-unknown",
        enable_headerless_table_merge=False,
        extract_text_blocks="none",
    )

    assert called is False
    assert result.parse_status == "ready_for_index"
    assert result.properties_inserted == 0
    assert result.safe_deferral_count == 4
    assert len(conn.review_rows) == 4


def test_unknown_property_with_concurrent_non_safe_reason_stays_non_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unknown_and_bad_state = _make_draft(
        block_id="blk-u1",
        property_name_std="dielectric_strength",
        condition_state="humid",
        is_safe_deferral=False,
        reason_codes=["unknown_property"],
    )
    unknown_and_header_mismatch = _make_draft(
        block_id="blk-u2",
        property_name_std="refractive_index",
        condition_state="unspecified",
        is_safe_deferral=False,
        reason_codes=["unknown_property", "grade_header_mismatch"],
    )
    pure_unknown = _make_draft(
        block_id="blk-u3",
        property_name_std="shear_strength",
        condition_state="unspecified",
        is_safe_deferral=False,
        reason_codes=["unknown_property"],
        verifier_report_json={"is_safe_deferral": False, "reason_codes": ["unknown_property"]},
    )
    monkeypatch.setattr(
        pipeline,
        "_extract_documents_blocks",
        lambda *_args, **_kwargs: (
            [unknown_and_bad_state, unknown_and_header_mismatch, pure_unknown],
            1,
            3,
            [],
        ),
    )
    monkeypatch.setattr(
        pipeline,
        "persist_verified_properties",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("should not persist")),
    )
    conn = _RecordingConn()
    result = ingest_mineru_payload(
        conn,  # type: ignore[arg-type]
        _tds_payload(),
        DocumentMetadata(doc_id="doc-w1702-mixed-reasons", doc_type="TDS", polymer_family="PEI"),
        dashscope_client=_MixedPropertiesClient([]),  # type: ignore[arg-type]
        parser_run_id="w1702-mixed-reasons",
        enable_headerless_table_merge=False,
        extract_text_blocks="none",
    )

    assert result.parse_status == "ready_for_index"
    assert result.properties_inserted == 0
    assert result.safe_deferral_count == 1
    by_block = {r["block_id"]: r for r in conn.review_rows}
    assert by_block["blk-u1"]["reason_code"] == "invalid_condition_state"
    assert by_block["blk-u1"]["is_safe_deferral"] is False
    assert by_block["blk-u1"]["payload"]["is_safe_deferral"] is False
    assert "deferred_as_safe" not in by_block["blk-u1"]["payload"]

    assert by_block["blk-u2"]["reason_code"] == "grade_header_mismatch"
    assert by_block["blk-u2"]["is_safe_deferral"] is False
    assert by_block["blk-u2"]["payload"]["is_safe_deferral"] is False
    assert "deferred_as_safe" not in by_block["blk-u2"]["payload"]

    assert by_block["blk-u3"]["reason_code"] == "unknown_property"
    assert by_block["blk-u3"]["is_safe_deferral"] is True
    assert by_block["blk-u3"]["payload"]["is_safe_deferral"] is True
    assert by_block["blk-u3"]["payload"]["deferred_as_safe"] is True
    assert by_block["blk-u3"]["payload"]["verifier_report_json"]["is_safe_deferral"] is False


def test_blank_and_edge_fields_are_never_persisted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drafts = [
        _make_draft(block_id="   ", property_name_std="dielectric_strength", is_safe_deferral=False, reason_codes=["unknown_property"]),
        _make_draft(block_id="blk-doc-blank", doc_id="   ", property_name_std="tensile_strength", reason_codes=[]),
        _make_draft(block_id="blk-grade-blank", grade_id="   ", property_name_std="tensile_strength", reason_codes=[]),
        _make_draft(block_id="blk-prop-blank", property_name_std="   ", reason_codes=[]),
        _make_draft(block_id="blk-prop-empty", property_name_std="", reason_codes=["missing_property_name"]),
        _make_draft(block_id="blk-prop-none", property_name_std=None, reason_codes=[]),
        _make_draft(block_id="blk-prop-padded", property_name_std=" tensile_strength ", reason_codes=[]),
        _make_draft(block_id="blk-prop-list", property_name_std=["tensile_strength"], reason_codes=[]),
        _make_draft(block_id="blk-state-list", condition_state=["dry"], reason_codes=[]),
        _make_draft(block_id="blk-valid", raw_value_str="180", is_safe_deferral=True),
        _make_draft(block_id="blk-dedup", property_name_std="dielectric_strength", raw_value_str="99", reason_codes=["unknown_property"]),
    ]
    monkeypatch.setattr(
        pipeline,
        "_extract_documents_blocks",
        lambda *_args, **_kwargs: (drafts, 1, len(drafts), []),
    )
    persisted: list[VerifiedPropertyDraft] = []

    def _fake_persist(_conn: Any, items: list[VerifiedPropertyDraft]) -> list[Any]:
        for item in items:
            conflicts._snapshot_from_draft(item)
            persisted.append(item)
        return [SimpleNamespace(review_status=item.review_status) for item in items]

    monkeypatch.setattr(pipeline, "persist_verified_properties", _fake_persist)
    conn = _RecordingConn(
        dedupe_existing={("blk-dedup", "unknown_property", "dielectric_strength", "99")}
    )
    result = ingest_mineru_payload(
        conn,  # type: ignore[arg-type]
        _tds_payload(),
        DocumentMetadata(doc_id="doc-w1702-edges", doc_type="TDS", polymer_family="PEI"),
        dashscope_client=_MixedPropertiesClient([]),  # type: ignore[arg-type]
        parser_run_id="w1702-edges",
        enable_headerless_table_merge=False,
        extract_text_blocks="none",
    )

    assert [d.block_id for d in persisted] == ["blk-valid"]
    assert result.properties_inserted == 1
    by_block = {r["block_id"]: r for r in conn.review_rows}
    assert "   " not in by_block
    assert "blk-dedup" not in by_block
    assert by_block["blk-doc-blank"]["reason_code"] == "missing_required_identity"
    assert by_block["blk-grade-blank"]["reason_code"] == "unresolved_grade"
    assert by_block["blk-prop-blank"]["reason_code"] == "missing_property_name"
    assert by_block["blk-prop-empty"]["reason_code"] == "missing_property_name"
    assert by_block["blk-prop-none"]["reason_code"] == "missing_property_name"
    assert by_block["blk-prop-padded"]["reason_code"] == "unknown_property"
    assert by_block["blk-prop-padded"]["is_safe_deferral"] is True
    assert by_block["blk-prop-list"]["reason_code"] == "missing_property_name"
    assert by_block["blk-prop-list"]["is_safe_deferral"] is False
    assert by_block["blk-state-list"]["reason_code"] == "invalid_condition_state"
    assert by_block["blk-state-list"]["is_safe_deferral"] is False
    # 1 from persistable blk-valid + 1 newly inserted safe unknown row (padded).
    # Non-string list, blank block_id, and deduplicated blk-dedup are NOT counted.
    assert result.safe_deferral_count == 2


def test_invalid_condition_state_safely_deferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[VerifiedPropertyDraft] = []
    valid_draft = _make_draft(doc_id="doc-w1702-state", raw_value_str="170")
    bad_state_draft = _make_draft(
        doc_id="doc-w1702-state",
        raw_value_str="165",
        condition_state="humid",
        review_status="pending_review",
    )
    monkeypatch.setattr(
        pipeline,
        "_extract_documents_blocks",
        lambda *_args, **_kwargs: ([valid_draft, bad_state_draft], 1, 2, []),
    )

    def _fake_persist(_conn: Any, drafts: list[VerifiedPropertyDraft]) -> list[Any]:
        for item in drafts:
            conflicts._snapshot_from_draft(item)
            persisted.append(item)
        return [SimpleNamespace(review_status=item.review_status) for item in drafts]

    monkeypatch.setattr(pipeline, "persist_verified_properties", _fake_persist)
    conn = _RecordingConn()
    result = ingest_mineru_payload(
        conn,  # type: ignore[arg-type]
        _tds_payload(),
        DocumentMetadata(
            doc_id="doc-w1702-state",
            doc_type="TDS",
            polymer_family="PEI",
            primary_canonical_grade="ULTEM 2300",
        ),
        dashscope_client=_MixedPropertiesClient([]),  # type: ignore[arg-type]
        parser_run_id="w1702-state",
        enable_headerless_table_merge=False,
        extract_text_blocks="none",
    )

    assert result.parse_status == "ready_for_index"
    assert result.properties_inserted == 1
    assert [draft.raw_value_str for draft in persisted] == ["170"]
    assert len(conn.review_rows) == 1
    row = conn.review_rows[0]
    assert row["reason_code"] == "invalid_condition_state"
    assert row["is_safe_deferral"] is False
    assert row["payload"]["is_safe_deferral"] is False
    assert row["payload"]["raw_value_str"] == "165"
    assert row["payload"]["condition_state"] == "humid"
    assert result.safe_deferral_count == 0


def test_gradeless_draft_behavior_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gradeless_default = VerifiedPropertyDraft(
        doc_id="doc-w1702-gradeless",
        block_id="blk-g1",
        grade_id=None,
        property_name_std="tensile_strength",
        raw_value_str="100",
        is_safe_deferral=False,
        reason_codes=[],
    )
    gradeless_explicit_reason = VerifiedPropertyDraft(
        doc_id="doc-w1702-gradeless",
        block_id="blk-g2",
        grade_id=None,
        property_name_std="tensile_strength",
        raw_value_str="120",
        is_safe_deferral=True,
        reason_codes=["table_caption_condition_deferred", "ambiguous_grade"],
    )
    gradeless_no_block = VerifiedPropertyDraft(
        doc_id="doc-w1702-gradeless",
        block_id="",
        grade_id=None,
        property_name_std="tensile_strength",
        raw_value_str="130",
        is_safe_deferral=True,
        reason_codes=["unresolved_grade"],
    )
    gradeless_unknown_prop = VerifiedPropertyDraft(
        doc_id="doc-w1702-gradeless",
        block_id="blk-g3",
        grade_id=None,
        property_name_std="dielectric_strength",
        raw_value_str="28",
        is_safe_deferral=False,
        reason_codes=["ambiguous_grade", "unknown_property"],
    )
    monkeypatch.setattr(
        pipeline,
        "_extract_documents_blocks",
        lambda *_args, **_kwargs: (
            [
                gradeless_default,
                gradeless_explicit_reason,
                gradeless_no_block,
                gradeless_unknown_prop,
            ],
            1,
            4,
            [],
        ),
    )
    persist_called = False

    def _fail_if_called(_conn: Any, _drafts: list[VerifiedPropertyDraft]) -> list[Any]:
        nonlocal persist_called
        persist_called = True
        raise AssertionError("persist_verified_properties must not be called")

    monkeypatch.setattr(pipeline, "persist_verified_properties", _fail_if_called)
    conn = _RecordingConn()
    result = ingest_mineru_payload(
        conn,  # type: ignore[arg-type]
        _tds_payload(),
        DocumentMetadata(
            doc_id="doc-w1702-gradeless",
            doc_type="TDS",
            polymer_family="PEI",
        ),
        dashscope_client=_MixedPropertiesClient([]),  # type: ignore[arg-type]
        parser_run_id="w1702-gradeless",
        enable_headerless_table_merge=False,
        extract_text_blocks="none",
    )

    assert persist_called is False
    assert result.parse_status == "ready_for_index"
    assert result.properties_inserted == 0
    # Blank block_id is skipped by _open_block_review and not counted as inserted safe deferral.
    assert result.safe_deferral_count == 1
    assert [(r["block_id"], r["reason_code"], r["is_safe_deferral"]) for r in conn.review_rows] == [
        ("blk-g1", "unresolved_grade", False),
        ("blk-g2", "table_caption_condition_deferred", True),
        ("blk-g3", "ambiguous_grade", False),
    ]


@pytest.mark.parametrize(
    "bad_property",
    [
        "dielectric_strength",
        "refractive_index",
        "compressive_modulus",
        "shear_strength",
    ],
)
def test_conflicts_snapshot_still_rejects_unknown_property(bad_property: str) -> None:
    draft = VerifiedPropertyDraft(
        doc_id="doc-strict",
        block_id="blk-strict",
        grade_id="grade-strict",
        property_name_std=bad_property,
        raw_value_str="10",
    )
    with pytest.raises(ValueError, match="unknown property_name_std"):
        conflicts._snapshot_from_draft(draft)


def test_conflicts_snapshot_still_rejects_invalid_state_and_missing_ids() -> None:
    with pytest.raises(ValueError, match="unsupported condition_state"):
        conflicts._snapshot_from_draft(_make_draft(condition_state="humid"))
    for field in ("doc_id", "block_id", "grade_id", "property_name_std"):
        with pytest.raises(ValueError, match="requires doc_id, block_id, grade_id"):
            conflicts._snapshot_from_draft(_make_draft(**{field: ""}))
