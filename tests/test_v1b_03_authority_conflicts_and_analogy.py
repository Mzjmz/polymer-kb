"""Stage B Slice B3 tests: property_disjunction executor, authority tiering,
opt-in conflict alternatives, Mode A post-abstention taxonomy suggestions,
Mode B/MCP explicit analogy expansion, answer cache isolation, and API/MCP invariants.
"""

from __future__ import annotations

import asyncio
import inspect
from contextlib import nullcontext
from typing import Any, Self

from polymer_kb.api.app import create_app
from polymer_kb.api.schemas import (
    AnswerRequest,
    LiteratureSearchRequest,
    RoutedQueryRequest,
)
from polymer_kb.api.service import (
    _ANSWER_CACHE_RETRIEVAL_VERSION,
    PolymerKBService,
    _answer_cache_key,
)
from polymer_kb.mcp.server import create_mcp_server
from polymer_kb.query.models import (
    GatedQueryResult,
    MultiPropertyFilterQuery,
    PropertyPredicate,
)
from polymer_kb.query.pg_gate import execute_pg_gate
from polymer_kb.query.retriever import (
    HybridRetriever,
    LiteratureSearchResult,
    QueryResponse,
    RetrievalConfig,
)
from polymer_kb.query.router import RouteDecision
from polymer_kb.query.sql_builder import (
    build_multi_property_query,
    is_safe_property_disjunction,
)
from polymer_kb.sync.milvus_store import SearchHit

# ---------------------------------------------------------------------------
# Fake DB connection helpers
# ---------------------------------------------------------------------------


def _make_view_row(
    *,
    prop_id: str,
    doc_id: str,
    grade_id: str,
    canonical_grade: str,
    property_name_std: str,
    si_value: float = 100.0,
    trust_level: str = "model_extracted",
    review_status: str = "auto_approved",
    scope_tag: str = "public",
    predicate_idx: int = 0,
    block_id: str | None = None,
    polymer_family: str = "POM",
    manufacturer: str = "Celanese",
    doc_type: str | None = None,
    condition_state: str = "dry",
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "prop_id": prop_id,
        "doc_id": doc_id,
        "doc_revision": "r1",
        "block_id": block_id or f"blk_{prop_id}",
        "grade_id": grade_id,
        "canonical_grade": canonical_grade,
        "polymer_family": polymer_family,
        "manufacturer": manufacturer,
        "property_category": "mechanical",
        "property_name_std": property_name_std,
        "property_name_raw": property_name_std,
        "value_role": "typical",
        "raw_value_str": str(si_value),
        "raw_unit": "MPa",
        "value_relation": "exact",
        "si_lower": si_value,
        "si_lower_inclusive": True,
        "si_upper": si_value,
        "si_upper_inclusive": True,
        "is_approximate": False,
        "si_unit": "MPa",
        "enum_value_std": None,
        "trust_level": trust_level,
        "review_status": review_status,
        "scope_tag": scope_tag,
        "test_standard_raw": "ISO 527",
        "test_standard_family": "ISO",
        "specimen_code": None,
        "condition_state": condition_state,
        "condition_temp_c": 23.0,
        "condition_humidity_pct": None,
        "condition_load_mpa": None,
        "condition_thickness_mm": None,
        "condition_frequency_hz": None,
        "condition_extra_json": {},
        "evidence_quote": f"{property_name_std}={si_value}",
        "evidence_page": 1,
        "evidence_bbox": None,
        "source_row_idx": 0,
        "source_col_idx": 1,
        "bound_col_header": "Value",
        "bound_footnote_markers": [],
        "match_certainty": "strict_guaranteed",
        "predicate_idx": predicate_idx,
    }
    if doc_type is not None:
        row["doc_type"] = doc_type
    return row


