"""W9-04: purified exact_tokens, per-channel Milvus/PG search, and scoped pg_trgm lookup."""

from __future__ import annotations

import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Self
from unittest.mock import MagicMock

import psycopg
import pytest

from polymer_kb.config import get_settings
from polymer_kb.db.trgm_search import fuzzy_search_grades_trgm
from polymer_kb.domain.identity import (
    extract_exact_tokens,
    extract_grade_model_tokens,
    extract_search_exact_tokens,
)
from polymer_kb.ingestion.grade_resolver import (
    DocumentGradeContext,
    GradeStore,
    resolve_or_create_grade_id,
)
from polymer_kb.sync.filter_builder import RetrievalFilter
from polymer_kb.sync.milvus_store import (
    CHANNEL_BM25,
    CHANNEL_DENSE,
    CHANNEL_EXACT,
    DENSE_DIM,
    MilvusIndexStore,
    _escape_text_match,
)
from polymer_kb.sync.pg_fallback import PgLocalFallbackStore
from polymer_kb.sync.property_card import ChunkDocument, build_parsed_chunk

_STRESS_DSN = "postgresql://polymer:polymer_local_dev@127.0.0.1:5432/polymer_kb_stress100"
_TEMP_COLLECTION = "w904_test_chunks"
_FROZEN_COLLECTION = "polymer_knowledge_chunks"


def _unit_vec(seed: int = 0) -> list[float]:
    vec = [0.0] * DENSE_DIM
    vec[seed % DENSE_DIM] = 1.0
    vec[(seed + 1) % DENSE_DIM] = 0.25
    norm = math.sqrt(sum(v * v for v in vec))
    return [v / norm for v in vec]


def _make_chunk(
    chunk_id: str,
    text: str,
    *,
    scope_tag: str = "public",
    seed: int = 0,
    exact_override: str | None = None,
) -> ChunkDocument:
    tokens = (
        exact_override
        if exact_override is not None
        else " ".join(extract_exact_tokens(text))
    )
    return ChunkDocument(
        chunk_id=chunk_id,
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_id=f"w904-doc-{chunk_id}",
        block_id=chunk_id,
        doc_type="PAPER",
        polymer_family="PA66",
        canonical_grade="",
        page_no=1,
        bbox_json="[]",
        trust_level="raw_fact",
        is_searchable=True,
        scope_tag=scope_tag,
        header_context="W9-04 header",
        body_text=text,
        footnote_text="",
        searchable_text=text,
        exact_tokens=tokens,
        dense_vector=_unit_vec(seed),
    )


def _milvus_raw_hit(chunk: ChunkDocument, score: float) -> list[list[dict[str, Any]]]:
    return [
        [
            {
                "id": chunk.chunk_id,
                "distance": score,
                "entity": {
                    "chunk_id": chunk.chunk_id,
                    "chunk_kind": chunk.chunk_kind,
                    "block_type": chunk.block_type,
                    "doc_id": chunk.doc_id,
                    "block_id": chunk.block_id,
                    "doc_type": chunk.doc_type,
                    "polymer_family": chunk.polymer_family,
                    "canonical_grade": chunk.canonical_grade,
                    "page_no": chunk.page_no,
                    "bbox_json": chunk.bbox_json,
                    "trust_level": chunk.trust_level,
                    "is_searchable": chunk.is_searchable,
                    "scope_tag": chunk.scope_tag,
                    "header_context": chunk.header_context,
                    "body_text": chunk.body_text,
                    "footnote_text": chunk.footnote_text,
                    "searchable_text": chunk.searchable_text,
                    "exact_tokens": chunk.exact_tokens,
                },
            }
        ]
    ]


# ---------------------------------------------------------------------------
# 1. extract_exact_tokens (P0-3 fixes + PRD §6.1 contracts)
# ---------------------------------------------------------------------------


