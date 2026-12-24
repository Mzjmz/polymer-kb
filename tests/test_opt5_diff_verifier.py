"""OPT-5.1: offline tests for diff-based Stage-2 claim verification."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.query.answerer import (
    _DIFF_VERIFIER_SYSTEM_PROMPT,
    _SYSTEM_PROMPT,
    ABSTAIN_TEXT,
    apply_verification_diff,
    dashscope_answer_verifier,
    segment_draft_for_verification,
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

_QUERY = "进料速率如何影响 SME？"
_PASSAGES = [
    {
        "doc_id": "doc-b",
        "block_id": "block-b",
        "page_no": 3,
        "citation_tag": "[doc-b|block-b|p.3]",
        "evidence_role": "literature_text",
        "body_text": "Excessive feed rate lowers SME. Screw speed raises shear heating.",
        "can_promote_numbers_as_verified_fact": False,
    },
    {
        "doc_id": "doc-c",
        "block_id": "block-c",
        "page_no": 5,
        "citation_tag": "[doc-c|block-c|p.5]",
        "evidence_role": "literature_text",
        "body_text": "PA66 showed lower tensile strength at elevated humidity.",
        "can_promote_numbers_as_verified_fact": False,
    },
]


def _chat(content: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={"choices": [{"message": {"role": "assistant", "content": content}}]},
    )


def _client(tmp_path: Any, handler: Any) -> DashScopeClient:
    return DashScopeClient(
        tmp_path,
        api_key="sk-opt5-verifier",
        base_url="https://dashscope.test/compatible-mode/v1",
        transport=httpx.MockTransport(handler),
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


@pytest.mark.parametrize(
    "draft",
    [
        (
            "**进料速率影响：**\n"
            "- 进料速率过高会降低 SME [doc-b|block-b|p.3]。此外，螺杆转速提高会增加剪切热 [doc-b|block-b|p.3]。\n"
            "- 高湿度下 PA66 拉伸强度下降 [doc-c|block-c|p.5]；未提及模量变化 [doc-c|block-c|p.5]。\n\n"
            "**说明：**\n"
            "- 以上为文献摘录 [doc-b|block-b|p.3]。"
        ),
        (
            "In Fig. 2, excessive feed rate lowers SME [doc-b|block-b|p.3]. "
            "Shear heating increases with screw speed! [doc-b|block-b|p.3]\n"
            "  1. Measured at 3.5 wt% loading [doc-c|block-c|p.5].\n"
        ),
        "\n\n- Single trailing claim without period [doc-b|block-b|p.3]\n",
    ],
)
def test_segmenter_lossless_roundtrip_chinese_and_english(draft: str) -> None:
    segments = segment_draft_for_verification(draft)
    assert segments
    assert [seg.seg_id for seg in segments] == [f"S{i}" for i in range(1, len(segments) + 1)]
    rebuilt = "".join(f"{seg.leading}{seg.text}{seg.trailing}" for seg in segments)
    assert rebuilt == draft
    # Citation tags and Fig. abbreviations must never be split apart.
    for seg in segments:
        assert seg.text.count("[") == seg.text.count("]")
    assert apply_verification_diff(draft, segments, {"verdict": "pass", "edits": []}) == draft


def test_segmenter_attaches_trailing_citation_tags_to_same_sentence() -> None:
    draft = "Claim one. [doc-b|block-b|p.3] Claim two。[doc-c|block-c|p.5] Claim three [doc-c|block-c|p.5]."
    segments = segment_draft_for_verification(draft)
    assert len(segments) == 3
    assert segments[0].text == "Claim one. [doc-b|block-b|p.3]"
    assert segments[1].text == "Claim two。[doc-c|block-c|p.5]"
    assert segments[2].text == "Claim three [doc-c|block-c|p.5]."


def test_dashscope_answer_verifier_pass_sends_json_mode_and_caches(tmp_path: Any) -> None:
    draft = (
        "- 进料速率过高会降低 SME [doc-b|block-b|p.3]。\n"
        "- 高湿度下 PA66 拉伸强度下降 [doc-c|block-c|p.5]。"
    )
    calls = {"n": 0}
    seen_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = json.loads(request.read().decode("utf-8"))
        seen_bodies.append(body)
        return _chat('{"verdict":"pass","edits":[]}')

    with _client(tmp_path, handler) as client:
        verify = dashscope_answer_verifier(client)
        first = verify(_QUERY, _PASSAGES, draft)
        second = verify(_QUERY, _PASSAGES, draft)

    assert first == second == draft
    assert calls["n"] == 1
    body = seen_bodies[0]
    assert body["temperature"] == 0
    assert body["response_format"] == {"type": "json_object"}
    user_msg = body["messages"][1]["content"]
    assert "Draft Answer:" in user_msg
    assert "S1: 进料速率过高会降低 SME [doc-b|block-b|p.3]。" in user_msg
    assert "S2: 高湿度下 PA66 拉伸强度下降 [doc-c|block-c|p.5]。" in user_msg
    cache_files = list((tmp_path / "extraction").rglob("*.json"))
    assert len(cache_files) == 1
    cached = json.loads(cache_files[0].read_text(encoding="utf-8"))
    assert cached["prompt_version"] == "answer-verify-v7"
    assert cached["temperature"] == 0


def test_dashscope_answer_verifier_patch_replaces_and_drops_segments(tmp_path: Any) -> None:
    draft = (
        "**结论：**\n"
        "- 提高进料速率会显著提高 SME [doc-b|block-b|p.3]。\n"
        "- 高湿度下 PA66 拉伸强度下降 [doc-c|block-c|p.5]。\n"
        "- 这是未经引用的总结句。"
    )
    patch_payload = json.dumps(
        {
            "verdict": "patch",
            "edits": [
                {
                    "id": "S2",
                    "action": "replace",
                    "text": "- 过高的进料速率会降低 SME [doc-b|block-b|p.3]。",
                },
                {"id": "S4", "action": "drop"},
            ],
        },
        ensure_ascii=False,
    )

    with _client(tmp_path, lambda _req: _chat(patch_payload)) as client:
        verify = dashscope_answer_verifier(client)
        result = verify(_QUERY, _PASSAGES, draft)

    expected = (
        "**结论：**\n"
        "- 过高的进料速率会降低 SME [doc-b|block-b|p.3]。\n"
        "- 高湿度下 PA66 拉伸强度下降 [doc-c|block-c|p.5]。"
    )
    assert result == expected
    assert "- - " not in result


def test_drop_first_sentence_on_bullet_line_preserves_bullet_and_clears_across_newline() -> None:
    same_line = "- Unsupported [doc-b|block-b|p.3]。Kept [doc-c|block-c|p.5]。"
    segments = segment_draft_for_verification(same_line)
    patched = apply_verification_diff(
        same_line,
        segments,
        {"verdict": "patch", "edits": [{"id": "S1", "action": "drop"}]},
    )
    assert patched == "- Kept [doc-c|block-c|p.5]。"

    two_lines = (
        "- Drop one [doc-b|block-b|p.3]。Drop two [doc-b|block-b|p.3]。\n"
        "Plain paragraph [doc-c|block-c|p.5]。"
    )
    segs2 = segment_draft_for_verification(two_lines)
    patched2 = apply_verification_diff(
        two_lines,
        segs2,
        {
            "verdict": "patch",
            "edits": [
                {"id": "S1", "action": "drop"},
                {"id": "S2", "action": "drop"},
            ],
        },
    )
    assert patched2 == "Plain paragraph [doc-c|block-c|p.5]。"


def test_abstain_verdict_and_drop_all_abstain_via_synthesize(tmp_path: Any) -> None:
    draft = "Unsupported claim [doc-b|block-b|p.3]."

    def synthesize(query: str, passages: Sequence[Mapping[str, Any]]) -> str:
        return draft

    with _client(tmp_path / "a", lambda _req: _chat('{"verdict":"abstain","edits":[]}')) as client:
        answer = synthesize_grounded_answer(
            _response("B", mechanism=[_evidence()]),
            synthesize_fn=synthesize,
            verify_fn=dashscope_answer_verifier(client),
        )
    assert answer.abstained is True
    assert answer.abstention_reason == "insufficient_evidence"
    assert answer.answer_text == ABSTAIN_TEXT
    assert answer.citations == []

    drop_all = '{"verdict":"patch","edits":[{"id":"S1","action":"drop"}]}'
    with _client(tmp_path / "b", lambda _req: _chat(drop_all)) as client:
        dropped = synthesize_grounded_answer(
            _response("B", mechanism=[_evidence()]),
            synthesize_fn=synthesize,
            verify_fn=dashscope_answer_verifier(client),
        )
    assert dropped.abstained is True
    assert dropped.abstention_reason == "insufficient_evidence"
    assert dropped.answer_text == ABSTAIN_TEXT


def test_malformed_json_unknown_verdict_unknown_id_and_exception_fallback(tmp_path: Any) -> None:
    draft = "Excessive feed rate lowers SME [doc-b|block-b|p.3]."

    # 1. Non-JSON plain text falls back to draft without crashing.
    with _client(tmp_path / "plain", lambda _req: _chat("not json at all")) as client:
        assert dashscope_answer_verifier(client)(_QUERY, _PASSAGES, draft) == draft

    # 2. Non-JSON containing ABSTAIN_TEXT abstains safely.
    with _client(tmp_path / "abs", lambda _req: _chat(ABSTAIN_TEXT)) as client:
        assert dashscope_answer_verifier(client)(_QUERY, _PASSAGES, draft) == ABSTAIN_TEXT

    # 3. Unknown verdict returns draft unchanged.
    with _client(tmp_path / "unk", lambda _req: _chat('{"verdict":"maybe","edits":[]}')) as client:
        assert dashscope_answer_verifier(client)(_QUERY, _PASSAGES, draft) == draft

    # 4. Unknown segment IDs and malformed edit entries are ignored gracefully.
    noisy_patch = json.dumps(
        {
            "verdict": "patch",
            "edits": [
                "not-a-dict",
                {"id": "S99", "action": "drop"},
                {"id": "S1", "action": "replace", "text": "   "},
                {"id": "S1", "action": "noop"},
            ],
        }
    )
    with _client(tmp_path / "noisy", lambda _req: _chat(noisy_patch)) as client:
        assert dashscope_answer_verifier(client)(_QUERY, _PASSAGES, draft) == draft

    # 5. Fenced JSON content with parsed_json=None still parses cleanly.
    class _FencedClient:
        def extract_structured(self, *_args: Any, **_kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(
                parsed_json=None,
                content='```json\n{"verdict":"patch","edits":[{"id":"S1","action":"replace","text":"Lower SME [doc-b|block-b|p.3]."}]}\n```',
            )

    fenced = dashscope_answer_verifier(_FencedClient())(_QUERY, _PASSAGES, draft)  # type: ignore[arg-type]
    assert fenced == "Lower SME [doc-b|block-b|p.3]."

    # 6. Verifier exception preserves Stage-1 draft and citations.
    def boom(_query: str, _passages: Sequence[Mapping[str, Any]], _draft: str) -> str:
        raise RuntimeError("network down")

    answer = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=lambda _q, _p: draft,
        verify_fn=boom,
    )
    assert answer.abstained is False
    assert answer.answer_text == draft
    assert answer.citations[0].verified is True


def test_patch_stripping_all_citations_is_rejected_and_preserves_stage1(tmp_path: Any) -> None:
    draft = "Excessive feed rate lowers SME [doc-b|block-b|p.3]."
    bad_patch = json.dumps(
        {
            "verdict": "patch",
            "edits": [{"id": "S1", "action": "replace", "text": "Excessive feed rate lowers SME."}],
        }
    )
    with _client(tmp_path, lambda _req: _chat(bad_patch)) as client:
        answer = synthesize_grounded_answer(
            _response("B", mechanism=[_evidence()]),
            synthesize_fn=lambda _q, _p: draft,
            verify_fn=dashscope_answer_verifier(client),
        )
    assert answer.abstained is False
    assert answer.answer_text == draft
    assert len(answer.citations) == 1
    assert answer.citations[0].verified is True
    assert answer.citations[0].block_id == "block-b"


def test_mode_a_never_calls_synthesizer_or_verifier() -> None:
    def boom(*_args: Any, **_kwargs: Any) -> str:
        raise AssertionError("Mode A must not call synthesizer or verifier")

    answer = synthesize_grounded_answer(
        _response("A", gated=_gated(), query="70G33L 的拉伸强度是多少？"),
        synthesize_fn=boom,
        verify_fn=boom,  # type: ignore[arg-type]
    )
    assert answer.abstained is False
    assert "[doc-a|block-a|p.4]" in answer.answer_text
    assert answer.mechanism_answer_text is None


def test_trailing_abstain_disclaimer_preserves_valid_cited_answer() -> None:
    draft = (
        "- Excessive feed rate lowers SME [doc-b|block-b|p.3].\n"
        f"- No passage describes co-networking; such details are {ABSTAIN_TEXT}."
    )
    answer = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=lambda _q, _p: draft,
        verify_fn=None,
    )
    assert answer.abstained is False
    assert answer.answer_text == "- Excessive feed rate lowers SME [doc-b|block-b|p.3]."
    assert ABSTAIN_TEXT not in answer.answer_text
    assert len(answer.citations) == 1
    assert answer.citations[0].verified is True

    # Verifier response containing a trailing ABSTAIN_TEXT disclaimer is cleaned too.
    repaired_with_disclaimer = (
        "- Excessive feed rate lowers SME [doc-b|block-b|p.3].\n"
        f"- Missing details: {ABSTAIN_TEXT}"
    )
    checked = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=lambda _q, _p: "- Excessive feed rate lowers SME [doc-b|block-b|p.3].",
        verify_fn=lambda _q, _p, _d: repaired_with_disclaimer,
    )
    assert checked.abstained is False
    assert checked.answer_text == "- Excessive feed rate lowers SME [doc-b|block-b|p.3]."
    assert ABSTAIN_TEXT not in checked.answer_text


def test_standalone_or_uncited_abstain_text_still_abstains() -> None:
    standalone = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=lambda _q, _p: f"  {ABSTAIN_TEXT}\n",
        verify_fn=None,
    )
    assert standalone.abstained is True
    assert standalone.abstention_reason == "insufficient_evidence"
    assert standalone.answer_text == ABSTAIN_TEXT

    uncited_mixed = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=lambda _q, _p: f"No evidence found.\n- Details: {ABSTAIN_TEXT}",
        verify_fn=None,
    )
    assert uncited_mixed.abstained is True
    assert uncited_mixed.abstention_reason == "insufficient_evidence"
    assert uncited_mixed.answer_text == ABSTAIN_TEXT

    bad_cited_mixed = synthesize_grounded_answer(
        _response("B", mechanism=[_evidence()]),
        synthesize_fn=lambda _q, _p: f"Guess [missing|nope|p.9].\n- Details: {ABSTAIN_TEXT}",
        verify_fn=None,
    )
    assert bad_cited_mixed.abstained is True
    assert bad_cited_mixed.abstention_reason == "insufficient_evidence"
    assert bad_cited_mixed.answer_text == ABSTAIN_TEXT


def test_verifier_does_not_short_circuit_draft_with_disclaimer_substring(tmp_path: Any) -> None:
    draft = (
        "- Excessive feed rate lowers SME [doc-b|block-b|p.3].\n"
        f"- Co-networking details: {ABSTAIN_TEXT}"
    )
    drop_disclaimer = '{"verdict":"patch","edits":[{"id":"S2","action":"drop"}]}'
    calls = {"n": 0}

    def handler(_req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _chat(drop_disclaimer)

    with _client(tmp_path, handler) as client:
        result = dashscope_answer_verifier(client)(_QUERY, _PASSAGES, draft)

    assert calls["n"] == 1
    assert result == "- Excessive feed rate lowers SME [doc-b|block-b|p.3]."


def test_prompts_forbid_stylistic_rewrites_commentary_formulas_and_disclaimers() -> None:
    assert "issues-first key order" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert '{"issues":[],"verdict":"pass","edits":[]}' in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "STRICT NO STYLISTIC REWRITES" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "DO NOT rephrase, polish, reorder, or copyedit" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "STRICT NO AUDIT META-COMMENTARY" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "原文未明确指出" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "the passage does not state" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "chemical formulas or bond structures" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "numeric thresholds" in _DIFF_VERIFIER_SYSTEM_PROMPT
    assert "contrastive/concessive" in _DIFF_VERIFIER_SYSTEM_PROMPT

    assert "chemical formulas or bond structures" in _SYSTEM_PROMPT
    assert "numeric thresholds" in _SYSTEM_PROMPT
    assert "contrastive/concessive comparisons" in _SYSTEM_PROMPT
    assert f"ONLY output {ABSTAIN_TEXT} as the entire standalone response" in _SYSTEM_PROMPT
    assert "NEVER append" in _SYSTEM_PROMPT


def test_issues_first_payloads_pass_and_patch(tmp_path: Any) -> None:
    draft = (
        "- 加料量增大可提升 SME [doc-b|block-b|p.3]。\n"
        "- 高湿度下 PA66 拉伸强度下降 [doc-c|block-c|p.5]。"
    )
    with _client(
        tmp_path / "pass",
        lambda _req: _chat('{"issues":[],"verdict":"pass","edits":[]}'),
    ) as client:
        assert dashscope_answer_verifier(client)(_QUERY, _PASSAGES, draft) == draft

    patch_json = json.dumps(
        {
            "issues": ["S1: feed rate direction inverted"],
            "verdict": "patch",
            "edits": [
                {
                    "id": "S1",
                    "action": "replace",
                    "text": "加料量过大会降低 SME [doc-b|block-b|p.3]。",
                }
            ],
        },
        ensure_ascii=False,
    )
    with _client(tmp_path / "patch", lambda _req: _chat(patch_json)) as client:
        patched = dashscope_answer_verifier(client)(_QUERY, _PASSAGES, draft)
    assert patched == (
        "- 加料量过大会降低 SME [doc-b|block-b|p.3]。\n"
        "- 高湿度下 PA66 拉伸强度下降 [doc-c|block-c|p.5]。"
    )


def test_drop_last_sentence_before_next_bullet_preserves_newline() -> None:
    draft = (
        "- bullet 1 sent 1 [doc-b|block-b|p.3]。sent 2 [doc-b|block-b|p.3]。\n"
        "- bullet 2 [doc-c|block-c|p.5]。"
    )
    segments = segment_draft_for_verification(draft)
    assert [seg.seg_id for seg in segments] == ["S1", "S2", "S3"]
    patched = apply_verification_diff(
        draft,
        segments,
        {"issues": ["S2: unsupported"], "verdict": "patch", "edits": [{"id": "S2", "action": "drop"}]},
    )
    assert patched == (
        "- bullet 1 sent 1 [doc-b|block-b|p.3]。\n"
        "- bullet 2 [doc-c|block-c|p.5]。"
    )
    assert "。- bullet 2" not in (patched or "")

    # Dropping bullet 1 entirely must not add a leading blank line before bullet 2.
    drop_first_bullet = apply_verification_diff(
        draft,
        segments,
        {
            "verdict": "patch",
            "edits": [
                {"id": "S1", "action": "drop"},
                {"id": "S2", "action": "drop"},
            ],
        },
    )
    assert drop_first_bullet == "- bullet 2 [doc-c|block-c|p.5]。"

    # Dropping middle bullet between kept bullets must not insert an extra blank line.
    three_bullets = "- a [doc-b|block-b|p.3]。\n- b [doc-b|block-b|p.3]。\n- c [doc-c|block-c|p.5]。"
    segs3 = segment_draft_for_verification(three_bullets)
    drop_mid = apply_verification_diff(
        three_bullets,
        segs3,
        {"verdict": "patch", "edits": [{"id": "S2", "action": "drop"}]},
    )
    assert drop_mid == "- a [doc-b|block-b|p.3]。\n- c [doc-c|block-c|p.5]。"


def test_apply_verification_diff_cleans_orphan_punctuation_and_citation_only_lines() -> None:
    # Dropping S1 leaves a bullet containing only punctuation ("- 。").
    punct_draft = (
        "- Unsupported [doc-b|block-b|p.3]。\n"
        "- Kept [doc-c|block-c|p.5]。"
    )
    punct_segs = segment_draft_for_verification(punct_draft)
    # Replace S1 with pure punctuation, simulating a drop leaving "- 。".
    assert (
        apply_verification_diff(
            punct_draft,
            punct_segs,
            {"verdict": "patch", "edits": [{"id": "S1", "action": "replace", "text": "。"}]},
        )
        == "- Kept [doc-c|block-c|p.5]。"
    )

    # Orphan bullet with leading punctuation and citation only ("- ；[doc|block|p.6]。").
    orphan_cite_draft = (
        "- 第一句 [doc-b|block-b|p.3]；[doc-c|block-c|p.5]。\n"
        "- 保留句 [doc-c|block-c|p.5]。"
    )
    orphan_segs = segment_draft_for_verification(orphan_cite_draft)
    assert (
        apply_verification_diff(
            orphan_cite_draft,
            orphan_segs,
            {"verdict": "patch", "edits": [{"id": "S1", "action": "drop"}]},
        )
        == "- 保留句 [doc-c|block-c|p.5]。"
    )

    # Leading orphan punctuation before valid text after bullet marker is stripped.
    leading_draft = (
        "- 占位 [doc-b|block-b|p.3]。\n"
        "- ；高湿度下 PA66 拉伸强度下降 [doc-c|block-c|p.5]。\n"
        "• , Lower SME at high feed rate [doc-b|block-b|p.3]."
    )
    leading_segs = segment_draft_for_verification(leading_draft)
    assert (
        apply_verification_diff(
            leading_draft,
            leading_segs,
            {"verdict": "patch", "edits": [{"id": "S1", "action": "drop"}]},
        )
        == (
            "- 高湿度下 PA66 拉伸强度下降 [doc-c|block-c|p.5]。\n"
            "• Lower SME at high feed rate [doc-b|block-b|p.3]."
        )
    )

    # Paired trailing punctuation ("；。", "，。", ";.") collapses cleanly without touching
    # decimals, ranges, or [doc|block|p.N] citation tags.
    paired_draft = (
        "- 强度为 185.5 MPa（范围 10–20 °C）[doc-b|block-b|p.3]；\n"
        "- 占位 [doc-c|block-c|p.5]。"
    )
    paired_segs = segment_draft_for_verification(paired_draft)
    assert (
        apply_verification_diff(
            paired_draft,
            paired_segs,
            {
                "verdict": "patch",
                "edits": [
                    {
                        "id": "S1",
                        "action": "replace",
                        "text": "强度为 185.5 MPa（范围 10–20 °C）[doc-b|block-b|p.3]；。",
                    },
                    {"id": "S2", "action": "replace", "text": "Range 0.5-1.2 mm [doc-c|block-c|p.5];."},
                ],
            },
        )
        == (
            "- 强度为 185.5 MPa（范围 10–20 °C）[doc-b|block-b|p.3]。\n"
            "- Range 0.5-1.2 mm [doc-c|block-c|p.5]."
        )
    )

    # Pure punctuation line after dropping the only supported line abstains cleanly.
    all_orphan = "- 。"
    all_segs = segment_draft_for_verification(all_orphan)
    assert (
        apply_verification_diff(
            all_orphan,
            all_segs,
            {"verdict": "patch", "edits": [{"id": "S1", "action": "replace", "text": "；[doc-b|block-b|p.3]。"}]},
        )
        == ABSTAIN_TEXT
    )

    # Untouched draft (pass or empty/no-op edits) must stay byte-for-byte identical.
    untouched = "- ；[doc-b|block-b|p.3]。\n\n\n- 。"
    untouched_segs = segment_draft_for_verification(untouched)
    assert apply_verification_diff(untouched, untouched_segs, {"verdict": "pass", "edits": []}) == untouched
    assert (
        apply_verification_diff(untouched, untouched_segs, {"verdict": "patch", "edits": [{"id": "S99", "action": "drop"}]})
        == untouched
    )
