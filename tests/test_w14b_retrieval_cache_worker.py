"""Wave 14-B Slice B2 regression tests:
- bilingual.py: _LLM_SEMAPHORE deterministic single release on timeout + HRR/PHRR split
- retriever.py: merge_cross_lingual_hits confidence floor, small exact RRF fix, noise alignment
- reranker.py: unknown model warning + POLYMER_KB_RERANK_THRESHOLDS override
- router.py: multi-family deterministic screening + new unit patterns & SI conversions
- service.py: _CORPUS_GEN_SQL pb_fp/er_cnt, physical Milvus collection resolution, router/ontology version
- worker.py: 3-phase PG transaction decoupling (in_transaction==False during remote IO) + rollback-safe deletion
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Self
from unittest.mock import patch

import pytest

from polymer_kb.api.schemas import AnswerRequest
from polymer_kb.api.service import (
    _ANSWER_CACHE_ONTOLOGY_VERSION,
    _ANSWER_CACHE_ROUTER_VERSION,
    _CORPUS_GEN_SQL,
    PolymerKBService,
    _answer_cache_key,
)
from polymer_kb.domain import bilingual
from polymer_kb.domain.bilingual import (
    build_glossary_fallback_en_query,
    build_glossary_fallback_zh_query,
    dashscope_bilingual_query_rewriter,
    dashscope_query_planner,
)
from polymer_kb.domain.properties import normalize_property_value
from polymer_kb.query.reranker import recommended_rerank_thresholds
from polymer_kb.query.retriever import (
    HybridRetriever,
    RetrievalConfig,
    _is_in_body_section,
    fuse_channel_hits,
    is_literature_noise_hit,
    merge_cross_lingual_hits,
)
from polymer_kb.query.router import (
    _parse_deterministic,
    route_query,
)
from polymer_kb.sync.milvus_store import SearchHit
from polymer_kb.sync.property_card import ChunkDocument
from polymer_kb.sync.worker import (
    MilvusSyncWorker,
    SyncBatchSummary,
    _ChunkPlan,
    retire_document_for_deletion,
)


def _hit(
    chunk_id: str,
    *,
    score: float = 0.5,
    doc_id: str = "doc-1",
    block_id: str = "blk-1",
    doc_type: str = "PAPER",
    chunk_kind: str = "parsed_chunk",
    block_type: str = "text",
    header_context: str = "",
    body_text: str = "The composite exhibits improved flame retardancy and char formation.",
    section_path: str | None = None,
    channels: tuple[str, ...] = ("dense",),
    polymer_family: str = "PA66",
) -> SearchHit:
    return SearchHit(
        chunk_id=chunk_id,
        score=score,
        chunk_kind=chunk_kind,
        block_type=block_type,
        doc_id=doc_id,
        block_id=block_id,
        doc_type=doc_type,
        polymer_family=polymer_family,
        canonical_grade="",
        page_no=1,
        bbox_json="",
        trust_level="model_extracted",
        is_searchable=True,
        scope_tag="public",
        header_context=section_path if (section_path and not header_context) else header_context,
        body_text=body_text,
        footnote_text="",
        searchable_text=body_text,
        exact_tokens="",
        channels=channels,
    )


def _chunk(chunk_id: str, *, doc_id: str = "doc-1", block_id: str = "blk-1") -> ChunkDocument:
    return ChunkDocument(
        chunk_id=chunk_id,
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_id=doc_id,
        block_id=block_id,
        doc_type="PAPER",
        polymer_family="PA66",
        canonical_grade="",
        page_no=1,
        bbox_json="",
        trust_level="model_extracted",
        is_searchable=True,
        scope_tag="public",
        header_context="Results",
        body_text="Tensile strength is 120 MPa.",
        footnote_text="",
        searchable_text="Tensile strength is 120 MPa.",
        exact_tokens="",
    )


# ---------------------------------------------------------------------------
# 1. bilingual.py: semaphore leak fix + timeout passthrough + HRR/PHRR split
# ---------------------------------------------------------------------------


def test_call_with_timeout_releases_semaphore_once_without_leak() -> None:
    initial_sem = bilingual._CONCURRENT_LLM_LIMIT
    release_event = threading.Event()

    def _hang() -> str:
        release_event.wait(timeout=2.0)
        return "done"

    try:
        # Exceed _CONCURRENT_LLM_LIMIT with timed-out calls; none may leak a slot.
        for _ in range(initial_sem + 4):
            with pytest.raises(TimeoutError):
                bilingual._call_with_timeout(_hang, timeout_s=0.02)

        # Normal call immediately succeeds (semaphore is NOT exhausted).
        assert bilingual._call_with_timeout(lambda: "ok", timeout_s=1.0) == "ok"

        # Exception path also releases cleanly without leaking.
        with pytest.raises(RuntimeError, match="boom"):
            bilingual._call_with_timeout(
                lambda: (_ for _ in ()).throw(RuntimeError("boom")),
                timeout_s=1.0,
            )
    finally:
        release_event.set()
        time.sleep(0.05)

    # Confirm exact slot count via bounded acquire/release (no double-release!).
    acquired = 0
    for _ in range(initial_sem + 2):
        if bilingual._LLM_SEMAPHORE.acquire(blocking=False):
            acquired += 1
    for _ in range(acquired):
        bilingual._LLM_SEMAPHORE.release()
    assert acquired == initial_sem


def test_query_planner_passes_timeout_to_extract_structured() -> None:
    seen_kwargs: list[dict[str, Any]] = []

    class _FakeClient:
        def extract_structured(
            self,
            _hash: str,
            _messages: Any,
            _model: str,
            _pv: str,
            _sv: str,
            *,
            temperature: float = 0.0,
            response_format: Any = None,
            max_tokens: int | None = None,
            timeout: float | None = None,
            max_retries: int | None = None,
        ) -> Any:
            seen_kwargs.append({"timeout": timeout, "max_retries": max_retries})
            return type(
                "_Resp",
                (),
                {
                    "parsed_json": {
                        "query_lang": "zh",
                        "intent": "mechanism",
                        "standalone_query": "PA66 阻燃机理",
                        "zh_query": "PA66 阻燃机理",
                        "en_query": "PA66 flame retardant mechanism",
                    },
                    "content": "",
                },
            )()

    planner = dashscope_query_planner(_FakeClient(), fallback_model_id=None, timeout_s=1.5)  # type: ignore[arg-type]
    plan = planner("PA66 阻燃机理")
    assert plan.used_fallback is False
    assert seen_kwargs and seen_kwargs[0]["timeout"] is not None
    assert 0 < seen_kwargs[0]["timeout"] <= 1.5


def test_bilingual_rewriter_timeout_and_inflight_thread_cap() -> None:
    seen: list[dict[str, Any]] = []

    class _SlowRewriteClient:
        def extract_structured(
            self,
            _hash: str,
            _messages: Any,
            _model: str,
            _pv: str,
            _sv: str,
            *,
            temperature: float = 0.0,
            response_format: Any = None,
            max_tokens: int | None = None,
            timeout: float | None = None,
            max_retries: int | None = None,
        ) -> Any:
            seen.append({"timeout": timeout, "max_retries": max_retries})
            time.sleep(0.25)
            return type("_R", (), {"parsed_json": {"en_query": "too late"}, "content": ""})()

    rewriter = dashscope_bilingual_query_rewriter(
        _SlowRewriteClient(),  # type: ignore[arg-type]
        fallback_model_id=None,
        timeout_s=0.04,
    )
    out = rewriter("聚丙烯的拉伸强度")
    assert out is not None and "polypropylene" in out.casefold()
    assert seen and seen[0]["max_retries"] == 0
    assert seen[0]["timeout"] is not None and 0 < seen[0]["timeout"] <= 0.04 + 1e-6

    # Verify hard in-flight thread cap blocks unbounded zombie thread spawning.
    gate = threading.Event()
    small_sem = threading.BoundedSemaphore(2)
    with (
        patch.object(bilingual, "_INFLIGHT_THREAD_SEMAPHORE", small_sem),
        patch.object(bilingual, "_INFLIGHT_THREAD_CAP", 2),
    ):
        try:
            for _ in range(2):
                with pytest.raises(TimeoutError):
                    bilingual._call_with_timeout(lambda: gate.wait(timeout=2.0), timeout_s=0.02)
            # 3rd call must fail fast with thread cap message rather than spawning a zombie thread.
            with pytest.raises(TimeoutError, match="in-flight thread cap"):
                bilingual._call_with_timeout(lambda: "never", timeout_s=0.05)
        finally:
            gate.set()
            time.sleep(0.05)


def test_bilingual_splits_hrr_and_phrr() -> None:
    hrr_en = build_glossary_fallback_en_query("聚丙烯的热释放速率")
    assert hrr_en is not None
    assert "heat release rate" in hrr_en
    assert "HRR" in hrr_en
    assert "PHRR" not in hrr_en

    for zh_phrase in ("聚丙烯的峰值热释放速率", "最大热释放速率", "热释放速率峰值"):
        phrr_en = build_glossary_fallback_en_query(zh_phrase)
        assert phrr_en is not None
        assert "peak heat release rate" in phrr_en
        assert "PHRR" in phrr_en

    assert "热释放速率" in build_glossary_fallback_zh_query("HRR measurement")
    assert "峰值热释放速率" in build_glossary_fallback_zh_query("PHRR reduction")


# ---------------------------------------------------------------------------
# 2. retriever.py: confidence floor, small exact RRF fix, noise alignment
# ---------------------------------------------------------------------------


def test_merge_cross_lingual_hits_prevents_weak_branch_hijack() -> None:
    strong_branch = [
        _hit("s1", score=0.06, doc_id="doc-s1"),
        _hit("s2", score=0.05, doc_id="doc-s2"),
        _hit("s3", score=0.04, doc_id="doc-s3"),
    ]
    weak_noise_branch = [
        _hit("w1", score=0.005, doc_id="doc-w1"),
        _hit("w2", score=0.004, doc_id="doc-w2"),
    ]
    merged = merge_cross_lingual_hits([strong_branch, weak_noise_branch], limit=10)
    by_id = {h.chunk_id: h for h in merged}
    assert merged[0].chunk_id == "s1"
    assert by_id["s1"].score == pytest.approx(1.0)
    assert by_id["w1"].score < 0.25

    # Explicit min_branch_score_floor damps weak absolute score even with single branch.
    damped = merge_cross_lingual_hits(
        [weak_noise_branch],
        min_branch_score_floor=0.02,
        limit=5,
    )
    assert damped[0].score == pytest.approx(0.25)


def test_fuse_channel_hits_preserves_contrast_for_small_exact_channel() -> None:
    # 5 exact hits with genuine score contrast
    scored_exact = [
        _hit(f"e{i}", score=5.0 - i, doc_id=f"doc-{i}", channels=("exact",))
        for i in range(5)
    ]
    fused_scored = fuse_channel_hits(
        {"exact": scored_exact},
        weights={"exact": 1.0},
        rrf_k=25,
        dbsf_min_hits=8,
        limit=10,
    )
    assert fused_scored[0].score == pytest.approx(1.0)
    assert (fused_scored[0].score - fused_scored[4].score) > 0.60

    # 5 exact hits with tied raw scores still keep a much steeper slope than rrf_k=25 (0.133)
    tied_exact = [
        _hit(f"t{i}", score=1.0, doc_id=f"doc-{i}", channels=("exact",))
        for i in range(5)
    ]
    fused_tied = fuse_channel_hits(
        {"exact": tied_exact},
        weights={"exact": 1.0},
        rrf_k=25,
        dbsf_min_hits=8,
        limit=10,
    )
    assert fused_tied[0].score == pytest.approx(1.0)
    assert (fused_tied[0].score - fused_tied[4].score) >= 0.45

    # Near-tied exact hits (relative spread < 1e-3) must NOT be stretched by min-max.
    near_tied_exact = [
        _hit("nt0", score=1.0005, doc_id="d0", channels=("exact",)),
        _hit("nt1", score=1.0000, doc_id="d1", channels=("exact",)),
    ]
    fused_nt = fuse_channel_hits(
        {"exact": near_tied_exact},
        weights={"exact": 1.0},
        rrf_k=25,
        dbsf_min_hits=8,
        limit=5,
    )
    assert fused_nt[0].score == pytest.approx(1.0)
    # Steep rank only: 4/5 = 0.80 (not stretched down to 0.6*0 + 0.4*0.80 = 0.32).
    assert fused_nt[1].score == pytest.approx(0.80)

    # Single exact hit stays 1.0
    single_fused = fuse_channel_hits(
        {"exact": [_hit("only", score=1.0, channels=("exact",))]},
        weights={"exact": 1.0},
    )
    assert single_fused[0].score == pytest.approx(1.0)


def test_merge_cross_lingual_e2e_uses_raw_dense_confidence_before_anchoring() -> None:
    """[M5] Even when fuse_channel_hits anchors a weak branch to ~1.0, raw dense peak damps it."""

    strong_dense = [
        _hit(f"s{i}", score=0.82 - 0.03 * i, doc_id=f"ds{i}", channels=("dense",))
        for i in range(10)
    ]
    weak_dense = [
        _hit(f"w{i}", score=0.10 - 0.005 * i, doc_id=f"dw{i}", channels=("dense",))
        for i in range(10)
    ]

    class _TwoBranchStore:
        is_v2_schema = False
        collection_name = "polymer_kb_v1"

        def channel_search(self, query_text: str, **_kw: Any) -> dict[str, list[SearchHit]]:
            if "polypropylene" in query_text.casefold():
                return {"dense": strong_dense}
            return {"dense": weak_dense}

        def hybrid_search(self, *_a: Any, **_kw: Any) -> list[SearchHit]:
            return []

    cfg = RetrievalConfig(
        use_rerank=False,
        filter_literature_noise=False,
        enable_bilingual_retrieval=True,
        cross_lingual_min_branch_confidence=0.25,
        top_k=5,
        recall_k=10,
        pre_rerank_limit=20,
    )
    retriever = HybridRetriever(
        index_store=_TwoBranchStore(),  # type: ignore[arg-type]
        embed_fn=lambda texts: [[0.1] * 1024 for _ in texts],
        rerank_fn=lambda q, docs, top_n: [(i, 0.9) for i in range(len(docs))],
        bilingual_rewriter=lambda _q: "polypropylene flame retardant mechanism",
        config=cfg,
    )
    # Force unified rerank branch to exercise merge_cross_lingual_hits directly.
    with patch.object(retriever, "_supports_unified_rerank", return_value=True):
        res = retriever.search_literature("聚丙烯阻燃机理", caller_scope_filter="public")
    assert not res.abstained
    assert res.items[0].chunk_id.startswith("s")
    # Every top hit from the strong EN branch outranks the weak ZH noise branch (0.10 < 0.25).
    assert all(it.chunk_id.startswith("s") for it in res.items[:3])


def test_is_in_body_section_skips_journal_title_and_requires_canonical_heading() -> None:
    assert _is_in_body_section("Materials 2024, 17 > Authors") is False
    assert _is_in_body_section("Composite Materials > 1. Affiliation") is False
    assert _is_in_body_section("Paper Title > 2. Experimental > 2.1 Materials and Methods") is True
    assert _is_in_body_section("3. Results and Discussion") is True
    assert _is_in_body_section("2. 实验部分 > 材料与方法") is True
    assert _is_in_body_section("Results > References") is False


def test_is_literature_noise_hit_exempts_tds_and_body_sections_keeps_boilerplate() -> None:
    assert (
        is_literature_noise_hit(
            _hit(
                "tds-1",
                doc_type="TDS",
                body_text="Contact: sales@example.com | 1. Test Lab University",
            )
        )
        is False
    )
    assert (
        is_literature_noise_hit(
            _hit(
                "body-1",
                section_path="2. Experimental > 2.1 Materials",
                body_text="1. Polyamide 66 pellets were dried at Tsinghua University Laboratory.",
            )
        )
        is False
    )
    assert (
        is_literature_noise_hit(
            _hit(
                "body-zh",
                section_path="2. 实验部分 > 材料与方法",
                body_text="1. PA66 样品购自某大学实验室，注塑温度 280 °C。",
            )
        )
        is False
    )
    # Genuine boilerplate MUST still be filtered even inside a body section path.
    assert (
        is_literature_noise_hit(
            _hit(
                "ref-1",
                header_context="References",
                section_path="Results > References",
                body_text="[1] Smith et al. Polymer, 2024. DOI: 10.1000/xyz",
            )
        )
        is True
    )
    assert (
        is_literature_noise_hit(
            _hit(
                "fund-1",
                section_path="Conclusions",
                body_text="Funding: This work was supported by NSFC Grant No. 12345.",
            )
        )
        is True
    )
    assert (
        is_literature_noise_hit(
            _hit(
                "ac-1",
                section_path="Author Contributions",
                body_text="Author Contributions: J.D. wrote the manuscript.",
            )
        )
        is True
    )
    assert (
        is_literature_noise_hit(
            _hit(
                "orcid-1",
                section_path="Introduction",
                body_text="ORCID https://orcid.org/0000-0001-2345-6789 © 2025 by the authors.",
            )
        )
        is True
    )


# ---------------------------------------------------------------------------
# 3. reranker.py: unknown model warning + configurable thresholds
# ---------------------------------------------------------------------------


def test_recommended_rerank_thresholds_warns_and_supports_override(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv("POLYMER_KB_RERANK_THRESHOLDS", raising=False)
    caplog.set_level(logging.WARNING, logger="polymer_kb.query.reranker")

    assert recommended_rerank_thresholds("my-custom-rerank-v9") == (0.25, 0.45, 0.15)
    assert any("Unknown rerank model" in r.message for r in caplog.records)

    monkeypatch.setenv("POLYMER_KB_RERANK_THRESHOLDS", "0.55,0.85,0.35")
    assert recommended_rerank_thresholds("my-custom-rerank-v9") == (0.55, 0.85, 0.35)

    # Explicit override beats env var.
    assert recommended_rerank_thresholds("qwen3.7-text-rerank", override=(0.6, 0.9, 0.4)) == (
        0.6,
        0.9,
        0.4,
    )

    # Invalid env var logs warning and falls back to model default.
    caplog.clear()
    monkeypatch.setenv("POLYMER_KB_RERANK_THRESHOLDS", "bad,format")
    assert recommended_rerank_thresholds("qwen3.7-text-rerank") == (0.65, 0.90, 0.42)
    assert any("Invalid POLYMER_KB_RERANK_THRESHOLDS" in r.message for r in caplog.records)

    # Inverted bounds rejected.
    caplog.clear()
    monkeypatch.setenv("POLYMER_KB_RERANK_THRESHOLDS", "0.3,0.9,0.5")
    assert recommended_rerank_thresholds("gte-rerank-v2") == (0.25, 0.45, 0.15)
    assert any("Invalid rerank thresholds" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# 4. router.py: multi-family screening + unit coverage
# ---------------------------------------------------------------------------


def test_router_deterministic_multi_family_screening() -> None:
    q1 = _parse_deterministic(
        "筛选 PA6 或 PA66 拉伸强度 > 100 MPa",
        caller_scope_filter="public",
        allow_cross_doc_join=False,
        min_trust_level=None,
        alias_registry=None,
    )
    assert q1.polymer_family is None
    assert q1.polymer_families == ["PA6", "PA66"]
    assert q1.predicates[0].property_name_std == "tensile_strength"
    assert q1.predicates[0].value_si == pytest.approx(100.0)

    q2 = _parse_deterministic(
        "查找 PC 和 PBT 阻燃 V-0 材料",
        caller_scope_filter="public",
        allow_cross_doc_join=False,
        min_trust_level=None,
        alias_registry=None,
    )
    assert q2.polymer_family is None
    assert q2.polymer_families == ["PC", "PBT"]
    assert q2.predicates[0].enum_value_std == "V-0"

    # Pure mechanism multi-family question stays on Mode B.
    assert route_query("PA6 和 PA66 的结晶机理有什么不同？").mode == "B"


def test_router_unit_src_and_si_conversions_match_properties() -> None:
    # ft·lb/in -> notched_impact_j_m (× 53.3786)
    for unit_surf in ("ft·lb/in", "ft-lb/in", "ft*lb/in"):
        q = _parse_deterministic(
            f"PA66 缺口冲击强度 > 2 {unit_surf}",
            caller_scope_filter="public",
            allow_cross_doc_join=False,
            min_trust_level=None,
            alias_registry=None,
        )
        expected = normalize_property_value("notched_impact_j_m", "2", unit_surf).si_lower
        assert q.predicates[0].property_name_std == "notched_impact_j_m"
        assert q.predicates[0].value_si == pytest.approx(expected)

    # SI-prefixed volume resistivity preserves M (mega 1e6) vs m (milli 1e-3)
    for num_str, unit_surf in (
        ("10", "TΩ·cm"),
        ("10", "GΩ·cm"),
        ("10", "MΩ·cm"),
        ("1000", "kΩ·cm"),
        ("10", "TOhm·cm"),
        ("10", "GOhm·cm"),
        ("10", "MOhm·cm"),
        ("1000", "kOhm·cm"),
    ):
        q = _parse_deterministic(
            f"PA66 体积电阻率 > {num_str} {unit_surf}",
            caller_scope_filter="public",
            allow_cross_doc_join=False,
            min_trust_level=None,
            alias_registry=None,
        )
        expected = normalize_property_value("volume_resistivity", num_str, unit_surf).si_lower
        assert q.predicates[0].property_name_std == "volume_resistivity"
        assert q.predicates[0].value_si == pytest.approx(expected)

    # [m1] dielectric_strength (kV/mm) joined the 33-item vocabulary in W20 and now
    # triggers Mode A + value_with_unit_or_enum.
    ds_route = route_query("介电强度 > 25 kV/mm")
    assert ds_route.mode == "A"
    assert "value_with_unit_or_enum" in ds_route.trigger_reasons
    assert route_query("介电强度 25 kV/mm 的环氧体系").mode == "A"

    # Truly unmapped units (cm³/10min, HRR) never trigger value_with_unit_or_enum or Mode A.
    assert "value_with_unit_or_enum" not in route_query("MVR > 10 cm³/10min").trigger_reasons
    assert "value_with_unit_or_enum" not in route_query("洛氏硬度 > 110 HRR").trigger_reasons
    assert route_query("MVR 为 10 cm³/10min 时的流变行为").mode == "B"
    assert route_query("洛氏硬度为 110 HRR 的环氧体系").mode == "B"


# ---------------------------------------------------------------------------
# 5. service.py: corpus gen fingerprint, physical collection alias, cache versions
# ---------------------------------------------------------------------------


def test_service_corpus_gen_sql_and_cache_key_fingerprints() -> None:
    assert "pb.content_hash" in _CORPUS_GEN_SQL
    assert "BIT_XOR" in _CORPUS_GEN_SQL
    assert "entity_relations" in _CORPUS_GEN_SQL
    assert "pb.created_at" in _CORPUS_GEN_SQL
    assert "pb.updated_at" not in _CORPUS_GEN_SQL

    class _RowConn:
        def __init__(self, row: dict[str, Any]) -> None:
            self.row = row

        def cursor(self, **_kw: Any) -> Any:
            row = self.row

            class _Cur:
                def __enter__(self) -> Any:
                    return self

                def __exit__(self, *_a: object) -> None:
                    return None

                def execute(self, *_a: Any, **_k: Any) -> Any:
                    return self

                def fetchone(self) -> dict[str, Any]:
                    return row

                def fetchall(self) -> list[dict[str, Any]]:
                    return [row]

            return _Cur()

    base = {
        "rd_cnt": 1,
        "rd_ts": "10",
        "mp_cnt": 2,
        "mp_ts": "20",
        "pb_cnt": 3,
        "pb_ts": "30",
        "pb_fp": "111",
        "er_cnt": 4,
        "ea_cnt": 5,
        "mg_cnt": 6,
    }
    tok0 = PolymerKBService(conn=_RowConn(base))._corpus_generation_token("public")
    tok_fp = PolymerKBService(conn=_RowConn({**base, "pb_fp": "222"}))._corpus_generation_token(
        "public"
    )
    tok_er = PolymerKBService(conn=_RowConn({**base, "er_cnt": 5}))._corpus_generation_token(
        "public"
    )
    assert tok0 != tok_fp
    assert tok0 != tok_er

    # Physical collection resolution with alias flip + short TTL caching.
    class _AliasStore:
        def __init__(self, target: str) -> None:
            self.collection_name = "polymer_active_alias"
            self.target = target
            self.calls = 0

        def describe_alias(self, alias: str) -> dict[str, Any]:
            self.calls += 1
            return {"alias": alias, "collection_name": self.target}

    svc = PolymerKBService()
    store = _AliasStore("polymer_kb_v2_green")
    assert svc._resolve_physical_collection_name(store) == "polymer_kb_v2_green"
    assert svc._resolve_physical_collection_name(store) == "polymer_kb_v2_green"
    assert store.calls == 1  # TTL cache avoided duplicate RPC

    # [m3] Transient describe_alias failure must NOT be cached for 30s.
    class _FlakyAliasStore:
        def __init__(self) -> None:
            self.collection_name = "polymer_flaky_alias"
            self.calls = 0

        def describe_alias(self, alias: str) -> dict[str, Any]:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient grpc error")
            return {"alias": alias, "collection_name": "polymer_kb_v2_blue"}

    flaky = _FlakyAliasStore()
    assert svc._resolve_physical_collection_name(flaky) == "polymer_flaky_alias"
    assert svc._resolve_physical_collection_name(flaky) == "polymer_kb_v2_blue"
    assert flaky.calls == 2

    req = AnswerRequest(query="PA66 拉伸强度")
    k_green = _answer_cache_key(
        req,
        effective_query=req.query,
        corpus_gen_id="g1",
        effective_verify=True,
        collection_name="polymer_kb_v2_green",
    )
    k_blue = _answer_cache_key(
        req,
        effective_query=req.query,
        corpus_gen_id="g1",
        effective_verify=True,
        collection_name="polymer_kb_v2_blue",
    )
    assert k_green != k_blue
    assert _ANSWER_CACHE_ROUTER_VERSION
    assert len(_ANSWER_CACHE_ONTOLOGY_VERSION) == 16


# ---------------------------------------------------------------------------
# 6. worker.py: strict psycopg3 autocommit=False decoupling + lock safety
# ---------------------------------------------------------------------------


class _StrictInfo:
    def __init__(self, conn: _StrictPsycopgConn) -> None:
        self._conn = conn

    @property
    def transaction_status(self) -> int:
        # psycopg3 TransactionStatus: IDLE=0, INTRANS=2, INERROR=3
        return self._conn.tx_status


@dataclass
class _StrictPsycopgConn:
    """Strictly models psycopg3 ``autocommit=False`` implicit transaction & savepoints."""

    tx_status: int = 0
    tx_depth: int = 0
    commit_count: int = 0
    rollback_count: int = 0
    fail_on_update: bool = False
    fail_update_once: bool = False
    _failed_once: bool = False
    active_session_locks: set[str] | None = None
    active_xact_locks: set[str] | None = None
    finished: list[str] | None = None
    locked_history: list[str] | None = None
    unlocked_history: list[str] | None = None

    def __post_init__(self) -> None:
        self.info = _StrictInfo(self)
        self.autocommit = False
        self.active_session_locks = (
            set() if self.active_session_locks is None else self.active_session_locks
        )
        self.active_xact_locks = (
            set() if self.active_xact_locks is None else self.active_xact_locks
        )
        self.finished = [] if self.finished is None else self.finished
        self.locked_history = [] if self.locked_history is None else self.locked_history
        self.unlocked_history = [] if self.unlocked_history is None else self.unlocked_history

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_a: object) -> None:
        return None

    @property
    def in_transaction(self) -> bool:
        return self.tx_status != 0

    def _begin_implicit(self) -> None:
        if self.tx_status == 3:
            raise RuntimeError("current transaction is aborted, commands ignored until end of transaction block")
        if self.tx_status == 0:
            self.tx_status = 2

    def commit(self) -> None:
        if self.tx_status == 3:
            raise RuntimeError("cannot commit aborted transaction")
        self.tx_status = 0
        self.active_xact_locks.clear()
        self.commit_count += 1

    def rollback(self) -> None:
        self.tx_status = 0
        self.active_xact_locks.clear()
        self.rollback_count += 1

    @contextmanager
    def transaction(self) -> Any:
        is_top_level = self.tx_status == 0
        self.tx_depth += 1
        if is_top_level:
            self.tx_status = 2
        try:
            yield
        except BaseException:
            if is_top_level:
                self.rollback()
            raise
        else:
            if is_top_level:
                self.commit()
        finally:
            self.tx_depth -= 1

    def execute(self, sql: str, params: Any = None) -> Any:
        self._begin_implicit()
        if "pg_advisory_unlock" in sql and isinstance(params, dict):
            cid = str(params["chunk_id"])
            self.active_session_locks.discard(cid)
            self.unlocked_history.append(cid)
        if "UPDATE milvus_sync_outbox" in sql and isinstance(params, dict):
            if self.fail_on_update or (self.fail_update_once and not self._failed_once):
                self._failed_once = True
                self.tx_status = 3  # INERROR
                raise RuntimeError("simulated PG UPDATE failure -> INERROR")
            self.finished.append(str(params["chunk_id"]))
        return None


def test_worker_run_once_keeps_remote_io_strictly_idle_under_autocommit_false() -> None:
    conn = _StrictPsycopgConn()
    events: list[tuple[str, int]] = []

    class _CheckingStore:
        is_v2_schema = False
        collection_name = "polymer_kb_v1"

        def upsert_chunks(self, chunks: Sequence[ChunkDocument]) -> None:
            events.append(("upsert", conn.info.transaction_status))
            assert chunks

        def delete_chunks(self, chunk_ids: Sequence[str]) -> None:
            events.append(("delete", conn.info.transaction_status))
            assert chunk_ids

    def _embed(texts: Sequence[str]) -> list[list[float]]:
        events.append(("embed", conn.info.transaction_status))
        return [[0.1] * 1024 for _ in texts]

    worker = MilvusSyncWorker("postgresql://u:p@localhost/db", _CheckingStore(), _embed)  # type: ignore[arg-type]

    def _fake_fetchone(_c: Any, sql: str, params: Any = None) -> Any:
        conn._begin_implicit()
        if "pg_try_advisory_lock" in sql:
            cid = str(params["chunk_id"])
            conn.active_session_locks.add(cid)
            conn.locked_history.append(cid)
            return {"locked": True}
        if "FROM raw_documents" in sql:
            return {"doc_id": "doc-1", "parse_status": "ready_for_index"}
        return None

    def _fake_fetchall(_c: Any, sql: str, _p: Any = None) -> list[dict[str, Any]]:
        conn._begin_implicit()
        if "GROUP BY o.chunk_id" in sql:
            return [{"chunk_id": "blk-1"}]
        if "FROM milvus_sync_outbox" in sql:
            return [
                {
                    "seq_id": 1,
                    "chunk_id": "blk-1",
                    "chunk_kind": "parsed_chunk",
                    "doc_id": "doc-1",
                    "grade_id": None,
                    "op_type": "UPSERT",
                    "retry_count": 0,
                    "status": "pending",
                }
            ]
        return []

    with (
        patch("polymer_kb.sync.worker.connect", return_value=conn),
        patch("polymer_kb.sync.worker.load_approved_alias_registry", return_value={}),
        patch("polymer_kb.sync.worker._fetchone", side_effect=_fake_fetchone),
        patch("polymer_kb.sync.worker._fetchall", side_effect=_fake_fetchall),
        patch("polymer_kb.sync.worker.load_admissible_parsed_chunk", return_value=_chunk("blk-1")),
    ):
        summary = worker.run_once(max_chunks=10)

    assert summary.upserted_parsed_chunks == 1
    assert events == [("embed", 0), ("upsert", 0)]
    assert conn.info.transaction_status == 0
    assert conn.commit_count >= 4  # select + phase1a + phase1b + phase3 + unlock
    assert conn.active_session_locks == set()
    assert conn.locked_history == ["blk-1"]
    assert conn.unlocked_history == ["blk-1"]
    assert conn.finished == ["blk-1"]


def test_worker_apply_each_rolls_back_inerror_and_unlocks_advisory_lock() -> None:
    conn = _StrictPsycopgConn(fail_update_once=True)
    remote_tx_statuses: list[int] = []
    retried: list[list[int]] = []

    class _OkStore:
        is_v2_schema = False
        collection_name = "polymer_kb_v1"

        def upsert_chunks(self, _chunks: Sequence[ChunkDocument]) -> None:
            remote_tx_statuses.append(conn.info.transaction_status)

        def delete_chunks(self, _chunk_ids: Sequence[str]) -> None:
            remote_tx_statuses.append(conn.info.transaction_status)

    def _embed(texts: Sequence[str]) -> list[list[float]]:
        remote_tx_statuses.append(conn.info.transaction_status)
        return [[0.2] * 1024 for _ in texts]

    worker = MilvusSyncWorker("postgresql://u:p@localhost/db", _OkStore(), _embed)  # type: ignore[arg-type]

    def _fake_fetchone(_c: Any, sql: str, params: Any = None) -> Any:
        conn._begin_implicit()
        if "pg_try_advisory_lock" in sql:
            cid = str(params["chunk_id"])
            conn.active_session_locks.add(cid)
            conn.locked_history.append(cid)
            return {"locked": True}
        if "FROM raw_documents" in sql:
            return {"doc_id": "doc-1", "parse_status": "ready_for_index"}
        return None

    def _fake_fetchall(_c: Any, sql: str, _p: Any = None) -> list[dict[str, Any]]:
        conn._begin_implicit()
        if "FROM milvus_sync_outbox" in sql:
            return [
                {
                    "seq_id": 7,
                    "chunk_id": "blk-err",
                    "chunk_kind": "parsed_chunk",
                    "doc_id": "doc-1",
                    "grade_id": None,
                    "op_type": "UPSERT",
                    "retry_count": 0,
                    "status": "pending",
                }
            ]
        return []

    summary = SyncBatchSummary()
    with (
        patch("polymer_kb.sync.worker._fetchone", side_effect=_fake_fetchone),
        patch("polymer_kb.sync.worker._fetchall", side_effect=_fake_fetchall),
        patch("polymer_kb.sync.worker.load_admissible_parsed_chunk", return_value=_chunk("blk-err")),
        patch(
            "polymer_kb.sync.worker._bump_retry",
            side_effect=lambda _c, seq_ids, _exc, _mr: retried.append(list(seq_ids)),
        ),
    ):
        worker._apply_each(conn, ["blk-err"], {}, summary)  # type: ignore[arg-type]

    assert summary.failed_chunks == 1
    assert remote_tx_statuses == [0, 0]
    assert conn.rollback_count >= 1
    assert conn.info.transaction_status == 0
    assert retried == [[7]]
    assert conn.active_session_locks == set()
    assert conn.locked_history == ["blk-err"]
    assert conn.unlocked_history == ["blk-err"]


def test_worker_external_transaction_uses_xact_lock_without_leaking_session_lock() -> None:
    conn = _StrictPsycopgConn()
    xact_locks_seen: list[str] = []

    worker = MilvusSyncWorker(
        "postgresql://u:p@localhost/db",
        type("_S", (), {"is_v2_schema": False, "collection_name": "polymer_kb_v1"})(),  # type: ignore[arg-type]
        lambda t: [[0.1] * 1024 for _ in t],
    )

    def _fake_fetchone(_c: Any, sql: str, params: Any = None) -> Any:
        conn._begin_implicit()
        if "pg_try_advisory_xact_lock" in sql:
            cid = str(params["chunk_id"])
            xact_locks_seen.append(cid)
            conn.active_xact_locks.add(cid)
            return {"locked": True}
        if "FROM raw_documents" in sql:
            return {"doc_id": "doc-1", "parse_status": "ready_for_index"}
        return None

    def _fake_fetchall(_c: Any, sql: str, _p: Any = None) -> list[dict[str, Any]]:
        conn._begin_implicit()
        if "FROM milvus_sync_outbox" in sql:
            return [
                {
                    "seq_id": 9,
                    "chunk_id": "blk-ext",
                    "chunk_kind": "parsed_chunk",
                    "doc_id": "doc-1",
                    "grade_id": None,
                    "op_type": "UPSERT",
                    "retry_count": 0,
                    "status": "pending",
                }
            ]
        return []

    with (
        patch("polymer_kb.sync.worker._fetchone", side_effect=_fake_fetchone),
        patch("polymer_kb.sync.worker._fetchall", side_effect=_fake_fetchall),
        patch("polymer_kb.sync.worker.load_admissible_parsed_chunk", return_value=_chunk("blk-ext")),
        conn.transaction(),
    ):
        plans, locked_session_ids = worker._plan_batch_decoupled(conn, ["blk-ext"], {})  # type: ignore[arg-type]
        # External transaction MUST remain open (never committed by worker).
        assert conn.info.transaction_status == 2
        assert conn.commit_count == 0
        assert locked_session_ids == []
        assert xact_locks_seen == ["blk-ext"]
        assert len(plans) == 1
    assert conn.active_session_locks == set()
    assert conn.active_xact_locks == set()


@pytest.mark.parametrize("fail_stage", ["phase1a_query", "is_v2_probe", "phase1b_plan"])
def test_worker_plan_batch_decoupled_releases_session_locks_on_exception(
    fail_stage: str,
) -> None:
    """[B1] Any failure inside Phase 1a, _is_v2_cached(), or Phase 1b releases locks & stays IDLE."""

    conn = _StrictPsycopgConn()
    worker = MilvusSyncWorker(
        "postgresql://u:p@localhost/db",
        type("_S", (), {"is_v2_schema": False, "collection_name": "polymer_kb_v1"})(),  # type: ignore[arg-type]
        lambda t: [[0.1] * 1024 for _ in t],
    )

    def _fake_fetchone(_c: Any, sql: str, params: Any = None) -> Any:
        conn._begin_implicit()
        if "pg_try_advisory_lock" in sql:
            cid = str(params["chunk_id"])
            conn.active_session_locks.add(cid)
            conn.locked_history.append(cid)
            return {"locked": True}
        if "FROM raw_documents" in sql:
            if fail_stage == "phase1a_query":
                conn.tx_status = 3  # INERROR
                raise RuntimeError("phase1a query boom")
            return {"doc_id": "doc-1", "parse_status": "ready_for_index"}
        return None

    def _fake_fetchall(_c: Any, sql: str, _p: Any = None) -> list[dict[str, Any]]:
        conn._begin_implicit()
        if "FROM milvus_sync_outbox" in sql:
            return [
                {
                    "seq_id": 11,
                    "chunk_id": "blk-unwind",
                    "chunk_kind": "parsed_chunk",
                    "doc_id": "doc-1",
                    "grade_id": None,
                    "op_type": "UPSERT",
                    "retry_count": 0,
                    "status": "pending",
                }
            ]
        return []

    def _maybe_is_v2() -> bool:
        if fail_stage == "is_v2_probe":
            raise RuntimeError("milvus gRPC describe boom")
        return False

    def _maybe_plan(*_a: Any, **_k: Any) -> _ChunkPlan:
        if fail_stage == "phase1b_plan":
            conn.tx_status = 3  # INERROR
            raise RuntimeError("phase1b plan boom")
        return _ChunkPlan(
            action="upsert_parsed",
            folded=1,
            chunk_id="blk-unwind",
            doc_id="doc-1",
            max_seq=11,
            seq_ids=(11,),
            chunk=_chunk("blk-unwind"),
        )

    with (
        patch("polymer_kb.sync.worker._fetchone", side_effect=_fake_fetchone),
        patch("polymer_kb.sync.worker._fetchall", side_effect=_fake_fetchall),
        patch.object(worker, "_is_v2_cached", side_effect=_maybe_is_v2),
        patch.object(worker, "_plan_from_rows", side_effect=_maybe_plan),
        pytest.raises(RuntimeError),
    ):
        worker._plan_batch_decoupled(conn, ["blk-unwind"], {})  # type: ignore[arg-type]

    assert conn.locked_history == ["blk-unwind"]
    assert conn.unlocked_history == ["blk-unwind"]
    assert conn.active_session_locks == set()
    assert conn.info.transaction_status == 0


def test_retire_document_for_deletion_is_rollback_safe_and_defers_milvus_to_outbox() -> None:
    class _SpyStore:
        is_v2_schema = True
        collection_name = "polymer_stress100_active"

        def __init__(self) -> None:
            self.delete_calls: list[Any] = []
            self.chunks: dict[str, ChunkDocument] = {
                "blk-1": _chunk("blk-1"),
                "blk-1#c0": _chunk("blk-1#c0"),
            }

        def delete_chunks_by_doc_id(self, doc_id: str) -> int:
            self.delete_calls.append(doc_id)
            raise AssertionError("Milvus must NOT be deleted before PG commit!")

        def delete_chunks(self, chunk_ids: Sequence[str]) -> None:
            for cid in chunk_ids:
                self.chunks.pop(cid, None)

        def list_chunk_ids_by_prefix(self, prefix: str) -> list[str]:
            return [cid for cid in self.chunks if cid.startswith(prefix)]

        def list_chunk_ids(self) -> list[str]:
            return list(self.chunks)

    class _FakeConn:
        def execute(self, *_a: Any, **_k: Any) -> None:
            return None

    def _fetchall(_c: Any, sql: str, _p: Any = None) -> list[dict[str, Any]]:
        if "FROM parsed_blocks" in sql:
            return [{"block_id": "blk-1"}]
        return []

    spy = _SpyStore()
    with (
        patch(
            "polymer_kb.sync.worker._fetchone",
            return_value={"doc_id": "doc-1", "parse_status": "ready_for_index"},
        ),
        patch("polymer_kb.sync.worker._fetchall", side_effect=_fetchall),
        patch("polymer_kb.ingestion.conflicts.enqueue_property_card_outbox"),
        patch(
            "polymer_kb.ingestion.conflicts.reconcile_conflict_groups_and_partition",
            return_value=type("_S", (), {"touched_cards": set()})(),
        ),
    ):
        res = retire_document_for_deletion(_FakeConn(), "doc-1", index_store=spy)  # type: ignore[arg-type]

    assert res["immediate_deleted_v2_chunks"] == 0
    assert spy.delete_calls == []
    assert "blk-1" in spy.chunks and "blk-1#c0" in spy.chunks

    # Once PG commits, outbox worker DELETE cleans parent and children cleanly.
    worker = MilvusSyncWorker("postgresql://u:p@localhost/db", spy, lambda t: [[0.0] * 1024 for _ in t])  # type: ignore[arg-type]
    worker._cached_is_v2 = True
    worker._execute_plans_remote(
        [
            _ChunkPlan(
                action="delete_parsed",
                folded=1,
                chunk_id="blk-1",
                doc_id="doc-1",
                max_seq=1,
                seq_ids=(1,),
                chunk=None,
            )
        ]
    )
    assert spy.chunks == {}