def test_extract_exact_tokens_preserves_prd_contracts() -> None:
    assert extract_exact_tokens("Zytel® 70G33L NC010 PA66 V-0 ISO 527") == [
        "70G33L",
        "NC010",
        "PA66",
        "V-0",
        "ISO",
        "527",
    ]
    assert extract_exact_tokens("Zytel 70G33L") == ["70G33L"]
    assert "70G33" not in extract_exact_tokens("Zytel 70G33L")
    assert extract_exact_tokens("70G33L V0 iso 527") == ["70G33L", "V-0", "ISO", "527"]
    assert extract_exact_tokens("70G30HSL") == ["70G30HSL"]
    assert extract_exact_tokens("70G33") == ["70G33"]

    tokens = extract_exact_tokens(
        "see Zytel 70G33L",
        {"Zytel 70G33L": ["NC010", "Zytel"]},
    )
    assert "70G33L" in tokens
    assert "NC010" in tokens
    assert "ZYTEL" in tokens
    assert "70G33" not in tokens


def test_extract_exact_tokens_eliminates_standalone_numeric_pollution() -> None:
    assert extract_search_exact_tokens("Published in 2024 at 23 C on page 145") == []
    assert extract_search_exact_tokens("2021 2024 120 23 1000") == []
    assert extract_search_exact_tokens("2024-05-12 50-50 100/200 23.5") == []
    assert extract_search_exact_tokens("ISO, 2024") == ["ISO"]
    assert extract_search_exact_tokens("ISO 527, 2024") == ["ISO", "527"]

    # Numbers immediately after standard bodies ARE emitted.
    assert extract_search_exact_tokens("ISO 527") == ["ISO", "527"]
    assert extract_search_exact_tokens("ISO 527-2/1A") == ["ISO", "527", "1A"]
    assert extract_search_exact_tokens("ISO527") == ["ISO", "527"]
    assert extract_search_exact_tokens("ASTM D638") == ["ASTM", "D638"]
    assert extract_search_exact_tokens("ASTMD638") == ["ASTM", "D638"]
    assert extract_search_exact_tokens("ASTM D 638") == ["ASTM", "D638"]
    assert extract_search_exact_tokens("GB/T 1040") == ["GB/T", "1040"]
    assert extract_search_exact_tokens("GB/T1040") == ["GB/T", "1040"]
    assert extract_search_exact_tokens("GB/T1040-2018") == ["GB/T", "1040"]
    assert extract_search_exact_tokens("GB 2408") == ["GB", "2408"]
    assert extract_search_exact_tokens("IEC 60112") == ["IEC", "60112"]
    assert extract_search_exact_tokens("DIN 53455") == ["DIN", "53455"]
    assert extract_search_exact_tokens("EN 100") == ["EN", "100"]
    assert extract_search_exact_tokens("JIS K7161") == ["JIS", "K7161"]
    assert extract_search_exact_tokens("UL94 V-0") == ["UL", "94", "V-0"]
    assert extract_search_exact_tokens("UL-94-V0") == ["UL", "94", "V-0"]


def test_extract_exact_tokens_chemical_boundaries_and_hb_safety() -> None:
    mah_tokens = extract_exact_tokens("Hb-Si@MAH")
    assert "HB" not in mah_tokens
    assert "HB-SI@MAH" in mah_tokens

    sample_tokens = extract_exact_tokens("sample m_MC1 tested")
    assert "M_MC1" in sample_tokens
    assert "HB" not in sample_tokens

    hb_hyphen = extract_exact_tokens("HB-100")
    assert hb_hyphen == ["HB-100"]
    assert "HB" not in hb_hyphen
    assert "100" not in hb_hyphen

    hb_slash = extract_exact_tokens("HB/50")
    assert hb_slash == ["HB/50"]
    assert "HB" not in hb_slash

    assert "HB" not in extract_exact_tokens("HB_test")
    assert "HB" in extract_exact_tokens("UL94 HB")
    assert "HB" in extract_exact_tokens("rating: HB")
    assert extract_exact_tokens("contact author@univ.edu for data") == []


