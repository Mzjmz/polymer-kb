"""Offline unit tests for Track 3A catalog schemas and service methods."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Self

import pytest

from polymer_kb.api import schemas
from polymer_kb.api.schemas import (
    CatalogCapabilities,
    CatalogCounts,
    CatalogDocTypeSummary,
    CatalogDocumentItem,
    CatalogDocumentsResponse,
    CatalogFamilySummary,
    CatalogGradeItem,
    CatalogGradesResponse,
    CatalogOverviewResponse,
    CatalogPropertyVocabularyItem,
)
from polymer_kb.api.service import PolymerKBService
from polymer_kb.domain.families import POLYMER_FAMILIES
from polymer_kb.domain.properties import PROPERTY_VOCABULARY, UL94_RATINGS


class _StubCursor:
    def __init__(self, conn: _StubConn) -> None:
        self._conn = conn
        self._rows: list[dict[str, Any]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any]) -> None:
        self._conn.calls.append((sql, dict(params)))
        self._rows = self._conn.next_rows()

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _StubConn:
    def __init__(self, responses: list[list[dict[str, Any]]]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def cursor(self, row_factory: Any = None) -> _StubCursor:
        return _StubCursor(self)

    def next_rows(self) -> list[dict[str, Any]]:
        if not self._responses:
            raise AssertionError("unexpected SQL execution: no stub rows left")
        return self._responses.pop(0)


def test_catalog_schemas_exported_in_all() -> None:
    expected = {
        "CatalogCapabilities",
        "CatalogCounts",
        "CatalogDocTypeSummary",
        "CatalogDocumentItem",
        "CatalogDocumentsResponse",
        "CatalogFamilySummary",
        "CatalogGradeItem",
        "CatalogGradesResponse",
        "CatalogOverviewResponse",
        "CatalogPropertyVocabularyItem",
    }
    assert expected.issubset(set(schemas.__all__))
    for name in expected:
        assert getattr(schemas, name) is not None


def test_get_catalog_overview_full_distribution_vocabulary_and_scope() -> None:
    conn = _StubConn(
        [
            [
                {
                    "documents_ready": 5,
                    "documents_total": 7,
                    "grades_total": 12,
                    "active_blocks": 140,
                    "searchable_properties": 88,
                    "open_reviews": 3,
                    "outbox_pending": 1,
                }
            ],
            [
                {"polymer_family": "PA66", "document_count": 3},
                {"polymer_family": "PC", "document_count": 2},
                {"polymer_family": "ABS", "document_count": 1},
            ],
            [
                {"polymer_family": "PA66", "grade_count": 9},
                {"polymer_family": "PC", "grade_count": 3},
            ],
            [
                {"polymer_family": "PA66", "searchable_property_count": 60},
                {"polymer_family": "PC", "searchable_property_count": 28},
                {"polymer_family": "PEEK", "searchable_property_count": 0},
            ],
            [
                {"doc_type": "TDS", "document_count": 4},
                {"doc_type": "PAPER", "document_count": 2},
            ],
        ]
    )
    service = PolymerKBService(conn=conn)
    caps = CatalogCapabilities(
        mcp_http_enabled=True,
        mcp_endpoint="/mcp",
        openai_compat_enabled=True,
        auth_mode="api_key",
    )

    result = service.get_catalog_overview(
        caller_scope_filter="project:alpha",
        profile="v2",
        db_name="polymer_prod",
        collection_name="custom_chunks",
        capabilities=caps,
    )

    assert isinstance(result, CatalogOverviewResponse)
    assert result.scope_tag == "project:alpha"
    assert result.profile == "v2"
    assert result.db_name == "polymer_prod"
    assert result.collection_name == "custom_chunks"
    assert result.capabilities == caps
    assert result.counts == CatalogCounts(
        documents_ready=5,
        documents_total=7,
        grades_total=12,
        active_blocks=140,
        searchable_properties=88,
        open_reviews=3,
        outbox_pending=1,
    )

    # Every SQL query must bind the exact caller scope.
    assert len(conn.calls) == 5
    for sql, params in conn.calls:
        assert params == {"scope": "project:alpha"}
        assert "scope_tag = %(scope)s" in sql

    counts_sql = conn.calls[0][0]
    assert counts_sql.count("scope_tag = %(scope)s") == 7

    # All 34 authoritative families are present (plus any extra DB family like ABS).
    assert result.polymer_families == sorted(POLYMER_FAMILIES)
    assert len(result.polymer_families) == 34
    families_in_dist = {item.polymer_family for item in result.family_distribution}
    assert POLYMER_FAMILIES.issubset(families_in_dist)
    assert "ABS" in families_in_dist
    assert result.family_distribution[0] == CatalogFamilySummary(
        polymer_family="PA66",
        document_count=3,
        grade_count=9,
        searchable_property_count=60,
    )
    assert result.family_distribution[1] == CatalogFamilySummary(
        polymer_family="PC",
        document_count=2,
        grade_count=3,
        searchable_property_count=28,
    )
    assert result.family_distribution[2] == CatalogFamilySummary(
        polymer_family="ABS",
        document_count=1,
        grade_count=0,
        searchable_property_count=0,
    )
    zero_entries = [
        item for item in result.family_distribution if item.document_count == 0
    ]
    assert zero_entries == sorted(zero_entries, key=lambda x: x.polymer_family)
    assert all(
        item.grade_count == 0 and item.searchable_property_count == 0
        for item in zero_entries
    )

    assert result.doc_type_distribution == [
        CatalogDocTypeSummary(doc_type="TDS", document_count=4),
        CatalogDocTypeSummary(doc_type="PAPER", document_count=2),
    ]

    # All 26 property vocabulary items with SI units and sorted UL94 enum values.
    assert len(result.property_vocabulary) == len(PROPERTY_VOCABULARY) == 26
    expected_order = sorted(
        result.property_vocabulary,
        key=lambda item: (item.category, item.property_name_std),
    )
    assert result.property_vocabulary == expected_order
    vocab_by_name = {item.property_name_std: item for item in result.property_vocabulary}
    assert vocab_by_name["tensile_strength"] == CatalogPropertyVocabularyItem(
        property_name_std="tensile_strength",
        category="Mechanical",
        si_unit="MPa",
        is_enum=False,
        enum_values=[],
    )
    assert vocab_by_name["ul94_rating"] == CatalogPropertyVocabularyItem(
        property_name_std="ul94_rating",
        category="Flame",
        si_unit="enum",
        is_enum=True,
        enum_values=sorted(UL94_RATINGS),
    )


def test_get_catalog_overview_zeros_and_blank_scope_defaults_to_public() -> None:
    conn = _StubConn([[], [], [], [], []])
    service = PolymerKBService(conn=conn)

    result = service.get_catalog_overview(caller_scope_filter="   ")

    assert result.scope_tag == "public"
    assert result.profile == "v1"
    assert result.db_name is None
    assert result.collection_name == "polymer_knowledge_chunks"
    assert result.capabilities == CatalogCapabilities()
    assert result.counts == CatalogCounts()
    assert len(result.family_distribution) == 34
    assert all(
        item.document_count == 0
        and item.grade_count == 0
        and item.searchable_property_count == 0
        for item in result.family_distribution
    )
    assert result.doc_type_distribution == []
    assert all(params == {"scope": "public"} for _, params in conn.calls)


def test_list_catalog_documents_filters_escaping_and_pagination() -> None:
    created = datetime(2026, 1, 15, 10, 30, tzinfo=UTC)
    conn = _StubConn(
        [
            [{"total": 12}],
            [
                {
                    "doc_id": "doc-1",
                    "file_name": "pa66_100%_sheet.pdf",
                    "doc_type": "TDS",
                    "polymer_family": "PA66",
                    "manufacturer": "DuPont",
                    "doc_revision": "rev2",
                    "is_latest_revision": True,
                    "parse_status": "ready_for_index",
                    "scope_tag": "public",
                    "active_block_count": 14,
                    "searchable_property_count": 9,
                    "created_at": created,
                },
                {
                    "doc_id": "doc-2",
                    "file_name": None,
                    "doc_type": "TDS",
                    "polymer_family": "PA66",
                    "manufacturer": None,
                    "doc_revision": "rev1",
                    "is_latest_revision": False,
                    "parse_status": "parsed",
                    "scope_tag": "public",
                    "active_block_count": 0,
                    "searchable_property_count": 0,
                    "created_at": None,
                },
            ],
        ]
    )
    service = PolymerKBService(conn=conn)

    result = service.list_catalog_documents(
        caller_scope_filter="public",
        polymer_family="pa66",
        doc_type="tds",
        q=r"100%_test\path",
        latest_only=True,
        limit=5,
        offset=10,
    )

    assert isinstance(result, CatalogDocumentsResponse)
    assert result.scope_tag == "public"
    assert result.total == 12
    assert result.limit == 5
    assert result.offset == 10
    assert result.items == [
        CatalogDocumentItem(
            doc_id="doc-1",
            file_name="pa66_100%_sheet.pdf",
            doc_type="TDS",
            polymer_family="PA66",
            manufacturer="DuPont",
            doc_revision="rev2",
            is_latest_revision=True,
            parse_status="ready_for_index",
            scope_tag="public",
            active_block_count=14,
            searchable_property_count=9,
            created_at=created,
        ),
        CatalogDocumentItem(
            doc_id="doc-2",
            file_name=None,
            doc_type="TDS",
            polymer_family="PA66",
            manufacturer=None,
            doc_revision="rev1",
            is_latest_revision=False,
            parse_status="parsed",
            scope_tag="public",
            active_block_count=0,
            searchable_property_count=0,
            created_at=None,
        ),
    ]

    assert len(conn.calls) == 2
    count_sql, count_params = conn.calls[0]
    items_sql, items_params = conn.calls[1]

    expected_pattern = r"%100\%\_test\\path%"
    for sql in (count_sql, items_sql):
        assert "rd.scope_tag = %(scope)s" in sql
        assert "UPPER(rd.polymer_family) = UPPER(%(polymer_family)s)" in sql
        assert "UPPER(rd.doc_type) = UPPER(%(doc_type)s)" in sql
        assert "rd.is_latest_revision = TRUE" in sql
        assert r"rd.file_name ILIKE %(q_pattern)s ESCAPE '\'" in sql
        assert r"rd.doc_id ILIKE %(q_pattern)s ESCAPE '\'" in sql
        assert r"rd.manufacturer ILIKE %(q_pattern)s ESCAPE '\'" in sql

    assert "vsp.scope_tag = %(scope)s" in items_sql
    assert count_params == {
        "scope": "public",
        "polymer_family": "pa66",
        "doc_type": "tds",
        "q_pattern": expected_pattern,
    }
    assert items_params == {**count_params, "limit": 5, "offset": 10}


def test_list_catalog_documents_latest_only_false_and_blank_filters() -> None:
    conn = _StubConn([[{"total": 0}], []])
    service = PolymerKBService(conn=conn)

    result = service.list_catalog_documents(
        caller_scope_filter="  ",
        polymer_family="  ",
        doc_type="",
        q="   ",
        latest_only=False,
        limit=20,
        offset=0,
    )

    assert result.scope_tag == "public"
    assert result.total == 0
    assert result.items == []
    count_sql, count_params = conn.calls[0]
    assert "is_latest_revision" not in count_sql
    assert "polymer_family" not in count_sql
    assert "doc_type" not in count_sql
    assert "ILIKE" not in count_sql
    assert count_params == {"scope": "public"}


@pytest.mark.parametrize(
    ("limit", "offset"),
    [
        (0, 0),
        (-1, 0),
        (101, 0),
        (True, 0),
        (10.0, 0),  # type: ignore[arg-type]
        (10, -1),
        (10, False),
        (10, 1.5),  # type: ignore[arg-type]
    ],
)
def test_list_catalog_documents_invalid_pagination(limit: int, offset: int) -> None:
    conn = _StubConn([])
    service = PolymerKBService(conn=conn)
    with pytest.raises(ValueError):
        service.list_catalog_documents(limit=limit, offset=offset)
    assert conn.calls == []


def test_list_catalog_grades_scope_isolation_filters_escaping_and_pagination() -> None:
    conn = _StubConn(
        [
            [{"total": 4}],
            [
                {
                    "grade_id": "g-70g33l",
                    "canonical_grade": "Zytel 70G33L",
                    "polymer_family": "PA66",
                    "manufacturer": "DuPont",
                    "base_grade_code": "70G33L",
                    "color_variant_code": "NC010",
                    "document_count": 2,
                    "searchable_property_count": 15,
                }
            ],
        ]
    )
    service = PolymerKBService(conn=conn)

    result = service.list_catalog_grades(
        caller_scope_filter="public",
        polymer_family="PA66",
        manufacturer="  DuPont ",
        q="70G_33%",
        limit=10,
        offset=2,
    )

    assert isinstance(result, CatalogGradesResponse)
    assert result.scope_tag == "public"
    assert result.total == 4
    assert result.limit == 10
    assert result.offset == 2
    assert result.items == [
        CatalogGradeItem(
            grade_id="g-70g33l",
            canonical_grade="Zytel 70G33L",
            polymer_family="PA66",
            manufacturer="DuPont",
            base_grade_code="70G33L",
            color_variant_code="NC010",
            document_count=2,
            searchable_property_count=15,
        )
    ]

    assert len(conn.calls) == 2
    count_sql, count_params = conn.calls[0]
    items_sql, items_params = conn.calls[1]

    for sql in (count_sql, items_sql):
        assert "FROM material_properties mp" in sql
        assert "JOIN raw_documents rd ON mp.doc_id = rd.doc_id" in sql
        assert "WHERE rd.scope_tag = %(scope)s" in sql
        assert "UPPER(mg.polymer_family) = UPPER(%(polymer_family)s)" in sql
        assert r"mg.manufacturer ILIKE %(manufacturer_pattern)s ESCAPE '\'" in sql
        assert r"mg.canonical_grade ILIKE %(q_pattern)s ESCAPE '\'" in sql
        assert r"mg.grade_id ILIKE %(q_pattern)s ESCAPE '\'" in sql
        assert r"mg.manufacturer ILIKE %(q_pattern)s ESCAPE '\'" in sql
        assert r"mg.base_grade_code ILIKE %(q_pattern)s ESCAPE '\'" in sql

    assert "FROM v_searchable_properties" in items_sql
    assert "WHERE scope_tag = %(scope)s" in items_sql
    assert "ORDER BY searchable_property_count DESC, mg.canonical_grade ASC, mg.grade_id ASC" in items_sql
    assert count_params == {
        "scope": "public",
        "polymer_family": "PA66",
        "manufacturer_pattern": "%DuPont%",
        "q_pattern": r"%70G\_33\%%",
    }
    assert items_params == {**count_params, "limit": 10, "offset": 2}


def test_list_catalog_grades_no_optional_filters() -> None:
    conn = _StubConn([[{"total": 0}], []])
    service = PolymerKBService(conn=conn)

    result = service.list_catalog_grades(caller_scope_filter="project:beta")

    assert result.scope_tag == "project:beta"
    assert result.total == 0
    assert result.items == []
    count_sql, count_params = conn.calls[0]
    items_sql, items_params = conn.calls[1]
    assert "UPPER(mg.polymer_family)" not in count_sql
    assert "manufacturer_pattern" not in count_sql
    assert "ILIKE" not in count_sql
    assert "rd.scope_tag = %(scope)s" in count_sql
    assert "rd.scope_tag = %(scope)s" in items_sql
    assert count_params == {"scope": "project:beta"}
    assert items_params == {"scope": "project:beta", "limit": 20, "offset": 0}


@pytest.mark.parametrize(
    ("limit", "offset"),
    [
        (0, 0),
        (-5, 0),
        (101, 0),
        (False, 0),
        (5.5, 0),  # type: ignore[arg-type]
        (10, -1),
        (10, True),
        (10, "0"),  # type: ignore[arg-type]
    ],
)
def test_list_catalog_grades_invalid_pagination(limit: int, offset: int) -> None:
    conn = _StubConn([])
    service = PolymerKBService(conn=conn)
    with pytest.raises(ValueError):
        service.list_catalog_grades(limit=limit, offset=offset)
    assert conn.calls == []


def test_list_catalog_grades_manufacturer_substring_and_wildcard_escaping() -> None:
    conn = _StubConn(
        [
            [{"total": 1}],
            [
                {
                    "grade_id": "g-basf-1",
                    "canonical_grade": "Ultramid A3WG6",
                    "polymer_family": "PA66",
                    "manufacturer": "BASF-Bench",
                    "base_grade_code": "A3WG6",
                    "color_variant_code": None,
                    "document_count": 1,
                    "searchable_property_count": 8,
                }
            ],
            [{"total": 0}],
            [],
        ]
    )
    service = PolymerKBService(conn=conn)

    sub = service.list_catalog_grades(
        caller_scope_filter="project:alpha",
        manufacturer="  BASF ",
    )
    assert sub.total == 1
    assert sub.items[0].manufacturer == "BASF-Bench"
    for sql, params in conn.calls[:2]:
        assert "WHERE rd.scope_tag = %(scope)s" in sql
        assert r"mg.manufacturer ILIKE %(manufacturer_pattern)s ESCAPE '\'" in sql
        assert params["scope"] == "project:alpha"
        assert params["manufacturer_pattern"] == "%BASF%"

    escaped = service.list_catalog_grades(
        caller_scope_filter="public",
        manufacturer=r"50%_a\b",
    )
    assert escaped.total == 0
    for sql, params in conn.calls[2:]:
        assert "WHERE rd.scope_tag = %(scope)s" in sql
        assert r"mg.manufacturer ILIKE %(manufacturer_pattern)s ESCAPE '\'" in sql
        assert params["scope"] == "public"
        assert params["manufacturer_pattern"] == r"%50\%\_a\\b%"


def test_catalog_rejects_oversized_offset_nul_bytes_and_long_filters() -> None:
    conn = _StubConn([])
    service = PolymerKBService(conn=conn)

    with pytest.raises(ValueError, match="offset"):
        service.list_catalog_documents(offset=1_000_001)
    with pytest.raises(ValueError, match="offset"):
        service.list_catalog_grades(offset=99_999_999_999_999_999_999)
    with pytest.raises(ValueError, match="NUL"):
        service.list_catalog_documents(q="abc\x00def")
    with pytest.raises(ValueError, match="NUL"):
        service.list_catalog_grades(manufacturer="DuPont\x00Inc")
    with pytest.raises(ValueError, match="maximum length"):
        service.list_catalog_documents(q="x" * 257)
    with pytest.raises(ValueError, match="maximum length"):
        service.list_catalog_grades(polymer_family="P" * 101)
    with pytest.raises(ValueError, match="NUL"):
        service.get_catalog_overview(caller_scope_filter="abc\x00def")
    with pytest.raises(ValueError, match="maximum length"):
        service.get_catalog_overview(caller_scope_filter="s" * 101)
    assert conn.calls == []


def test_list_catalog_grades_has_manufacturer_filter() -> None:
    conn = _StubConn(
        [
            [{"total": 1}],
            [
                {
                    "grade_id": "g-comm-1",
                    "canonical_grade": "Ultramid A3EG6",
                    "polymer_family": "PA66",
                    "manufacturer": "BASF-Bench",
                    "base_grade_code": "A3EG6",
                    "color_variant_code": None,
                    "document_count": 1,
                    "searchable_property_count": 6,
                }
            ],
            [{"total": 1}],
            [
                {
                    "grade_id": "g-lab-1",
                    "canonical_grade": "EP/10TEOPP",
                    "polymer_family": "EPOXY",
                    "manufacturer": None,
                    "base_grade_code": None,
                    "color_variant_code": None,
                    "document_count": 1,
                    "searchable_property_count": 1,
                }
            ],
        ]
    )
    service = PolymerKBService(conn=conn)

    comm = service.list_catalog_grades(caller_scope_filter="public", has_manufacturer=True)
    assert comm.total == 1
    assert comm.items[0].manufacturer == "BASF-Bench"
    for sql, _params in conn.calls[:2]:
        assert "mg.manufacturer IS NOT NULL AND BTRIM(mg.manufacturer) <> ''" in sql

    lab = service.list_catalog_grades(caller_scope_filter="public", has_manufacturer=False)
    assert lab.total == 1
    assert lab.items[0].manufacturer is None
    for sql, _params in conn.calls[2:]:
        assert "(mg.manufacturer IS NULL OR BTRIM(mg.manufacturer) = '')" in sql
