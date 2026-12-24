"""OPT-4.3b: offline two-stage grounded claim verification."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
import pytest

from polymer_kb.api.schemas import AnswerRequest
from polymer_kb.api.service import PolymerKBService
from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.query.answerer import (
    ABSTAIN_TEXT,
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
from polymer_kb.query.retriever import EvidenceItem, QueryResponse
from polymer_kb.query.router import RouteDecision

_DRAFT = "Increasing feed rate increases SME [doc-b|block-b|p.3]."
_REPAIRED = "Excessive feed rate lowers SME [doc-b|block-b|p.3]."
_QUERY = "进料速率如何影响 SME？"


def _chat(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"role": "assistant", "content": content}}]},
    )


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


def _response(
    mode: str,
    *,
    mechanism: list[EvidenceItem] | None = None,
    gated: GatedQueryResult | None = None,
    query: str = _QUERY,
) -> QueryResponse:
    return QueryResponse(
        query=query,
        route=_route(mode),
        abstained=False,
        abstention_reason=None,
        gated_structured_facts=gated,
        supplementary_context=[],
        mechanism_context=list(mechanism or []),
    )


def _fact() -> GatedPropertyFact:
    return GatedPropertyFact(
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


def _gated() -> GatedQueryResult:
    fact = _fact()
    return GatedQueryResult(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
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


class _FakeRetriever:
    def __init__(self, response: QueryResponse) -> None:
        self.response = response
        self.queries = 0

    def query(self, _query_text: str, **_kwargs: Any) -> QueryResponse:
        self.queries += 1
        return self.response


def _draft(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
    assert query == _QUERY
    assert passages and passages[0]["body_text"] == "Excessive feed rate lowers SME."
    return _DRAFT


def test_dashscope_answer_verifier_caches_draft_passages_and_query(tmp_path: Any) -> None:
    calls = {"n": 0}
    bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = request.read().decode("utf-8")
        bodies.append(body)
        assert '"temperature":0' in body or '"temperature": 0' in body
        assert '"response_format"' in body
        return _chat(
            json.dumps(
                {
                    "verdict": "patch",
                    "edits": [{"id": "S1", "action": "replace", "text": _REPAIRED}],
                }
            )
        )

    client = DashScopeClient(
        tmp_path,
        api_key="sk-opt4-verifier",
        base_url="https://dashscope.test/compatible-mode/v1",
        transport=httpx.MockTransport(handler),
    )
    verify = dashscope_answer_verifier(client)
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
        first = verify(_QUERY, passages, _DRAFT)
        second = verify(_QUERY, passages, _DRAFT)
        verify(_QUERY, passages, "A different unsupported ranking [doc-b|block-b|p.3].")
    finally:
        client.close()

    assert first == second == _REPAIRED
    assert calls["n"] == 2
    user_text = bodies[0]
    assert _QUERY in user_text
    assert _DRAFT in user_text
    assert "Draft Answer:" in user_text
    assert "[doc-b|block-b|p.3]" in user_text
    assert "Excessive feed rate lowers SME." in user_text
    assert "screw speed" in user_text
    cache_files = list((tmp_path / "extraction").rglob("*.json"))
    assert len(cache_files) == 2
    versions = {json.loads(path.read_text(encoding="utf-8"))["prompt_version"] for path in cache_files}
    assert versions == {"answer-verify-v7"}
    temperatures = {json.loads(path.read_text(encoding="utf-8"))["temperature"] for path in cache_files}
    assert temperatures == {0}


def test_verify_fn_none_keeps_single_pass_behavior() -> None:
    answer = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=_draft,
        verify_fn=None,
    )
    assert answer.abstained is False
    assert answer.answer_text == _DRAFT
    assert answer.mechanism_answer_text == _DRAFT
    assert len(answer.citations) == 1
    assert answer.citations[0].verified is True
    assert answer.citations[0].doc_id == "doc-b"
    assert answer.citations[0].block_id == "block-b"
    assert answer.citations[0].page_no == 3


def test_verify_fn_replaces_unfaithful_draft_and_keeps_citations() -> None:
    seen: dict[str, Any] = {}

    def verify(query: str, passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        seen["query"] = query
        seen["draft"] = draft
        seen["body"] = passages[0]["body_text"]
        return _REPAIRED

    answer = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=_draft,
        verify_fn=verify,
    )
    assert seen == {
        "query": _QUERY,
        "draft": _DRAFT,
        "body": "Excessive feed rate lowers SME.",
    }
    assert answer.abstained is False
    assert answer.answer_text == _REPAIRED
    assert answer.mechanism_answer_text == _REPAIRED
    assert [(item.doc_id, item.block_id, item.page_no, item.verified) for item in answer.citations] == [
        ("doc-b", "block-b", 3, True)
    ]


def test_verify_fn_abstain_text_abstains() -> None:
    def verify(query: str, passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        return ABSTAIN_TEXT

    answer = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=_draft,
        verify_fn=verify,
    )
    assert answer.abstained is True
    assert answer.abstention_reason == "insufficient_evidence"
    assert answer.answer_text == ABSTAIN_TEXT
    assert answer.citations == []

    def blank(query: str, passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        return "  \n"

    empty = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=_draft,
        verify_fn=blank,
    )
    assert empty.abstained is True
    assert empty.abstention_reason == "insufficient_evidence"


def test_verifier_exception_or_broken_citations_fall_back_to_stage1() -> None:
    def explode(query: str, passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        raise RuntimeError("verifier glitch")

    raised = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=_draft,
        verify_fn=explode,
    )
    assert raised.abstained is False
    assert raised.answer_text == _DRAFT
    assert raised.citations[0].verified is True

    def corrupt(query: str, passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        return "Thermal stability improves the interface [missing|nope|p.9]."

    fallback = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=_draft,
        verify_fn=corrupt,
    )
    assert fallback.abstained is False
    assert fallback.answer_text == _DRAFT
    assert [item.verified for item in fallback.citations] == [True]
    assert fallback.citations[0].block_id == "block-b"

    def drop_tags(query: str, passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        return "Excessive feed rate lowers SME."

    untagged = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=_draft,
        verify_fn=drop_tags,
    )
    assert untagged.answer_text == _DRAFT
    assert untagged.citations[0].verified is True


def test_mode_a_never_calls_verify_fn() -> None:
    def boom(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError("Mode A must not call verify_fn or synthesize_fn")

    answer = synthesize_grounded_answer(
        _response("A", gated=_gated(), query="70G33L 的拉伸强度是多少？"),
        synthesize_fn=boom,
        verify_fn=boom,  # type: ignore[arg-type]
    )
    assert answer.abstained is False
    assert "[doc-a|block-a|p.4]" in answer.answer_text
    assert answer.mechanism_answer_text is None


def test_service_skips_dashscope_verifier_unless_one_is_injected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbid_client(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("injected synthesizer must not build a DashScope verifier")

    monkeypatch.setattr("polymer_kb.api.service.DashScopeClient", forbid_client)
    retriever = _FakeRetriever(_response("B", mechanism=[_evidence()]))
    service = PolymerKBService(
        retriever=retriever,  # type: ignore[arg-type]
        synthesize_fn=_draft,
    )
    assert service._resolve_answer_verifier() is None
    plain = service.answer_query(AnswerRequest(query=_QUERY))
    assert plain.abstained is False
    assert plain.answer_text == _DRAFT
    assert plain.citations[0].verified is True
    assert retriever.queries == 1

    disabled = PolymerKBService(enable_answer_verification=False)
    assert disabled._resolve_answer_verifier() is None

    def verify(query: str, passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        assert query == _QUERY
        assert draft == _DRAFT
        assert passages[0]["citation_tag"] == "[doc-b|block-b|p.3]"
        return _REPAIRED

    checked = PolymerKBService(
        retriever=_FakeRetriever(_response("B", mechanism=[_evidence()])),  # type: ignore[arg-type]
        synthesize_fn=_draft,
        answer_verifier=verify,
    )
    repaired = checked.answer_query(AnswerRequest(query=_QUERY))
    assert repaired.abstained is False
    assert repaired.answer_text == _REPAIRED
    assert repaired.mechanism_answer_text == _REPAIRED
    assert repaired.citations[0].verified is True
    assert repaired.citations[0].block_id == "block-b"