def test_extract_exact_tokens_scientific_acronym_whitelist() -> None:
    text = (
        "Tg = 143 C, HDT = 235 C, Vicat, LOI = 32%, pHRR, THR, CTI, MFR, MVR, "
        "CTE, DSC, TGA, DMA, FTIR, XRD, SEM, TEM, XPS, PEEK, PEKK, PVDF, PTFE, "
        "PSU, PPSU, PES, PEI, PPS, PBI, LCP, PBAT, PBS, PLA, ABS, SAN, POM, PBT, "
        "PET, PMMA, PPO, PPE, EPDM, PDMS, PTMG, DOPO, MWCNT, MWCNTs, SWCNT, "
        "SWCNTs, CNT, CNTs, ADP, MCA, APP, POSS, BDP, RDP, IFR, MAH, GMA, EGMA, "
        "POE, SEBS, UHMWPE, HDPE, LDPE, LLDPE, CFRP, GFRP, IFSS, ILSS, Tm, Tc"
    )
    tokens = set(extract_search_exact_tokens(text))
    expected = {
        "TG", "TM", "TC", "HDT", "VICAT", "LOI", "PHRR", "THR", "CTI",
        "MFR", "MVR", "CTE", "DSC", "TGA", "DMA", "FTIR", "XRD", "SEM",
        "TEM", "XPS", "PEEK", "PEKK", "PVDF", "PTFE", "PSU", "PPSU", "PES",
        "PEI", "PPS", "PBI", "LCP", "PBAT", "PBS", "PLA", "ABS", "SAN",
        "POM", "PBT", "PET", "PMMA", "PPO", "PPE", "EPDM", "PDMS", "PTMG",
        "DOPO", "MWCNT", "MWCNTS", "SWCNT", "SWCNTS", "CNT", "CNTS",
        "ADP", "MCA", "APP", "POSS", "BDP", "RDP", "IFR", "MAH", "GMA",
        "EGMA", "POE", "SEBS", "UHMWPE", "HDPE", "LDPE", "LLDPE",
        "CFRP", "GFRP", "IFSS", "ILSS",
    }
    assert expected.issubset(tokens)
    for noise in ("143", "235", "32"):
        assert noise not in tokens


def test_default_extract_exact_tokens_matches_search_symmetry() -> None:
    assert extract_exact_tokens("Published in 2024 at 23 C on page 145") == []
    assert extract_exact_tokens("HDT Tg PEEK ADP/EP") == ["HDT", "TG", "PEEK", "ADP"]
    assert extract_exact_tokens("PA66-GF30") == ["PA66-GF30", "PA66", "GF30"]
    assert extract_exact_tokens("ASTM D 638") == ["ASTM", "D638"]
    assert extract_exact_tokens("GB/T1040-2018") == ["GB/T", "1040"]
    assert extract_exact_tokens("100-MPA 50-GPA 30-WT 2024-PA66") == []
    sample = "PA66-GF30 has Tg = 143 C, HDT = 235 C, PEEK blend PLA/PBAT published in 2024."
    assert extract_exact_tokens(sample) == extract_search_exact_tokens(sample)


def test_grade_model_tokens_and_resolver_immunity() -> None:
    assert extract_grade_model_tokens("HDT") == []
    assert extract_grade_model_tokens("Tg") == []
    assert extract_grade_model_tokens("PEEK") == []
    assert extract_grade_model_tokens("ADP/EP") == []
    assert extract_grade_model_tokens("DSC TGA SEM") == []
    assert extract_grade_model_tokens("PI2542-MSCA1-GF") == ["PI2542-MSCA1-GF"]
    assert extract_grade_model_tokens("PA66-GF30") == ["PA66-GF30"]
    assert extract_grade_model_tokens("ASTM D 638") == ["ASTM", "D638"]
    assert extract_grade_model_tokens("ASTM D 638-14") == ["ASTM", "D638"]
    assert extract_grade_model_tokens("100-MPA 50-GPA 30-WT 2024-PA66") == []
    assert extract_grade_model_tokens("GB/T1040-2018") == ["GB/T", "1040"]
    assert extract_grade_model_tokens("GB/T 1040-2018") == ["GB/T", "1040"]

    tds_ctx = DocumentGradeContext(
        polymer_family="PA66",
        is_single_grade_table=False,
        allow_sample_codes=False,
    )
    for bogus in ("HDT", "Tg", "PEEK", "DSC", "Vicat Temp", "Tg / DSC", "low-Tg", "PLA/PBAT", "ADP/EP"):
        res = resolve_or_create_grade_id(bogus, tds_ctx, GradeStore())
        assert res.resolved is False, f"{bogus!r} should not resolve as a TDS grade: {res}"

    for valid in ("PA66-GF30", "PI2542-MSCA1-GF"):
        res = resolve_or_create_grade_id(valid, tds_ctx, GradeStore())
        assert res.resolved is True
        assert res.canonical_grade == valid

    paper_ctx = DocumentGradeContext(
        doc_id="doc_w904",
        polymer_family="PI",
        is_single_grade_table=False,
        allow_sample_codes=True,
    )
    res_pi = resolve_or_create_grade_id("PI2542-MSCA1-GF", paper_ctx, GradeStore())
    assert res_pi.resolved is True
    assert res_pi.canonical_grade == "PI2542-MSCA1-GF"


