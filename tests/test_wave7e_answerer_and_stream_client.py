"""Offline tests for Wave 7E.2 Worker 2A: stream_chat, linter, highlights, metadata."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from polymer_kb.clients.dashscope import (
    CacheMissInOfflineModeError,
    DashScopeClient,
    DashScopeError,
    DashScopeHTTPError,
    NonZeroTemperatureError,
    compute_extraction_cache_key,
)
from polymer_kb.query.answerer import (
    ABSTAIN_TEXT,
    dashscope_answer_stream_synthesizer,
    dashscope_answer_synthesizer,
    dashscope_answer_verifier,
    extract_evidence_highlights,
    lint_draft_against_passages,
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

_BASE_URL = "https://dashscope.test/compatible-mode/v1"
_MESSAGES = [
    {"role": "system", "content": "You are helpful."},
    {"role": "user", "content": "Summarize."},
]


class _ByteChunksStream(httpx.SyncByteStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    def __iter__(self) -> Iterator[bytes]:
        yield from self._chunks


def _sse_response(lines: list[str], *, status_code: int = 200) -> httpx.Response:
    body = [f"{line}\n".encode() for line in lines]
    return httpx.Response(
        status_code,
        headers={"content-type": "text/event-stream; charset=utf-8"},
        stream=_ByteChunksStream(body),
    )


def _client(
    tmp_path: Path,
    handler: Any = None,
    *,
    offline: bool = False,
    api_key: str = "sk-wave7e-test",
    max_retries: int = 2,
) -> DashScopeClient:
    return DashScopeClient(
        tmp_path,
        api_key=api_key,
        base_url=_BASE_URL,
        offline_replay_only=offline,
        transport=httpx.MockTransport(handler) if handler is not None else None,
        max_retries=max_retries,
        retry_backoff_s=0.0,
        sleep_fn=lambda _s: None,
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
        "chunk_id": "blk-1",
        "chunk_kind": "parsed_chunk",
        "block_type": "text",
        "evidence_role": "literature_text",
        "can_promote_numbers_as_verified_fact": False,
        "doc_id": "doc-1",
        "block_id": "blk-1",
        "doc_type": "PAPER",
        "polymer_family": "PA66",
        "canonical_grade": "",
        "page_no": 5,
        "bbox_json": "[]",
        "trust_level": "model_extracted",
        "scope_tag": "public",
        "header_context": "Rheology",
        "body_text": "Higher screw speed raises shear heating at 250 °C.",
        "footnote_text": "",
        "searchable_text": "Higher screw speed raises shear heating at 250 °C.",
        "retrieval_score": 0.9,
        "rerank_score": 0.92,
        "channels": ("bm25", "dense"),
    }
    data.update(overrides)
    return EvidenceItem(**data)


def _gated_result() -> GatedQueryResult:
    cond = ConditionEcho(condition_state="dry")
    fact = GatedPropertyFact(
        prop_id="prop-1",
        doc_id="doc-tds",
        doc_revision="v1",
        block_id="blk-tds",
        grade_id="grade-1",
        canonical_grade="PA66-GF30",
        polymer_family="PA66",
        property_category="mechanical",
        property_name_std="tensile_strength",
        value_role="typical",
        raw_value_str="180",
        raw_unit="MPa",
        value_relation="eq",
        si_lower=180.0,
        si_lower_inclusive=True,
        si_upper=180.0,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="MPa",
        trust_level="expert_verified",
        review_status="approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=cond,
        citation=CellCitation(doc_id="doc-tds", block_id="blk-tds", evidence_page=2),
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
                value_role_bucket="typical",
                conditions=cond,
                facts=[fact],
                multi_source_values=False,
            )
        ],
    )


def _query_response(
    mode: str,
    *,
    items: list[EvidenceItem] | None = None,
    gated: GatedQueryResult | None = None,
    query: str = "screw speed effect?",
) -> QueryResponse:
    return QueryResponse(
        query=query,
        route=_route(mode),
        abstained=False,
        abstention_reason=None,
        gated_structured_facts=gated,
        supplementary_context=[],
        mechanism_context=list(items or []),
    )


# ---------------------------------------------------------------------------
# DashScopeClient.stream_chat
# ---------------------------------------------------------------------------


def test_stream_chat_emits_tokens_and_shares_extraction_disk_cache(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content.decode("utf-8")))
        assert request.headers["accept"] == "text/event-stream"
        return _sse_response(
            [
                ": keepalive",
                "",
                'data: {"choices":[{"delta":{"content":"Hello "},"finish_reason":null}]}',
                'data: {"choices":[{"delta":{"content":"polymer "},"finish_reason":null}]}',
                (
                    'data: {"choices":[{"delta":{"content":"world."},"finish_reason":"stop"}],'
                    '"usage":{"prompt_tokens":10,"completion_tokens":3,"total_tokens":13}}'
                ),
                "data: [DONE]",
            ]
        )

    client = _client(tmp_path, handler)
    tokens: list[str] = []
    res = client.stream_chat(
        "hash-abc",
        _MESSAGES,
        "qwen-plus",
        "answer-v7",
        "answer-v7",
        on_token=tokens.append,
    )
    assert res.from_cache is False
    assert res.content == "Hello polymer world."
    assert res.usage == {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13}
    assert tokens == ["Hello ", "polymer ", "world."]
    assert len(calls) == 1
    assert calls[0]["stream"] is True
    assert calls[0]["temperature"] == 0

    # extract_structured hits the exact same disk cache with 0 HTTP calls.
    extracted = client.extract_structured(
        "hash-abc",
        _MESSAGES,
        "qwen-plus",
        "answer-v7",
        "answer-v7",
    )
    assert extracted.from_cache is True
    assert extracted.content == "Hello polymer world."
    assert len(calls) == 1

    # stream_chat cache hit replays smoothly in ~48-char chunks with 0 HTTP calls.
    replay_tokens: list[str] = []
    cached_stream = client.stream_chat(
        "hash-abc",
        _MESSAGES,
        "qwen-plus",
        "answer-v7",
        "answer-v7",
        on_token=replay_tokens.append,
    )
    assert cached_stream.from_cache is True
    assert "".join(replay_tokens) == "Hello polymer world."
    assert len(calls) == 1


def test_stream_chat_cache_replay_chunks_at_48_chars_and_respects_cancel(tmp_path: Path) -> None:
    long_text = "A" * 120

    def handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(
            [
                f'data: {{"choices":[{{"delta":{{"content":"{long_text}"}},"finish_reason":"stop"}}]}}',
                "data: [DONE]",
            ]
        )

    client = _client(tmp_path, handler)
    first = client.stream_chat("hash-long", _MESSAGES, "qwen-plus", "answer-v7", "answer-v7")
    assert first.from_cache is False

    seen: list[str] = []
    res = client.stream_chat(
        "hash-long",
        _MESSAGES,
        "qwen-plus",
        "answer-v7",
        "answer-v7",
        on_token=seen.append,
    )
    assert res.from_cache is True
    assert [len(c) for c in seen] == [48, 48, 24]

    cancel = threading.Event()
    seen_cancelled: list[str] = []

    def stop_after_one(chunk: str) -> None:
        seen_cancelled.append(chunk)
        cancel.set()

    client.stream_chat(
        "hash-long",
        _MESSAGES,
        "qwen-plus",
        "answer-v7",
        "answer-v7",
        on_token=stop_after_one,
        cancel_event=cancel,
    )
    assert len(seen_cancelled) == 1


def test_stream_chat_cancel_mid_stream_never_writes_partial_cache(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"content":"First "},"finish_reason":null}]}',
                'data: {"choices":[{"delta":{"content":"Second "},"finish_reason":null}]}',
                'data: {"choices":[{"delta":{"content":"Third"},"finish_reason":"stop"}]}',
                "data: [DONE]",
            ]
        )

    client = _client(tmp_path, handler)
    cancel = threading.Event()
    tokens: list[str] = []

    def on_token(piece: str) -> None:
        tokens.append(piece)
        if len(tokens) == 1:
            cancel.set()

    res = client.stream_chat(
        "hash-cancel",
        _MESSAGES,
        "qwen-plus",
        "answer-v7",
        "answer-v7",
        on_token=on_token,
        cancel_event=cancel,
    )
    assert res.from_cache is False
    assert res.content == "First "
    assert tokens == ["First "]

    cache_key = compute_extraction_cache_key("hash-cancel", "qwen-plus", "answer-v7", "answer-v7")
    cache_file = tmp_path / "extraction" / f"{cache_key}.json"
    assert not cache_file.exists()


def test_stream_chat_retries_before_first_token_without_duplicates(tmp_path: Path) -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, text="busy")
        if attempts == 2:
            raise httpx.TransportError("transient reset")
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"content":"OK"},"finish_reason":"stop"}]}',
                "data: [DONE]",
            ]
        )

    client = _client(tmp_path, handler, max_retries=2)
    tokens: list[str] = []
    res = client.stream_chat(
        "hash-retry",
        _MESSAGES,
        "qwen-plus",
        "answer-v7",
        "answer-v7",
        on_token=tokens.append,
    )
    assert attempts == 3
    assert res.content == "OK"
    assert tokens == ["OK"]


def test_stream_chat_http_error_redacts_secret(tmp_path: Path) -> None:
    secret = "sk-super-secret-7e"

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"Invalid key {secret}")

    client = _client(tmp_path, handler, api_key=secret, max_retries=0)
    with pytest.raises(DashScopeHTTPError) as exc_info:
        client.stream_chat("hash-401", _MESSAGES, "qwen-plus", "answer-v7", "answer-v7")
    assert secret not in str(exc_info.value)


def test_stream_chat_offline_miss_and_nonzero_temp(tmp_path: Path) -> None:
    offline_client = _client(tmp_path, offline=True)
    with pytest.raises(CacheMissInOfflineModeError):
        offline_client.stream_chat("hash-miss", _MESSAGES, "qwen-plus", "answer-v7", "answer-v7")

    with pytest.raises(NonZeroTemperatureError):
        offline_client.stream_chat(
            "hash-temp", _MESSAGES, "qwen-plus", "answer-v7", "answer-v7", temperature=0.2
        )

    with pytest.raises(NonZeroTemperatureError):
        offline_client.stream_chat(
            "hash-temp2",
            _MESSAGES,
            "qwen-plus",
            "answer-v7",
            "answer-v7",
            extra_body={"temperature": 0.1},
        )


def test_stream_chat_non_stream_json_fallback(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", "content": "Fallback answer."}}],
                "usage": {"total_tokens": 7},
            },
        )

    client = _client(tmp_path, handler)
    tokens: list[str] = []
    res = client.stream_chat(
        "hash-json-fb",
        _MESSAGES,
        "qwen-plus",
        "answer-v7",
        "answer-v7",
        on_token=tokens.append,
    )
    assert res.content == "Fallback answer."
    assert res.usage == {"total_tokens": 7}
    assert tokens == ["Fallback answer."]
    # Persisted to cache because non-stream fallback completed cleanly.
    again = client.extract_structured(
        "hash-json-fb", _MESSAGES, "qwen-plus", "answer-v7", "answer-v7"
    )
    assert again.from_cache is True


# ---------------------------------------------------------------------------
# Symbolic Pre-Guard Linter
# ---------------------------------------------------------------------------


def test_lint_draft_catches_novel_numbers_formulas_and_upgrades() -> None:
    passages = [
        {
            "doc_id": "doc_123",
            "block_id": "blk_456",
            "page_no": 5,
            "header_context": "Processing",
            "body_text": "该共混物具有良好尺寸稳定性，在 250 °C 下粘度降低。",
            "footnote_text": "",
        }
    ]
    draft = (
        "- 剪切速率为 400 rad/min（如300-400 rad/min）[doc_123|blk_456|p.5]。\n"
        "- 界面形成 Si-O-Si 键并达到最优性能 [doc_123|blk_456|p.5]。\n"
        "- The effect is significantly stronger [doc_123|blk_456|p.5]."
    )
    t0 = time.perf_counter()
    alerts = lint_draft_against_passages(draft, passages)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0  # comfortably sub-ms typically
    joined = "\n".join(alerts)
    assert "400" in joined
    assert "300" in joined
    assert "Si-O-Si" in joined
    assert "最优" in joined
    assert "significantly" in joined
    assert len(alerts) <= 5


def test_lint_draft_clean_returns_empty_and_ignores_citation_tag_numbers() -> None:
    passages = [
        {
            "doc_id": "doc_123",
            "block_id": "blk_456",
            "page_no": 5,
            "header_context": "",
            "body_text": "在 250 °C 下，抗拉强度为 85.0 MPa，含 15 wt% 玻纤，存在 -OH 基团。",
            "footnote_text": "",
        }
    ]
    draft = "- 250 °C 时强度达到 85 MPa（15 wt% 玻纤），含有 -OH 基团 [doc_123|blk_456|p.5]。"
    assert lint_draft_against_passages(draft, passages) == []


def test_lint_hints_preserve_verifier_cache_key_when_clean(tmp_path: Path) -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": '{"issues":[],"verdict":"pass","edits":[]}',
                        }
                    }
                ]
            },
        )

    client = _client(tmp_path, handler)
    verifier = dashscope_answer_verifier(client)
    passages = [
        {
            "doc_id": "doc-1",
            "block_id": "blk-1",
            "page_no": 5,
            "body_text": "At 250 °C strength is 85 MPa.",
        }
    ]
    clean_draft = "At 250 °C strength is 85 MPa [doc-1|blk-1|p.5]."
    out_clean = verifier("strength?", passages, clean_draft)
    assert out_clean == clean_draft
    assert "Pre-check Alerts" not in seen_bodies[-1]["messages"][1]["content"]

    dirty_draft = "At 400 rad/min strength is superior [doc-1|blk-1|p.5]."
    verifier("strength?", passages, dirty_draft)
    assert "Pre-check Alerts" in seen_bodies[-1]["messages"][1]["content"]
    assert "400" in seen_bodies[-1]["messages"][1]["content"]
    assert "superior" in seen_bodies[-1]["messages"][1]["content"]


# ---------------------------------------------------------------------------
# Zero-LLM Verbatim Evidence Highlights
# ---------------------------------------------------------------------------


def test_extract_evidence_highlights_attaches_caveat_sentence_zh_and_en() -> None:
    zh_item = _evidence(
        doc_id="doc-zh",
        block_id="blk-zh",
        page_no=7,
        body_text=(
            "实验首先制备了不同配比的样品。"
            "加入纳米二氧化硅可以显著提高抗冲强度。"
            "但是超过 15 wt% 会导致脆断。"
            "后续章节讨论了加工温度。"
        ),
    )
    en_item = _evidence(
        doc_id="doc-en",
        block_id="blk-en",
        page_no=12,
        body_text=(
            "Samples were molded before testing. "
            "Adding silica nanoparticles improved impact toughness. "
            "However, above 15 wt% severe embrittlement occurred. "
            "Further DSC curves are shown in Figure 4."
        ),
    )
    zh_hl = extract_evidence_highlights(
        [zh_item],
        "纳米二氧化硅如何影响抗冲强度",
        doc_file_names={"doc-zh": "silica_pa66.pdf"},
    )
    assert len(zh_hl) == 1
    assert zh_hl[0]["doc_id"] == "doc-zh"
    assert zh_hl[0]["block_id"] == "blk-zh"
    assert zh_hl[0]["page_no"] == 7
    assert zh_hl[0]["file_name"] == "silica_pa66.pdf"
    assert zh_hl[0]["evidence_role"] == "literature_text"
    assert "抗冲强度" in zh_hl[0]["excerpt"]
    assert "但是超过 15 wt% 会导致脆断。" in zh_hl[0]["excerpt"]

    en_hl = extract_evidence_highlights(
        [en_item],
        "silica impact toughness",
        doc_file_names={"doc-en": "silica_en.pdf"},
    )
    assert len(en_hl) == 1
    assert "impact toughness" in en_hl[0]["excerpt"]
    assert "However, above 15 wt% severe embrittlement occurred." in en_hl[0]["excerpt"]


# ---------------------------------------------------------------------------
# Streaming Stage-1 + Verification Status Metadata
# ---------------------------------------------------------------------------


def test_synthesize_grounded_answer_streams_tokens_and_tracks_status(tmp_path: Path) -> None:
    item = _evidence()
    resp_b = _query_response("B", items=[item])

    # Mode A: verification_status is None
    resp_a = _query_response("A", gated=_gated_result())
    ans_a = synthesize_grounded_answer(resp_a)
    assert ans_a.verification_status is None
    assert ans_a.verification_patch_count == 0

    # Mode B with verify_fn=None -> skipped
    tokens: list[str] = []

    def stream_synth(query: str, passages: Any, *, on_token: Any = None, cancel_event: Any = None) -> str:
        assert query.startswith("screw speed effect")
        assert passages
        assert cancel_event is None
        text = "Screw speed raises shear heating [doc-1|blk-1|p.5]."
        if on_token is not None:
            on_token("Screw speed ")
            on_token("raises shear heating [doc-1|blk-1|p.5].")
        return text

    ans_skipped = synthesize_grounded_answer(
        resp_b, synthesize_fn=stream_synth, verify_fn=None, on_token=tokens.append
    )
    assert tokens == ["Screw speed ", "raises shear heating [doc-1|blk-1|p.5]."]
    assert ans_skipped.verification_status == "skipped"
    assert ans_skipped.verification_patch_count == 0

    # Mode B with dashscope_answer_verifier: pass, patch, fallback
    verifier_reply: dict[str, str] = {"body": '{"issues":[],"verdict":"pass","edits":[]}'}

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": verifier_reply["body"]}}]},
        )

    client = _client(tmp_path, handler)
    verifier = dashscope_answer_verifier(client)

    ans_pass = synthesize_grounded_answer(resp_b, synthesize_fn=stream_synth, verify_fn=verifier)
    assert ans_pass.verification_status == "verified_pass"
    assert ans_pass.verification_patch_count == 0

    verifier_reply["body"] = json.dumps(
        {
            "issues": ["S1: minor fix"],
            "verdict": "patch",
            "edits": [
                {
                    "id": "S1",
                    "action": "replace",
                    "text": "Higher screw speed raises shear heating [doc-1|blk-1|p.5].",
                }
            ],
        }
    )
    resp_b2 = _query_response("B", items=[item], query="screw speed effect patch?")
    ans_patched = synthesize_grounded_answer(resp_b2, synthesize_fn=stream_synth, verify_fn=verifier)
    assert ans_patched.verification_status == "verified_patched"
    assert ans_patched.verification_patch_count == 1

    verifier_reply["body"] = "not valid json"
    resp_b3 = _query_response("B", items=[item], query="screw speed effect fallback?")
    ans_fb = synthesize_grounded_answer(resp_b3, synthesize_fn=stream_synth, verify_fn=verifier)
    assert ans_fb.verification_status == "fallback"
    assert ans_fb.verification_patch_count == 0

    # Custom verify_fn exception -> fallback
    def boom_verify(_q: str, _p: Any, _d: str) -> str:
        raise RuntimeError("boom")

    ans_boom = synthesize_grounded_answer(resp_b, synthesize_fn=stream_synth, verify_fn=boom_verify)
    assert ans_boom.verification_status == "fallback"
    assert ans_boom.verification_patch_count == 0

    # Citation-guard fallback -> fallback
    def strip_tags(_q: str, _p: Any, _d: str) -> str:
        return "Untagged rewrite without citations."

    ans_guard = synthesize_grounded_answer(resp_b, synthesize_fn=stream_synth, verify_fn=strip_tags)
    assert ans_guard.verification_status == "fallback"
    assert ans_guard.verification_patch_count == 0


def test_synthesize_grounded_answer_cancel_skips_stage2() -> None:
    item = _evidence()
    resp_b = _query_response("B", items=[item])
    cancel = threading.Event()
    verifier_called = False

    def synth_then_cancel(_q: str, _p: Any, *, on_token: Any = None, cancel_event: Any = None) -> str:
        assert cancel_event is cancel
        if on_token is not None:
            on_token("partial ")
        cancel.set()
        return "partial [doc-1|blk-1|p.5]."

    def spy_verify(_q: str, _p: Any, _d: str) -> str:
        nonlocal verifier_called
        verifier_called = True
        return ABSTAIN_TEXT

    ans = synthesize_grounded_answer(
        resp_b,
        synthesize_fn=synth_then_cancel,
        verify_fn=spy_verify,
        cancel_event=cancel,
    )
    assert ans.abstained is True
    assert ans.abstention_reason == "cancelled"
    assert verifier_called is False


def test_stream_synthesizer_shares_cache_with_standard_synthesizer(tmp_path: Path) -> None:
    http_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return _sse_response(
            [
                (
                    'data: {"choices":[{"delta":{"content":"Cached answer [doc-1|blk-1|p.5]."},'
                    '"finish_reason":"stop"}]}'
                ),
                "data: [DONE]",
            ]
        )

    client = _client(tmp_path, handler)
    stream_fn = dashscope_answer_stream_synthesizer(client)
    std_fn = dashscope_answer_synthesizer(client)
    passages = [
        {
            "doc_id": "doc-1",
            "block_id": "blk-1",
            "page_no": 5,
            "citation_tag": "[doc-1|blk-1|p.5]",
            "body_text": "Cached answer.",
        }
    ]
    tokens: list[str] = []
    out1 = stream_fn("q?", passages, on_token=tokens.append)
    out2 = std_fn("q?", passages)
    assert out1 == out2 == "Cached answer [doc-1|blk-1|p.5]."
    assert "".join(tokens) == out1
    assert http_calls == 1


# ---------------------------------------------------------------------------
# Audit regression tests (P1-1, P1-2, P2-1)
# ---------------------------------------------------------------------------


def test_stream_chat_empty_done_never_written_to_cache(tmp_path: Path) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(["data: [DONE]"])

    client = _client(tmp_path, handler)
    res = client.stream_chat("hash-empty", _MESSAGES, "qwen-plus", "answer-v7", "answer-v7")
    assert res.content == ""
    assert res.from_cache is False
    cache_key = compute_extraction_cache_key("hash-empty", "qwen-plus", "answer-v7", "answer-v7")
    assert not (tmp_path / "extraction" / f"{cache_key}.json").exists()


def test_stream_chat_error_chunk_and_json_error_raise_redacted_and_never_cache(
    tmp_path: Path,
) -> None:
    secret = "sk-stream-err-secret"

    def sse_err_handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(
            [
                f'data: {{"error":{{"message":"rate limit for {secret}"}}}}',
                "data: [DONE]",
            ]
        )

    client1 = _client(tmp_path, sse_err_handler, api_key=secret, max_retries=0)
    with pytest.raises(DashScopeError) as exc_info:
        client1.stream_chat("hash-sse-err", _MESSAGES, "qwen-plus", "answer-v7", "answer-v7")
    assert "rate limit" in str(exc_info.value)
    assert secret not in str(exc_info.value)
    k1 = compute_extraction_cache_key("hash-sse-err", "qwen-plus", "answer-v7", "answer-v7")
    assert not (tmp_path / "extraction" / f"{k1}.json").exists()

    def json_err_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"error": {"message": f"bad key {secret}"}})

    client2 = _client(tmp_path, json_err_handler, api_key=secret, max_retries=0)
    with pytest.raises(DashScopeError) as exc_info2:
        client2.stream_chat("hash-json-err", _MESSAGES, "qwen-plus", "answer-v7", "answer-v7")
    assert "bad key" in str(exc_info2.value)
    assert secret not in str(exc_info2.value)
    k2 = compute_extraction_cache_key("hash-json-err", "qwen-plus", "answer-v7", "answer-v7")
    assert not (tmp_path / "extraction" / f"{k2}.json").exists()


@pytest.mark.parametrize("reason", ["length", "content_filter"])
def test_stream_chat_truncated_or_filtered_finish_reason_not_cached(
    tmp_path: Path, reason: str
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return _sse_response(
            [
                f'data: {{"choices":[{{"delta":{{"content":"Partial text"}},"finish_reason":"{reason}"}}]}}',
                "data: [DONE]",
            ]
        )

    client = _client(tmp_path, handler)
    hash_id = f"hash-fr-{reason}"
    res = client.stream_chat(hash_id, _MESSAGES, "qwen-plus", "answer-v7", "answer-v7")
    assert res.content == "Partial text"
    assert res.from_cache is False
    cache_key = compute_extraction_cache_key(hash_id, "qwen-plus", "answer-v7", "answer-v7")
    assert not (tmp_path / "extraction" / f"{cache_key}.json").exists()


def test_stream_chat_truncated_eof_and_html_200_raise_without_caching(tmp_path: Path) -> None:
    truncated_calls = 0

    def truncated_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal truncated_calls
        truncated_calls += 1
        return _sse_response(
            [
                'data: {"choices":[{"delta":{"content":"Half sent"},"finish_reason":null}]}',
            ]
        )

    client1 = _client(tmp_path, truncated_handler, max_retries=2)
    with pytest.raises(DashScopeError, match="ended unexpectedly"):
        client1.stream_chat("hash-eof", _MESSAGES, "qwen-plus", "answer-v7", "answer-v7")
    # Never retry after emitting a token mid-stream!
    assert truncated_calls == 1
    k1 = compute_extraction_cache_key("hash-eof", "qwen-plus", "answer-v7", "answer-v7")
    assert not (tmp_path / "extraction" / f"{k1}.json").exists()

    html_calls = 0

    def html_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal html_calls
        html_calls += 1
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            text="<html><body>captive portal</body></html>",
        )

    client2 = _client(tmp_path, html_handler, max_retries=1)
    with pytest.raises(DashScopeError, match="ended unexpectedly"):
        client2.stream_chat("hash-html", _MESSAGES, "qwen-plus", "answer-v7", "answer-v7")
    assert html_calls == 2
    k2 = compute_extraction_cache_key("hash-html", "qwen-plus", "answer-v7", "answer-v7")
    assert not (tmp_path / "extraction" / f"{k2}.json").exists()


def test_lint_draft_paren_examples_comma_numbers_and_range_dashes() -> None:
    passages = [
        {
            "doc_id": "doc_1",
            "block_id": "blk_1",
            "page_no": 2,
            "body_text": "该材料强度达到 1000 MPa，第3步温度过高则强度下降，表1列出了相关数据。",
        }
    ]
    clean_draft = (
        "- 如果第3步温度过高则强度下降 [doc_1|blk_1|p.2]。\n"
        "- 如表1所示性能良好，强度为 1,000 MPa [doc_1|blk_1|p.2]。"
    )
    assert lint_draft_against_passages(clean_draft, passages) == []

    for rng in ("300—400 rad/min", "300～400 rad/min", "300 to 400 rad/min"):
        alerts = lint_draft_against_passages(
            f"- 剪切速率为 {rng} [doc_1|blk_1|p.2]。", passages
        )
        joined = "\n".join(alerts)
        assert "300" in joined, f"missing 300 for {rng}: {alerts}"
        assert "400" in joined, f"missing 400 for {rng}: {alerts}"

    # Parenthetical example still catches novel literal without units.
    ex_alerts = lint_draft_against_passages(
        "- 建议提高参数（比如 750）[doc_1|blk_1|p.2]。", passages
    )
    assert any("750" in a for a in ex_alerts)
