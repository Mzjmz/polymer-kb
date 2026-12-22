"""Wave 7A Track 4 tests: Windows cache race hardening, verifier warnings, and noise filters."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest

from polymer_kb.clients import dashscope as dashscope_mod
from polymer_kb.clients.dashscope import DashScopeClient, DashScopeError
from polymer_kb.query.answerer import (
    _synthesize_mechanism,
    dashscope_answer_verifier,
    synthesize_grounded_answer,
)
from polymer_kb.query.models import (
    CellCitation,
    ConditionBucketGroup,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
)
from polymer_kb.query.retriever import EvidenceItem, QueryResponse, is_literature_noise_hit
from polymer_kb.query.router import RouteDecision
from polymer_kb.sync.milvus_store import SearchHit

_KEY = "a" * 64
_QUERY = "进料速率如何影响 SME？"
_DRAFT = "Excessive feed rate lowers SME [doc-b|block-b|p.3]."


def _record(cache_key: str = _KEY, content: str = '{"ok":true}') -> dict[str, Any]:
    return {
        "cache_key": cache_key,
        "model_id": "qwen-plus",
        "prompt_version": "p1",
        "schema_version": "s1",
        "temperature": 0,
        "payload": {"content": content, "parsed_json": {"ok": True}},
        "usage": None,
        "cached_at": "2026-12-22T00:00:00+00:00",
    }


def _route(mode: str) -> RouteDecision:
    return RouteDecision(
        mode=mode,  # type: ignore[arg-type]
        triggered_mode_a=mode == "A",
        trigger_reasons=() if mode == "B" else ("grade",),
        has_mechanism_intent=mode != "A",
        routing_enabled=True,
    )


def _evidence(**overrides: Any) -> EvidenceItem:
    data: dict[str, Any] = {
        "chunk_id": "block-b",
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "evidence_role": "literature_text",
        "can_promote_numbers_as_verified_fact": False,
        "doc_id": "doc-b",
        "block_id": "block-b",
        "doc_type": "PAPER",
        "polymer_family": "PLA",
        "canonical_grade": "",
        "page_no": 3,
        "bbox_json": "[]",
        "trust_level": "model_extracted",
        "scope_tag": "public",
        "header_context": "SME",
        "body_text": "Excessive feed rate lowers SME.",
        "footnote_text": "",
        "searchable_text": "Excessive feed rate lowers SME.",
        "retrieval_score": 0.8,
        "rerank_score": 0.9,
        "channels": ("bm25",),
    }
    data.update(overrides)
    return EvidenceItem(**data)


def _gated() -> GatedQueryResult:
    fact = GatedPropertyFact(
        prop_id="prop-tensile",
        doc_id="doc-a",
        doc_revision="v1",
        block_id="block-a",
        grade_id="grade-a",
        canonical_grade="70G33L",
        polymer_family="PA66",
        property_category="mechanical",
        property_name_std="tensile_strength",
        value_role="single",
        raw_value_str="185",
        raw_unit="MPa",
        value_relation="eq",
        si_lower=185.0,
        si_lower_inclusive=True,
        si_upper=185.0,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="MPa",
        trust_level="expert_verified",
        review_status="approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=ConditionEcho(condition_state="dry"),
        citation=CellCitation(doc_id="doc-a", block_id="block-a", evidence_page=4),
    )
    return GatedQueryResult(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=True,
        rows=[fact],
        allowed_block_ids=[fact.block_id],
        buckets=[
            ConditionBucketGroup(
                grade_id=fact.grade_id,
                canonical_grade=fact.canonical_grade,
                property_name_std=fact.property_name_std,
                value_role_bucket="single",
                conditions=fact.conditions,
                facts=[fact],
                multi_source_values=False,
            )
        ],
    )


def _response(mode: str, *, gated: GatedQueryResult | None = None) -> QueryResponse:
    return QueryResponse(
        query=_QUERY,
        route=_route(mode),
        abstained=False,
        abstention_reason=None,
        gated_structured_facts=gated,
        supplementary_context=[],
        mechanism_context=[_evidence()],
    )


def _hit(**overrides: Any) -> SearchHit:
    data: dict[str, Any] = {
        "chunk_id": "chunk-1",
        "score": 0.5,
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "doc_id": "doc-1",
        "block_id": "doc-1_p1_text_abc",
        "doc_type": "PAPER",
        "polymer_family": "MULTI",
        "canonical_grade": "",
        "page_no": 1,
        "bbox_json": "[]",
        "trust_level": "raw_fact",
        "is_searchable": True,
        "scope_tag": "public",
        "header_context": "Results",
        "body_text": "Annealing increases crystallinity.",
        "footnote_text": "",
        "searchable_text": "body",
        "exact_tokens": "",
        "channels": ("dense",),
    }
    data.update(overrides)
    return SearchHit(**data)


def test_atomic_write_text_retries_transient_permission_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "extraction" / f"{_KEY}.json"
    real_replace = os.replace
    attempts = {"n": 0}
    sleeps: list[float] = []

    def flaky_replace(src: Any, dst: Any) -> None:
        attempts["n"] += 1
        if attempts["n"] <= 2:
            raise PermissionError("sharing violation")
        real_replace(src, dst)

    monkeypatch.setattr(dashscope_mod.os, "replace", flaky_replace)
    monkeypatch.setattr(dashscope_mod.time, "sleep", sleeps.append)

    dashscope_mod._atomic_write_text(target, '{"ok":true}\n')
    assert attempts["n"] == 3
    assert len(sleeps) == 2
    assert all(0.01 <= delay <= 0.16 for delay in sleeps)
    assert target.read_text(encoding="utf-8") == '{"ok":true}\n'
    assert list(target.parent.glob("*.tmp")) == []


def test_atomic_write_text_cleans_temp_file_after_retry_exhaustion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "extraction" / f"{_KEY}.json"
    attempts = {"n": 0}
    sleeps: list[float] = []

    def always_denied(_src: Any, _dst: Any) -> None:
        attempts["n"] += 1
        raise PermissionError("access denied")

    monkeypatch.setattr(dashscope_mod.os, "replace", always_denied)
    monkeypatch.setattr(dashscope_mod.time, "sleep", sleeps.append)

    with pytest.raises(PermissionError):
        dashscope_mod._atomic_write_text(target, '{"ok":true}\n')
    assert attempts["n"] == dashscope_mod._CACHE_IO_MAX_ATTEMPTS
    assert len(sleeps) == dashscope_mod._CACHE_IO_MAX_ATTEMPTS - 1
    assert not target.exists()
    assert list(target.parent.glob("*.tmp")) == []


def test_load_retries_permission_error_and_rejects_corrupt_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = DashScopeClient(tmp_path, offline_replay_only=True)
    record = _record()
    stored = client._store("extraction", record)
    cache_path = client._cache_path("extraction", _KEY)
    real_read_text = Path.read_text
    attempts = {"n": 0}
    sleeps: list[float] = []

    def flaky_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == cache_path:
            attempts["n"] += 1
            if attempts["n"] <= 2:
                raise PermissionError("temporarily locked")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    monkeypatch.setattr(dashscope_mod.time, "sleep", sleeps.append)

    try:
        loaded = client._load("extraction", _KEY)
        assert loaded == stored
        assert attempts["n"] == 3
        assert len(sleeps) == 2

        monkeypatch.setattr(Path, "read_text", real_read_text)
        cache_path.write_text("{broken json", encoding="utf-8")
        with pytest.raises(DashScopeError, match="corrupt cache file"):
            client._load("extraction", _KEY)
    finally:
        client.close()


def test_cache_io_is_thread_safe_under_16_concurrent_workers(tmp_path: Path) -> None:
    client = DashScopeClient(tmp_path, offline_replay_only=True)
    try:
        client._store("extraction", _record(content='{"worker":0}'))

        def worker(idx: int) -> dict[str, Any] | None:
            for step in range(8):
                client._store("extraction", _record(content=json.dumps({"worker": idx, "step": step})))
                loaded = client._load("extraction", _KEY)
                assert loaded is not None
                assert loaded["cache_key"] == _KEY
                assert isinstance(loaded["payload"], dict)
            return client._load("extraction", _KEY)

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
            results = list(pool.map(worker, range(16)))
        assert len(results) == 16
        assert all(item is not None for item in results)
        assert list((tmp_path / "extraction").glob("*.tmp")) == []
    finally:
        client.close()


@pytest.mark.parametrize("mode", ["B", "C"])
def test_verifier_exception_adds_fallback_warning(mode: str) -> None:
    response = _response(mode, gated=_gated() if mode == "C" else None)

    def synthesize(_q: str, _p: Sequence[Mapping[str, Any]]) -> str:
        return _DRAFT

    def explode(_q: str, _p: Sequence[Mapping[str, Any]], _d: str) -> str:
        raise RuntimeError("verifier down")

    mech = _synthesize_mechanism(response, synthesize, explode)
    assert mech.abstained is False
    assert mech.text == _DRAFT
    assert mech.warnings == ("answer_verification_fallback",)

    answer = synthesize_grounded_answer(response, synthesize_fn=synthesize, verify_fn=explode)
    assert answer.abstained is False
    assert answer.mechanism_answer_text == _DRAFT
    assert "answer_verification_fallback" in answer.warnings
    if mode == "C":
        assert "multi_condition_bucket_warning" in answer.warnings


@pytest.mark.parametrize("mode", ["B", "C"])
def test_verifier_stripping_citations_adds_citation_guard_warning(mode: str) -> None:
    response = _response(mode, gated=_gated() if mode == "C" else None)

    def synthesize(_q: str, _p: Sequence[Mapping[str, Any]]) -> str:
        return _DRAFT

    def strip_tags(_q: str, _p: Sequence[Mapping[str, Any]], _d: str) -> str:
        return "Excessive feed rate lowers SME."

    mech = _synthesize_mechanism(response, synthesize, strip_tags)
    assert mech.abstained is False
    assert mech.text == _DRAFT
    assert mech.warnings == ("answer_verification_citation_guard_fallback",)

    answer = synthesize_grounded_answer(response, synthesize_fn=synthesize, verify_fn=strip_tags)
    assert answer.abstained is False
    assert answer.mechanism_answer_text == _DRAFT
    assert answer.citations[-1].verified is True
    assert "answer_verification_citation_guard_fallback" in answer.warnings
    if mode == "C":
        assert "multi_condition_bucket_warning" in answer.warnings


def test_dashscope_answer_verifier_logs_warning_on_malformed_json(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": "not json"}}]},
        )

    client = DashScopeClient(
        tmp_path,
        api_key="sk-wave7a",
        base_url="https://dashscope.test/compatible-mode/v1",
        transport=httpx.MockTransport(handler),
    )
    passages = [
        {
            "doc_id": "doc-b",
            "block_id": "block-b",
            "page_no": 3,
            "evidence_role": "literature_text",
            "body_text": "Excessive feed rate lowers SME.",
            "can_promote_numbers_as_verified_fact": False,
        }
    ]
    try:
        with caplog.at_level(logging.WARNING, logger="polymer_kb.query.answerer"):
            result = dashscope_answer_verifier(client)(_QUERY, passages, _DRAFT)
    finally:
        client.close()

    assert result == _DRAFT
    assert any("unparseable payload" in rec.message for rec in caplog.records)


@pytest.mark.parametrize("mode", ["B", "C"])
@pytest.mark.parametrize(
    "verifier_content",
    ["not json", '{"verdict":"maybe","edits":[]}'],
)
def test_dashscope_answer_verifier_fallback_surfaces_warning(
    tmp_path: Path,
    mode: str,
    verifier_content: str,
) -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": verifier_content}}]},
        )

    response = _response(mode, gated=_gated() if mode == "C" else None)
    client = DashScopeClient(
        tmp_path,
        api_key="sk-wave7a",
        base_url="https://dashscope.test/compatible-mode/v1",
        transport=httpx.MockTransport(handler),
    )
    try:
        answer = synthesize_grounded_answer(
            response,
            synthesize_fn=lambda _q, _p: _DRAFT,
            verify_fn=dashscope_answer_verifier(client),
        )
    finally:
        client.close()

    assert answer.abstained is False
    assert answer.mechanism_answer_text == _DRAFT
    assert "answer_verification_fallback" in answer.warnings
    if mode == "C":
        assert "multi_condition_bucket_warning" in answer.warnings


def test_dashscope_answer_verifier_fallback_flag_resets_on_clean_pass(tmp_path: Path) -> None:
    contents = iter(["not json", '{"issues":[],"verdict":"pass","edits":[]}'])

    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": next(contents)}}]},
        )

    client = DashScopeClient(
        tmp_path,
        api_key="sk-wave7a",
        base_url="https://dashscope.test/compatible-mode/v1",
        transport=httpx.MockTransport(handler),
    )
    verify = dashscope_answer_verifier(client)
    try:
        first = synthesize_grounded_answer(
            _response("B"),
            synthesize_fn=lambda _q, _p: _DRAFT,
            verify_fn=verify,
        )
        second = synthesize_grounded_answer(
            _response("B"),
            synthesize_fn=lambda _q, _p: "Excessive feed rate lowers SME. [doc-b|block-b|p.3]",
            verify_fn=verify,
        )
    finally:
        client.close()

    assert "answer_verification_fallback" in first.warnings
    assert second.warnings == []


def test_is_literature_noise_hit_catches_prefixed_captions_and_mid_block_boilerplate() -> None:
    dropped = (
        "1.3.1 CD-POSS Fig. 1 Preparation process.",
        "1.3.1 Synthesis Fig. 1 Preparation process of CD-POSS.",
        "(a) pure PA66 Fig. 2 SEM micrographs of fracture surface.",
        "(a) pristine (b) modified Fig. 2 SEM micrographs of the fracture surface.",
        "■ Acknowledgments This work was funded by the National Science Foundation.",
        "5. Acknowledgments\nWe thank the characterization center.",
        "Check for updates Academic Editor: J. Doe Received: 1 May 2025 Accepted: 2 June 2025",
        "Some result text.\nAuthor Contributions: A.B. designed the experiment.",
        "Some result text.\nData Availability Statement: Available upon request.",
        "Short note.\n■ ACKNOWLEDGMENTS\nWe thank the lab.",
    )
    for body in dropped:
        assert is_literature_noise_hit(_hit(body_text=body)), body

    assert is_literature_noise_hit(
        _hit(doc_type="PATENT", body_text="1.2 Structure Fig. 1 Schematic diagram of the mold.")
    )

    kept = (
        "As shown in Figure 3, annealing increases crystallinity of the film.",
        "如图 2 所示，随着温度升高残炭率显著提高。",
        "Fig. 2 shows that the modulus increased after annealing.",
        "Our results match previous work.\nFunding was not involved in this mechanism.",
        "根据 Fig. 1 中的 DSC 曲线，PA66 在 262 °C 出现熔融峰。",
        "在 Fig. 2A 中观察到明显相分离现象。",
        "Results in Fig. 3 (a) and (b) were measured at 23 °C according to ISO 527.",
        "Refer to Fig. 2 For comparison, pure PA66 has a Tm of 262 C.",
        "Comparing Table 1 and Fig. 2 Tensile strength of PA66-GF30 was 152 MPa at 23 °C.",
        "The morphology of PA66/GF30 in Fig. 5 (SEM) consists of well-dispersed fibers.",
    )
    for body in kept:
        assert not is_literature_noise_hit(_hit(body_text=body)), body

    assert not is_literature_noise_hit(
        _hit(block_type="table", body_text="1.3.1 CD-POSS Fig. 1 Preparation process.")
    )
    assert not is_literature_noise_hit(
        _hit(doc_type="TDS", body_text="Funding\nSupplier note.")
    )