def test_extract_exact_tokens_compound_expansion_without_prefix_truncation() -> None:
    assert extract_search_exact_tokens("PA66-GF30") == ["PA66-GF30", "PA66", "GF30"]
    assert extract_search_exact_tokens("PA66/GF30") == ["PA66/GF30", "PA66", "GF30"]
    assert extract_search_exact_tokens("PLA/PBAT") == ["PLA/PBAT", "PLA", "PBAT"]
    assert extract_search_exact_tokens("PA66/V-0") == ["PA66/V-0", "PA66", "V-0"]
    assert extract_search_exact_tokens("PA66-V0") == ["PA66-V0", "PA66", "V-0"]
    assert extract_search_exact_tokens("low-Tg polymer") == ["TG"]
    assert extract_search_exact_tokens("100-MPA 50-GPA 30-WT 2024-PA66") == []
    assert extract_search_exact_tokens("GB/T1040-2018") == ["GB/T", "1040"]
    assert extract_search_exact_tokens("ASTM D 638") == ["ASTM", "D638"]
    assert "70G33" not in extract_search_exact_tokens("70G33L-NC010")
    assert "70G33L" in extract_search_exact_tokens("70G33L-NC010")
    assert "NC010" in extract_search_exact_tokens("70G33L-NC010")
    assert "ADP" in extract_search_exact_tokens("ADP/EP flame retardant")
    assert "PEEK" in extract_search_exact_tokens("PEEK matrix")
    assert "DOPO" in extract_search_exact_tokens("DOPO modifier")
    assert "TG" in extract_search_exact_tokens("Tg = 143 C")


# ---------------------------------------------------------------------------
# 2. MilvusIndexStore.channel_search (mocked unit tests)
# ---------------------------------------------------------------------------


def _mock_milvus_store(
    search_side_effect: Any,
    *,
    search_consistency_level: str = "Bounded",
) -> tuple[MilvusIndexStore, MagicMock]:
    store = object.__new__(MilvusIndexStore)
    store.collection_name = "mock_collection"
    store.dense_dim = DENSE_DIM
    store._timeout = 10
    store._search_consistency_level = search_consistency_level
    store._ready = True
    import threading

    store._ready_lock = threading.RLock()
    store._scope_tag_max_length = 64
    client = MagicMock()
    client.search.side_effect = search_side_effect
    client.hybrid_search.return_value = [[]]
    store._client = client
    return store, client


def test_escape_text_match_escapes_quotes_and_backslashes() -> None:
    assert _escape_text_match("A'B\\C\r\nD\x00E") == "A\\'B\\\\C  DE"