class _FakeCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self._conn = conn
        self._rows: list[dict[str, Any]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        self._conn.executed.append((sql, dict(params or {})))
        self._rows = self._conn.dispatch(sql, params or {})

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None


class _FakeConn:
    def __init__(
        self,
        *,
        gate_rows: list[dict[str, Any]] | None = None,
        doc_types: dict[str, str] | None = None,
        conflict_rows: list[dict[str, Any]] | None = None,
    ) -> None:
        self.gate_rows = list(gate_rows or [])
        self.doc_types = dict(doc_types or {})
        self.conflict_rows = list(conflict_rows or [])
        self.executed: list[tuple[str, dict[str, Any]]] = []
        self.autocommit = True

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> _FakeCursor:
        cur = _FakeCursor(self)
        cur.execute(sql, params)
        return cur

    def cursor(self, row_factory: Any = None) -> _FakeCursor:
        return _FakeCursor(self)

    def transaction(self) -> Any:
        return nullcontext()

    def dispatch(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "information_schema.columns" in sql:
            return [{"has_col": True, "v_009_count": 2}]
        if "FROM raw_documents" in sql and "ANY(%(doc_ids)s)" in sql:
            req_ids = params.get("doc_ids") or []
            return [
                {"doc_id": did, "doc_type": self.doc_types[did]}
                for did in req_ids
                if did in self.doc_types
            ]
        if "FROM material_properties mp" in sql and "review_status = 'conflict'" in sql:
            return list(self.conflict_rows)
        if "FROM v_searchable_properties" in sql:
            return list(self.gate_rows)
        return []


# ---------------------------------------------------------------------------
# 1. property_disjunction SQL builder + safety guards
# ---------------------------------------------------------------------------


def test_property_disjunction_sql_union_and_safety_guards() -> None:
    delrin_q = MultiPropertyFilterQuery(
        grade="Delrin 500P NC010",
        predicates=[
            PropertyPredicate(property_name_std="tensile_modulus"),
            PropertyPredicate(property_name_std="density"),
        ],
        property_disjunction=True,
    )
    assert is_safe_property_disjunction(delrin_q) is True
    built_or = build_multi_property_query(delrin_q, alias_scope_column=True, condition_009_columns=True)
    assert "matched_keys AS (" in built_or.sql
    matched_section = built_or.sql.split("matched_keys AS (", 1)[1].split("gated AS (", 1)[0]
    assert "UNION" in matched_section
    assert "INTERSECT" not in matched_section

    crastin_q = MultiPropertyFilterQuery(
        grade="Crastin S600F20",
        predicates=[
            PropertyPredicate(property_name_std="melting_temp"),
            PropertyPredicate(property_name_std="density"),
        ],
        property_disjunction=True,
    )
    assert is_safe_property_disjunction(crastin_q) is True
    built_crastin = build_multi_property_query(crastin_q)
    assert "\n    UNION\n" in built_crastin.sql.split("gated AS (", 1)[0]

    # Default property_disjunction=False MUST keep strict INTERSECT.
    strict_q = delrin_q.model_copy(update={"property_disjunction": False})
    assert is_safe_property_disjunction(strict_q) is False
    built_and = build_multi_property_query(strict_q)
    assert "INTERSECT" in built_and.sql.split("gated AS (", 1)[0]

    # Safety double-check: comparator / value_si / enum / missing grade / single predicate / multi-grade
    with_comp = MultiPropertyFilterQuery(
        grade="Delrin 500P NC010",
        predicates=[
            PropertyPredicate(property_name_std="tensile_modulus", comparator="gte", value_si=2500.0),
            PropertyPredicate(property_name_std="density"),
        ],
        property_disjunction=True,
    )
    assert is_safe_property_disjunction(with_comp) is False
    assert "INTERSECT" in build_multi_property_query(with_comp).sql.split("gated AS (", 1)[0]

    with_enum = MultiPropertyFilterQuery(
        grade="Delrin 500P NC010",
        predicates=[
            PropertyPredicate(property_name_std="ul94_rating", enum_value_std="V-0"),
            PropertyPredicate(property_name_std="density"),
        ],
        property_disjunction=True,
    )
    assert is_safe_property_disjunction(with_enum) is False
    assert "INTERSECT" in build_multi_property_query(with_enum).sql.split("gated AS (", 1)[0]

    no_grade = MultiPropertyFilterQuery(
        polymer_family="POM",
        predicates=[
            PropertyPredicate(property_name_std="tensile_modulus"),
            PropertyPredicate(property_name_std="density"),
        ],
        property_disjunction=True,
    )
    assert is_safe_property_disjunction(no_grade) is False

    one_pred = MultiPropertyFilterQuery(
        grade="Delrin 500P NC010",
        predicates=[PropertyPredicate(property_name_std="density")],
        property_disjunction=True,
    )
    assert is_safe_property_disjunction(one_pred) is False

    two_grades = MultiPropertyFilterQuery(
        grade="Delrin 500P NC010",
        grades=["Crastin S600F20"],
        predicates=[
            PropertyPredicate(property_name_std="tensile_modulus"),
            PropertyPredicate(property_name_std="density"),
        ],
        property_disjunction=True,
    )
    assert is_safe_property_disjunction(two_grades) is False


def test_property_disjunction_executes_partial_hit_and_authority_order() -> None:
    conn = _FakeConn(
        gate_rows=[
            _make_view_row(
                prop_id="p_paper",
                doc_id="doc_paper",
                grade_id="g_delrin",
                canonical_grade="Delrin 500P NC010",
                property_name_std="tensile_modulus",
                si_value=3000.0,
                trust_level="model_extracted",
                predicate_idx=0,
            ),
            _make_view_row(
                prop_id="p_tds",
                doc_id="doc_tds",
                grade_id="g_delrin",
                canonical_grade="Delrin 500P NC010",
                property_name_std="tensile_modulus",
                si_value=3100.0,
                trust_level="model_extracted",
                predicate_idx=0,
            ),
            _make_view_row(
                prop_id="p_exp",
                doc_id="doc_paper",
                grade_id="g_delrin",
                canonical_grade="Delrin 500P NC010",
                property_name_std="tensile_modulus",
                si_value=3120.0,
                trust_level="expert_verified",
                predicate_idx=0,
            ),
        ],
        doc_types={
            "doc_paper": "PAPER",
            "doc_tds": "TDS",
        },
    )
    query = MultiPropertyFilterQuery(
        grade="Delrin 500P NC010",
        predicates=[
            PropertyPredicate(property_name_std="tensile_modulus"),
            PropertyPredicate(property_name_std="density"),
        ],
        property_disjunction=True,
    )
    result = execute_pg_gate(query, conn=conn)
    assert result.abstained is False
    # Partial hit succeeds: density missing, tensile_modulus returned.
    assert [r.prop_id for r in result.rows] == ["p_exp", "p_tds", "p_paper"]
    assert [r.authority_tier for r in result.rows] == [
        "expert_verified",
        "tds_standard",
        "peer_reviewed_paper",
    ]
    assert [r.doc_type for r in result.rows] == ["PAPER", "TDS", "PAPER"]
    assert len(result.buckets) == 1
    assert [f.authority_tier for f in result.buckets[0].facts] == [
        "expert_verified",
        "tds_standard",
        "peer_reviewed_paper",
    ]
    # Single PK batch lookup for doc_type, zero conflict SQL when include_conflicts=False.
    doc_type_queries = [
        sql for sql, _ in conn.executed if "FROM raw_documents" in sql and "ANY(%(doc_ids)s)" in sql
    ]
    conflict_queries = [sql for sql, _ in conn.executed if "review_status = 'conflict'" in sql]
    assert len(doc_type_queries) == 1
    assert conflict_queries == []
    # Main v_searchable_properties SQL was not altered to join raw_documents directly.
    gate_sql = next(sql for sql, _ in conn.executed if "FROM v_searchable_properties" in sql)
    assert "JOIN raw_documents" not in gate_sql


# ---------------------------------------------------------------------------
# 2. KB-01 opt-in cross-source conflict alternatives
# ---------------------------------------------------------------------------


def test_include_conflicts_opt_in_isolated_from_rows() -> None:
    gate_row = _make_view_row(
        prop_id="p_ok",
        doc_id="doc_tds",
        grade_id="g_crastin",
        canonical_grade="Crastin S600F20",
        property_name_std="density",
        si_value=1420.0,
        trust_level="model_extracted",
        polymer_family="PBT",
    )
    conflict_paper = _make_view_row(
        prop_id="p_conf_paper",
        doc_id="doc_paper_c",
        grade_id="g_crastin",
        canonical_grade="Crastin S600F20",
        property_name_std="density",
        si_value=1440.0,
        trust_level="model_extracted",
        review_status="conflict",
        polymer_family="PBT",
        doc_type="PAPER",
    )
    conflict_tds = _make_view_row(
        prop_id="p_conf_tds",
        doc_id="doc_tds_c",
        grade_id="g_crastin",
        canonical_grade="Crastin S600F20",
        property_name_std="density",
        si_value=1430.0,
        trust_level="model_extracted",
        review_status="conflict",
        polymer_family="PBT",
        doc_type="TDS",
    )
    conn = _FakeConn(
        gate_rows=[gate_row],
        doc_types={"doc_tds": "TDS"},
        conflict_rows=[conflict_paper, conflict_tds],
    )
    base_q = MultiPropertyFilterQuery(
        grade="Crastin S600F20",
        predicates=[PropertyPredicate(property_name_std="density")],
        include_conflicts=False,
    )
    res_off = execute_pg_gate(base_q, conn=conn)
    assert res_off.conflict_alternatives == []
    assert not any("review_status = 'conflict'" in sql for sql, _ in conn.executed)

    conn_on = _FakeConn(
        gate_rows=[gate_row],
        doc_types={"doc_tds": "TDS"},
        conflict_rows=[conflict_paper, conflict_tds],
    )
    res_on = execute_pg_gate(base_q.model_copy(update={"include_conflicts": True}), conn=conn_on)
    assert [r.prop_id for r in res_on.rows] == ["p_ok"]
    assert res_on.allowed_block_ids == ["blk_p_ok"]
    assert [c.prop_id for c in res_on.conflict_alternatives] == ["p_conf_tds", "p_conf_paper"]
    assert [c.authority_tier for c in res_on.conflict_alternatives] == [
        "tds_standard",
        "peer_reviewed_paper",
    ]
    conflict_sqls = [
        (sql, params) for sql, params in conn_on.executed if "review_status = 'conflict'" in sql
    ]
    assert len(conflict_sqls) == 1
    sql_text, sql_params = conflict_sqls[0]
    assert "rd.scope_tag = %(scope)s" in sql_text
    assert "rd.is_latest_revision IS TRUE" in sql_text
    assert "mp.conflict_group_id IS NOT NULL" in sql_text
    assert sql_params["scope"] == "public"
    assert sql_params["conflict_grade_ids"] == ["g_crastin"]
    assert sql_params["conflict_prop_names"] == ["density"]


# ---------------------------------------------------------------------------
# 3. KB-02 Mode A post-abstention suggestions (zero silent downgrade)
# ---------------------------------------------------------------------------


def test_mode_a_abstention_attaches_non_factual_taxonomy_suggestions() -> None:
    conn = _FakeConn(gate_rows=[])
    q = MultiPropertyFilterQuery(
        polymer_family="PA66",
        predicates=[PropertyPredicate(property_name_std="ul94_rating", enum_value_std="V-0")],
        enable_near_miss=False,
    )
    res = execute_pg_gate(
        q,
        conn=conn,
        raw_query="PA66 使用 Exolit OP1230 能否达到 UL94 V-0？",
    )
    assert res.abstained is True
    assert res.abstention_reason == "empty_intersection"
    assert res.rows == []
    assert res.allowed_block_ids == []
    assert res.buckets == []
    assert res.fallback_mode == "taxonomy_analogy"
    assert res.analogy_suggestions
    assert res.analogy_suggestions[0]["canonical_name"] == "Exolit OP1230"

    # Without taxonomy terms, abstain stays clean with no suggestions.
    res_plain = execute_pg_gate(q, conn=conn, raw_query="PA66 UL94 V-0")
    assert res_plain.abstained is True
    assert res_plain.fallback_mode is None
    assert res_plain.analogy_suggestions == []


# ---------------------------------------------------------------------------
# 4. Mode B weak taxonomy expansion (no exact_tokens pollution) & cache key
# ---------------------------------------------------------------------------


class _FakeChannelStore:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.is_v2_schema = False

    def channel_search(
        self,
        query_text: str,
        *,
        use_dense: bool,
        use_bm25: bool,
        use_exact: bool,
        **kwargs: Any,
    ) -> dict[str, list[SearchHit]]:
        self.calls.append(
            {
                "query_text": query_text,
                "use_dense": use_dense,
                "use_bm25": use_bm25,
                "use_exact": use_exact,
            }
        )
        if use_exact:
            return {
                "dense": [
                    SearchHit(
                        chunk_id="c_primary",
                        chunk_kind="parsed_chunk",
                        block_type="text",
                        doc_id="d1",
                        block_id="b1",
                        doc_type="PAPER",
                        polymer_family="PA66",
                        canonical_grade="",
                        page_no=1,
                        bbox_json="",
                        trust_level="model_extracted",
                        scope_tag="public",
                        header_context="",
                        body_text="Exolit OP1230 in PA66",
                        footnote_text="",
                        exact_tokens="OP1230",
                        searchable_text="Exolit OP1230 in PA66",
                        is_searchable=True,
                        score=0.9,
                        channels=("dense",),
                    )
                ],
                "bm25": [],
                "exact": [],
            }
        # Weak expansion channel returns sibling hit (use_exact MUST be False!).
        return {
            "dense": [
                SearchHit(
                    chunk_id="c_sibling",
                    chunk_kind="parsed_chunk",
                    block_type="text",
                    doc_id="d2",
                    block_id="b2",
                    doc_type="PAPER",
                    polymer_family="PA66",
                    canonical_grade="",
                    page_no=2,
                    bbox_json="",
                    trust_level="model_extracted",
                    scope_tag="public",
                    header_context="",
                    body_text="Exolit OP1240 phosphinate flame retardant",
                    footnote_text="",
                    exact_tokens="OP1240",
                    searchable_text="Exolit OP1240 phosphinate flame retardant",
                    is_searchable=True,
                    score=0.75,
                    channels=("dense",),
                )
            ],
            "bm25": [],
            "exact": [],
        }


def test_mode_b_taxonomy_weak_expansion_keeps_exact_unpolluted() -> None:
    store = _FakeChannelStore()
    retriever = HybridRetriever(
        index_store=store,  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=None,
        config=RetrievalConfig(
            use_dense=True,
            use_bm25=True,
            use_exact=True,
            use_rerank=False,
            enable_bilingual_retrieval=False,
            filter_literature_noise=False,
            top_k=5,
        ),
    )

    # Disabled by default: single search call with use_exact=True.
    res_off = retriever.search_literature("Exolit OP1230 flame retardant")
    assert len(store.calls) == 1
    assert store.calls[0]["use_exact"] is True
    assert res_off.fallback_mode is None
    assert res_off.analogy_suggestions == []
    assert [item.chunk_id for item in res_off.items] == ["c_primary"]

    # Opt-in: weak expansion runs SECOND with use_exact=False and original primary kept first.
    store.calls.clear()
    res_on = retriever.search_literature(
        "Exolit OP1230 flame retardant",
        allow_taxonomy_analogy=True,
    )
    assert len(store.calls) == 2
    assert store.calls[0]["use_exact"] is True
    assert store.calls[0]["query_text"] == "Exolit OP1230 flame retardant"
    assert store.calls[1]["use_exact"] is False
    assert "Exolit OP1240" in store.calls[1]["query_text"]
    assert res_on.fallback_mode == "taxonomy_analogy"
    assert res_on.analogy_suggestions
    assert [item.chunk_id for item in res_on.items] == ["c_primary", "c_sibling"]
    # Primary hit score is not rewritten by weak expansion.
    assert res_on.items[0].retrieval_score == res_off.items[0].retrieval_score


def test_answer_cache_key_isolates_analogy_and_conflicts_and_version_bumped() -> None:
    assert _ANSWER_CACHE_RETRIEVAL_VERSION != "retrieval-v16a"
    req_base = AnswerRequest(query="Exolit OP1230 机理是什么？")
    req_analogy = req_base.model_copy(update={"allow_taxonomy_analogy": True})
    req_conflict = req_base.model_copy(update={"include_conflicts": True})
    req_both = req_base.model_copy(
        update={"allow_taxonomy_analogy": True, "include_conflicts": True}
    )

    k_base = _answer_cache_key(
        req_base, effective_query=req_base.query, corpus_gen_id="g1", effective_verify=False
    )
    k_analogy = _answer_cache_key(
        req_analogy, effective_query=req_base.query, corpus_gen_id="g1", effective_verify=False
    )
    k_conflict = _answer_cache_key(
        req_conflict, effective_query=req_base.query, corpus_gen_id="g1", effective_verify=False
    )
    k_both = _answer_cache_key(
        req_both, effective_query=req_base.query, corpus_gen_id="g1", effective_verify=False
    )
    assert len({k_base, k_analogy, k_conflict, k_both}) == 4


def test_service_propagates_analogy_and_conflict_flags() -> None:
    captured: dict[str, Any] = {}

    class _StubRetriever:
        config = RetrievalConfig(use_rerank=False)

        def search_literature(
            self,
            query_text: str,
            *,
            allow_taxonomy_analogy: bool = False,
            **kwargs: Any,
        ) -> LiteratureSearchResult:
            captured["lit_analogy"] = allow_taxonomy_analogy
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="no_evidence",
                fallback_mode="taxonomy_analogy" if allow_taxonomy_analogy else None,
                analogy_suggestions=(
                    [{"node_id": "spec_exolit_op1230", "canonical_name": "Exolit OP1230"}]
                    if allow_taxonomy_analogy
                    else []
                ),
            )

        def query(
            self,
            query_text: str,
            *,
            structured_query: MultiPropertyFilterQuery | None = None,
            include_conflicts: bool = False,
            allow_taxonomy_analogy: bool = False,
            **kwargs: Any,
        ) -> QueryResponse:
            captured["q_conflicts"] = include_conflicts
            captured["q_analogy"] = allow_taxonomy_analogy
            captured["sq_conflicts"] = (
                structured_query.include_conflicts if structured_query is not None else None
            )
            return QueryResponse(
                query=query_text,
                route=RouteDecision(
                    mode="A",
                    triggered_mode_a=True,
                    trigger_reasons=("test",),
                    has_mechanism_intent=False,
                    routing_enabled=True,
                ),
                abstained=True,
                abstention_reason="empty_intersection",
                gated_structured_facts=GatedQueryResult(
                    abstained=True,
                    abstention_reason="empty_intersection",
                    allow_cross_doc_join=False,
                    cross_document_synthesis_warning=False,
                    multi_source_values=False,
                    multi_condition_bucket_warning=False,
                    rows=[],
                    allowed_block_ids=[],
                    buckets=[],
                ),
                supplementary_context=[],
                mechanism_context=[],
            )

    svc = PolymerKBService(retriever=_StubRetriever())  # type: ignore[arg-type]
    lit_resp = svc.search_literature_evidence(
        LiteratureSearchRequest(query="Exolit OP1230", allow_taxonomy_analogy=True)
    )
    assert captured["lit_analogy"] is True
    assert lit_resp.fallback_mode == "taxonomy_analogy"
    assert lit_resp.analogy_suggestions

    sq = MultiPropertyFilterQuery(
        polymer_family="PA66",
        predicates=[PropertyPredicate(property_name_std="ul94_rating", enum_value_std="V-0")],
    )
    routed_resp = svc.routed_query(
        RoutedQueryRequest(
            query="PA66 使用 Exolit OP1230 能否达到 UL94 V-0？",
            structured_query=sq,
            include_conflicts=True,
            allow_taxonomy_analogy=True,
        )
    )
    assert captured["q_conflicts"] is True
    assert captured["sq_conflicts"] is True
    assert captured["q_analogy"] is True
    assert routed_resp.abstained is True
    assert routed_resp.fallback_mode == "taxonomy_analogy"
    assert routed_resp.analogy_suggestions


def test_openapi_12_paths_and_mcp_4_tools_and_signatures() -> None:
    app = create_app(PolymerKBService())
    schema = app.openapi()
    assert schema["info"]["version"] == "2.0.0"
    assert len(schema["paths"]) == 12

    server = create_mcp_server()
    tools = asyncio.run(server.list_tools())
    assert sorted(t.name for t in tools) == [
        "get_evidence_source",
        "query_structured_properties",
        "resolve_material_entity",
        "search_literature_evidence",
    ]
    qsp = next(t for t in tools if t.name == "query_structured_properties")
    assert set(qsp.parameters["properties"]) == {
        "predicates",
        "grade",
        "polymer_family",
        "manufacturer",
        "allow_cross_doc_join",
        "caller_scope_filter",
        "min_trust_level",
    }
    sle = next(t for t in tools if t.name == "search_literature_evidence")
    assert "allow_taxonomy_analogy" in sle.parameters["properties"]
    assert sle.parameters["properties"]["allow_taxonomy_analogy"]["default"] is False
    # Double-check wrapper signature exposes no unexpected drift.
    assert "include_conflicts" not in inspect.signature(PolymerKBService.query_structured_properties).parameters


def test_bilingual_and_planned_taxonomy_weak_expansion_executes() -> None:
    from polymer_kb.domain.bilingual import QueryPlan

    store = _FakeChannelStore()
    retriever_bi = HybridRetriever(
        index_store=store,  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=None,
        bilingual_rewriter=lambda _q: "Exolit OP1230 flame retardant mechanism",
        config=RetrievalConfig(
            use_dense=True,
            use_bm25=True,
            use_exact=True,
            use_rerank=False,
            enable_bilingual_retrieval=True,
            filter_literature_noise=False,
            top_k=5,
        ),
    )
    res_bi = retriever_bi.search_literature(
        "Exolit OP1230 阻燃机理是什么",
        allow_taxonomy_analogy=True,
    )
    exact_false_calls = [c for c in store.calls if c["use_exact"] is False]
    assert len(exact_false_calls) == 1
    assert "Exolit OP1240" in exact_false_calls[0]["query_text"]
    assert res_bi.fallback_mode == "taxonomy_analogy"
    assert res_bi.analogy_suggestions
    assert any(item.chunk_id == "c_sibling" for item in res_bi.items)

    # Planned path also executes weak expansion with use_exact=False.
    store_plan = _FakeChannelStore()
    retriever_plan = HybridRetriever(
        index_store=store_plan,  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=None,
        query_planner=lambda q: QueryPlan(
            intent="mechanism",
            zh_query=q,
            en_query="Exolit OP1230 flame retardant mechanism",
            sub_queries=(),
            soft_families=("PA66",),
        ),
        config=RetrievalConfig(
            use_dense=True,
            use_bm25=True,
            use_exact=True,
            use_rerank=False,
            enable_bilingual_retrieval=True,
            filter_literature_noise=False,
            top_k=5,
        ),
    )
    res_plan = retriever_plan.search_literature(
        "Exolit OP1230 阻燃机理是什么",
        allow_taxonomy_analogy=True,
    )
    plan_weak_calls = [c for c in store_plan.calls if c["use_exact"] is False]
    assert len(plan_weak_calls) == 1
    assert "Exolit OP1240" in plan_weak_calls[0]["query_text"]
    assert res_plan.fallback_mode == "taxonomy_analogy"
    assert any(item.chunk_id == "c_sibling" for item in res_plan.items)


def test_answer_response_and_mode_c_empty_gate_preserve_taxonomy_fallback() -> None:
    from polymer_kb.api.service import _answer_response
    from polymer_kb.query.answerer import GroundedAnswer

    qr = QueryResponse(
        query="PA66 使用 Exolit OP1230 能否达到 UL94 V-0？",
        route=RouteDecision(
            mode="A",
            triggered_mode_a=True,
            trigger_reasons=("test",),
            has_mechanism_intent=False,
            routing_enabled=True,
        ),
        abstained=True,
        abstention_reason="empty_intersection",
        gated_structured_facts=GatedQueryResult(
            abstained=True,
            abstention_reason="empty_intersection",
            allow_cross_doc_join=False,
            cross_document_synthesis_warning=False,
            multi_source_values=False,
            multi_condition_bucket_warning=False,
            rows=[],
            allowed_block_ids=[],
            buckets=[],
        ),
        supplementary_context=[],
        mechanism_context=[],
    )
    grounded = GroundedAnswer(
        query=qr.query,
        route=qr.route,
        abstained=True,
        abstention_reason="empty_intersection",
        answer_text="未找到满足条件的牌号。",
        structured_answer_text=None,
        mechanism_answer_text=None,
        citations=[],
        warnings=[],
        query_response=qr,
    )
    ans = _answer_response(grounded)
    assert ans.abstained is True
    assert ans.fallback_mode == "taxonomy_analogy"
    assert ans.analogy_suggestions
    assert ans.analogy_suggestions[0]["canonical_name"] == "Exolit OP1230"

    # Mode C empty gate with mode_c_preserve_literature_on_empty_gate=True keeps gated fallback metadata.
    store = _FakeChannelStore()
    fake_conn = _FakeConn(gate_rows=[])
    retriever_mc = HybridRetriever(
        index_store=store,  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1, 0.2] for _ in texts],
        rerank_fn=None,
        conn=fake_conn,
        config=RetrievalConfig(
            use_dense=True,
            use_bm25=True,
            use_exact=True,
            use_rerank=False,
            enable_bilingual_retrieval=False,
            filter_literature_noise=False,
            mode_c_preserve_literature_on_empty_gate=True,
            top_k=5,
        ),
    )
    sq = MultiPropertyFilterQuery(
        polymer_family="PA66",
        predicates=[PropertyPredicate(property_name_std="ul94_rating", enum_value_std="V-0")],
        enable_near_miss=False,
    )
    mc_res = retriever_mc.query(
        "PA66 使用 Exolit OP1230 能否达到 UL94 V-0，并解释阻燃机理？",
        structured_query=sq,
    )
    assert mc_res.gated_structured_facts is not None
    assert mc_res.gated_structured_facts.abstained is True
    assert mc_res.fallback_mode == "taxonomy_analogy"
    assert mc_res.analogy_suggestions
    assert mc_res.analogy_suggestions[0]["canonical_name"] == "Exolit OP1230"