def test_milvus_channel_search_returns_true_per_channel_hits_and_uses_bounded() -> None:
    c_dense = _make_chunk("c-dense", "semantic match", seed=1)
    c_bm25 = _make_chunk("c-bm25", "bm25 match", seed=2)
    c_exact = _make_chunk("c-exact", "exact 70G33L", seed=3)

    calls: list[dict[str, Any]] = []

    def _fake_search(**kwargs: Any) -> Any:
        calls.append(kwargs)
        field = kwargs["anns_field"]
        if field == "dense_vector":
            return _milvus_raw_hit(c_dense, 0.91)
        if field == "sparse_bm25":
            return _milvus_raw_hit(c_bm25, 12.4)
        if field == "sparse_exact":
            return _milvus_raw_hit(c_exact, 7.8)
        raise AssertionError(f"unexpected field {field}")

    store, _client = _mock_milvus_store(_fake_search)
    res = store.channel_search(
        "Zytel 70G33L tensile",
        query_vector=_unit_vec(1),
        dense_limit=15,
        bm25_limit=25,
        exact_limit=10,
    )
    assert set(res.keys()) == {CHANNEL_DENSE, CHANNEL_BM25, CHANNEL_EXACT}
    assert [(h.chunk_id, h.score, h.channels) for h in res[CHANNEL_DENSE]] == [
        ("c-dense", 0.91, (CHANNEL_DENSE,))
    ]
    assert [(h.chunk_id, h.score, h.channels) for h in res[CHANNEL_BM25]] == [
        ("c-bm25", 12.4, (CHANNEL_BM25,))
    ]
    assert [(h.chunk_id, h.score, h.channels) for h in res[CHANNEL_EXACT]] == [
        ("c-exact", 7.8, (CHANNEL_EXACT,))
    ]
    assert len(calls) == 3
    for call in calls:
        assert call["consistency_level"] == "Bounded"
    exact_call = next(c for c in calls if c["anns_field"] == "sparse_exact")
    assert "TEXT_MATCH(exact_tokens, '70G33L')" in exact_call["filter"]
    assert exact_call["limit"] == 10
    dense_call = next(c for c in calls if c["anns_field"] == "dense_vector")
    assert dense_call["limit"] == 15
    bm25_call = next(c for c in calls if c["anns_field"] == "sparse_bm25")
    assert bm25_call["limit"] == 25


def test_milvus_channel_search_falls_back_when_text_match_errors(caplog: Any) -> None:
    c_exact = _make_chunk("c-exact", "exact 70G33L", seed=3)
    seen_filters: list[str] = []

    def _fake_search(**kwargs: Any) -> Any:
        seen_filters.append(kwargs["filter"])
        if "TEXT_MATCH" in kwargs["filter"]:
            raise RuntimeError("mock text_match parse error")
        return _milvus_raw_hit(c_exact, 5.5)

    store, _client = _mock_milvus_store(_fake_search)
    with caplog.at_level("WARNING"):
        res = store.channel_search(
            "70G33L",
            use_dense=False,
            use_bm25=False,
            use_exact=True,
            consistency_level="Strong",
        )
    assert len(seen_filters) == 2
    assert "TEXT_MATCH" in seen_filters[0]
    assert "TEXT_MATCH" not in seen_filters[1]
    assert [(h.chunk_id, h.score, h.channels) for h in res[CHANNEL_EXACT]] == [
        ("c-exact", 5.5, (CHANNEL_EXACT,))
    ]
    assert any("TEXT_MATCH" in rec.message for rec in caplog.records)


@pytest.mark.parametrize(
    "exc",
    [
        TimeoutError("request timed out"),
        ConnectionError("connection refused"),
        RuntimeError("deadline exceeded"),
    ],
)
def test_milvus_channel_search_does_not_retry_text_match_on_transient_errors(
    exc: BaseException,
) -> None:
    calls = 0

    def _failing_search(**kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        raise exc

    store, _client = _mock_milvus_store(_failing_search)
    with pytest.raises(type(exc)):
        store.channel_search(
            "70G33L",
            use_dense=False,
            use_bm25=False,
            use_exact=True,
        )
    assert calls == 1


def test_milvus_hybrid_search_defaults_to_strong_consistency() -> None:
    c_exact = _make_chunk("c-exact", "70G33L", seed=3)
    seen: list[str] = []

    def _fake_search(**kwargs: Any) -> Any:
        seen.append(kwargs["consistency_level"])
        return _milvus_raw_hit(c_exact, 3.2)

    store, _client = _mock_milvus_store(_fake_search)
    hits = store.hybrid_search("70G33L", use_dense=False, use_bm25=False, use_exact=True)
    assert hits and hits[0].chunk_id == "c-exact"
    assert seen == ["Strong"]


# ---------------------------------------------------------------------------
# 3. PgLocalFallbackStore.channel_search (mocked connection)
# ---------------------------------------------------------------------------


def test_pg_fallback_channel_search_returns_true_single_channel_hits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    c1 = _make_chunk("pg-1", "Zytel 70G33L tensile strength 185 MPa", seed=1)
    c2 = _make_chunk("pg-2", "Zytel 70G33 impact modifier", seed=2)

    def _to_row(c: ChunkDocument) -> tuple[Any, ...]:
        return (
            c.chunk_id,
            c.chunk_kind,
            c.block_type,
            c.doc_id,
            c.block_id,
            c.doc_type,
            c.polymer_family,
            c.canonical_grade,
            c.page_no,
            c.bbox_json,
            c.trust_level,
            c.is_searchable,
            c.scope_tag,
            c.header_context,
            c.body_text,
            c.footnote_text,
            c.searchable_text,
            c.exact_tokens,
            list(c.dense_vector or []),
        )

    class _FakeCursor:
        def fetchall(self) -> list[tuple[Any, ...]]:
            return [_to_row(c1), _to_row(c2)]

    class _FakeConn:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def execute(self, sql: str, params: Any = None) -> _FakeCursor:
            return _FakeCursor()

        def commit(self) -> None:
            return None

    monkeypatch.setattr("polymer_kb.sync.pg_fallback.connect", lambda _url: _FakeConn())
    store = PgLocalFallbackStore("postgresql://fake/db")
    res = store.channel_search(
        "70G33L tensile",
        query_vector=_unit_vec(1),
        dense_limit=2,
        bm25_limit=2,
        exact_limit=2,
    )
    assert set(res.keys()) == {CHANNEL_DENSE, CHANNEL_BM25, CHANNEL_EXACT}
    assert all(h.channels == (CHANNEL_DENSE,) for h in res[CHANNEL_DENSE])
    assert all(h.channels == (CHANNEL_BM25,) for h in res[CHANNEL_BM25])
    assert all(h.channels == (CHANNEL_EXACT,) for h in res[CHANNEL_EXACT])
    assert res[CHANNEL_DENSE][0].chunk_id == "pg-1"
    assert res[CHANNEL_DENSE][0].score == pytest.approx(1.0, rel=1e-5)
    assert [h.chunk_id for h in res[CHANNEL_EXACT]] == ["pg-1"]
    assert res[CHANNEL_BM25][0].chunk_id == "pg-1"


# ---------------------------------------------------------------------------
# 4. Live Milvus channel_search on temporary collection (never frozen coll!)
# ---------------------------------------------------------------------------


@pytest.fixture()
def temp_milvus_store() -> Iterator[MilvusIndexStore]:
    assert _TEMP_COLLECTION != _FROZEN_COLLECTION
    settings = get_settings()
    store = MilvusIndexStore(settings.milvus_uri, collection_name=_TEMP_COLLECTION)
    if store.client.has_collection(_TEMP_COLLECTION):
        store.client.drop_collection(_TEMP_COLLECTION)
    store.ensure_ready(force=True)
    try:
        yield store
    finally:
        if store.client.has_collection(_TEMP_COLLECTION):
            store.client.drop_collection(_TEMP_COLLECTION)
        store.close()


def test_live_milvus_channel_search_text_match_and_isolation(
    temp_milvus_store: MilvusIndexStore,
) -> None:
    chunks = [
        _make_chunk("w904-long", "DuPont Zytel 70G33L PA66 tensile strength ISO 527", seed=1),
        _make_chunk("w904-short", "DuPont Zytel 70G33 PA66 tensile strength ISO 527", seed=2),
        _make_chunk("w904-priv", "Secret Zytel 70G33L PA66", scope_tag="project:w904", seed=1),
    ]
    temp_milvus_store.upsert_chunks(chunks)
    temp_milvus_store.flush()

    res = temp_milvus_store.channel_search(
        "70G33L",
        query_vector=_unit_vec(1),
        retrieval_filter=RetrievalFilter(caller_scope_filter="public"),
        dense_limit=5,
        bm25_limit=5,
        exact_limit=5,
        consistency_level="Strong",
    )
    assert all(h.channels == (CHANNEL_DENSE,) for h in res[CHANNEL_DENSE])
    assert all(h.channels == (CHANNEL_BM25,) for h in res[CHANNEL_BM25])
    assert all(h.channels == (CHANNEL_EXACT,) for h in res[CHANNEL_EXACT])

    exact_ids = [h.chunk_id for h in res[CHANNEL_EXACT]]
    assert "w904-long" in exact_ids
    assert "w904-short" not in exact_ids
    assert "w904-priv" not in exact_ids

    dense_ids = [h.chunk_id for h in res[CHANNEL_DENSE]]
    assert dense_ids[0] == "w904-long"
    assert "w904-priv" not in dense_ids


def test_live_milvus_build_parsed_chunk_and_channel_search_symmetry(
    temp_milvus_store: MilvusIndexStore,
) -> None:
    from dataclasses import replace

    text = "PA66-GF30 has Tg = 143 C, HDT = 235 C, PEEK blend PLA/PBAT published in 2024."
    chunk = build_parsed_chunk(
        {
            "block_id": "w904-sym-1",
            "block_type": "text",
            "page_no": 1,
            "content_text": text,
            "bbox": [],
        },
        {
            "doc_id": "w904-sym-doc",
            "doc_type": "PAPER",
            "polymer_family": "PA66",
            "scope_tag": "public",
        },
    )
    toks = set(chunk.exact_tokens.split())
    assert {
        "PA66-GF30",
        "PA66",
        "GF30",
        "TG",
        "HDT",
        "PEEK",
        "PLA/PBAT",
        "PLA",
        "PBAT",
    }.issubset(toks)
    for noise in ("143", "235", "2024"):
        assert noise not in toks

    temp_milvus_store.upsert_chunks([replace(chunk, dense_vector=_unit_vec(7))])
    temp_milvus_store.flush()
    for q in ("Tg", "PEEK", "GF30", "PLA/PBAT"):
        res = temp_milvus_store.channel_search(
            q,
            use_dense=False,
            use_bm25=False,
            use_exact=True,
            consistency_level="Strong",
        )
        assert "w904-sym-1" in [h.chunk_id for h in res[CHANNEL_EXACT]], f"missed {q!r}"


# ---------------------------------------------------------------------------
# 5. sql/005 & fuzzy_search_grades_trgm (live on polymer_kb_stress100 + fallback)
# ---------------------------------------------------------------------------


def test_sql_005_is_present_and_idempotent_on_stress100() -> None:
    sql_path = Path(__file__).resolve().parents[1] / "sql" / "005_pg_trgm_and_search_indexes.sql"
    assert sql_path.is_file()
    sql = sql_path.read_text(encoding="utf-8")
    with psycopg.connect(_STRESS_DSN) as conn:
        conn.execute(sql)
        conn.commit()
        ext = conn.execute(
            "SELECT extname FROM pg_extension WHERE extname = 'pg_trgm'"
        ).fetchone()
        assert ext is not None and ext[0] == "pg_trgm"
        idxs = {
            row[0]
            for row in conn.execute(
                "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
            ).fetchall()
        }
        assert {
            "idx_material_grades_canonical_trgm",
            "idx_entity_aliases_text_trgm",
            "idx_material_properties_grade_doc",
        }.issubset(idxs)


def test_fuzzy_search_grades_trgm_live_scoping_and_aliases() -> None:
    with psycopg.connect(_STRESS_DSN) as conn:
        try:
            # Insert isolated test rows inside a transaction that will ALWAYS roll back.
            conn.execute(
                """
                INSERT INTO raw_documents (
                    doc_id, sha256, revision_group_key, doc_revision,
                    doc_type, polymer_family, scope_tag
                ) VALUES
                    ('w904_pub_doc', repeat('a', 64), 'w904_pub', 'v1', 'TDS', 'PA66', 'public'),
                    ('w904_prv_doc', repeat('b', 64), 'w904_prv', 'v1', 'TDS', 'PA66', 'project:w904_secret')
                """
            )
            conn.execute(
                """
                INSERT INTO parsed_blocks (
                    block_id, doc_id, parser_run_id, page_no,
                    reading_order_idx, block_type, content_hash
                ) VALUES
                    ('w904_pub_blk', 'w904_pub_doc', 'r1', 1, 0, 'text', repeat('c', 64)),
                    ('w904_prv_blk', 'w904_prv_doc', 'r1', 1, 0, 'text', repeat('d', 64))
                """
            )
            conn.execute(
                """
                INSERT INTO material_grades (
                    grade_id, canonical_grade, polymer_family, manufacturer
                ) VALUES
                    ('w904_g_pub', 'W904Zytel 70G33L', 'PA66', 'DuPont'),
                    ('w904_g_prv', 'W904Zytel 70G33L-Secret', 'PA66', 'DuPont')
                """
            )
            conn.execute(
                """
                INSERT INTO entity_aliases (
                    grade_id, alias_text, alias_normalized, approved
                ) VALUES
                    ('w904_g_pub', 'W904Zytel70G33-Approved', 'w904zytel70g33-approved', TRUE),
                    ('w904_g_pub', 'W904HiddenUnapproved', 'w904hiddenunapproved', FALSE)
                """
            )
            conn.execute(
                """
                INSERT INTO material_properties (
                    prop_id, doc_id, block_id, grade_id,
                    property_category, property_name_std, value_role,
                    value_relation, si_lower, si_upper, trust_level, review_status
                ) VALUES
                    ('w904_p_pub', 'w904_pub_doc', 'w904_pub_blk', 'w904_g_pub',
                     'mechanical', 'tensile_strength', 'typical',
                     'exact', 185.0, 185.0, 'model_extracted', 'auto_approved'),
                    ('w904_p_prv', 'w904_prv_doc', 'w904_prv_blk', 'w904_g_prv',
                     'mechanical', 'tensile_strength', 'typical',
                     'exact', 195.0, 195.0, 'model_extracted', 'auto_approved')
                """
            )

            pub_hits = fuzzy_search_grades_trgm(
                conn, "W904Zytl 70G33L", scope_tag="public", polymer_family="pa66",
                manufacturer="dupont", limit=10, min_similarity=0.25,
            )
            pub_ids = {h["grade_id"] for h in pub_hits}
            assert "w904_g_pub" in pub_ids
            assert "w904_g_prv" not in pub_ids

            prv_hits = fuzzy_search_grades_trgm(
                conn, "W904Zytl 70G33L-Secret", scope_tag="project:w904_secret",
                limit=10, min_similarity=0.25,
            )
            assert any(h["grade_id"] == "w904_g_prv" for h in prv_hits)

            alias_hits = fuzzy_search_grades_trgm(
                conn, "W904Zytel70G33-Appro", scope_tag="public",
                limit=10, min_similarity=0.3,
            )
            assert any(
                h["grade_id"] == "w904_g_pub" and h["match_source"] == "alias"
                for h in alias_hits
            )

            unapproved_hits = fuzzy_search_grades_trgm(
                conn, "W904HiddenUnapproved", scope_tag="public",
                limit=10, min_similarity=0.5,
            )
            assert not any(h["grade_id"] == "w904_g_pub" for h in unapproved_hits)
        finally:
            conn.rollback()


def test_fuzzy_search_grades_trgm_python_fallback_when_extension_absent() -> None:
    class _FakeRes:
        def __init__(self, row: Any = None, rows: list[Any] | None = None) -> None:
            self._row = row
            self._rows = rows or []

        def fetchone(self) -> Any:
            return self._row

        def fetchall(self) -> list[Any]:
            return self._rows

    class _FakeConn:
        def execute(self, sql: str, params: Any = None) -> _FakeRes:
            if "to_regclass('experiment_runs')" in sql:
                return _FakeRes(row=(True,))
            if "pg_extension" in sql:
                return _FakeRes(row=(False,))
            return _FakeRes(
                rows=[
                    ("g1", "Zytel 70G33L", "PA66", "DuPont", "Zytel 70G33 Alias"),
                    ("g2", "Lexan 940", "PC", "SABIC", None),
                ]
            )

    hits = fuzzy_search_grades_trgm(_FakeConn(), "Zytel 70G33", min_similarity=0.3)
    assert hits
    assert hits[0]["grade_id"] == "g1"
    assert hits[0]["similarity"] >= 0.3
