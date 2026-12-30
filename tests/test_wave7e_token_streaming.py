"""Offline end-to-end tests for Wave 7E.2 SSE token/structured/evidence streaming & OpenAI /v1."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy
from polymer_kb.api.service import PolymerKBService
from polymer_kb.query.answerer import ABSTAIN_TEXT
from polymer_kb.query.models import (
    CellCitation,
    ConditionBucketGroup,
    ConditionEcho,
    GatedPropertyFact,
    GatedQueryResult,
)
from polymer_kb.query.retriever import EvidenceItem, QueryResponse
from polymer_kb.query.router import RouteDecision


def _parse_sse(raw: str) -> list[tuple[str, Any]]:
    events: list[tuple[str, Any]] = []
    for block in raw.replace("\r\n", "\n").split("\n\n"):
        lines = [line for line in block.split("\n") if line and not line.startswith(":")]
        if not lines:
            continue
        event_name = "message"
        data_lines: list[str] = []
        for line in lines:
            if line.startswith("event:"):
                event_name = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if data_lines:
            joined = "\n".join(data_lines)
            if joined == "[DONE]":
                events.append((event_name, "[DONE]"))
            else:
                events.append((event_name, json.loads(joined)))
    return events


def _sample_gated() -> GatedQueryResult:
    cond = ConditionEcho(condition_state="dry", test_standard_raw="ISO 527-2/1A")
    fact = GatedPropertyFact(
        prop_id="prp_1",
        doc_id="doc_tds1",
        doc_revision="v1",
        block_id="blk_tds1",
        grade_id="grd_1",
        canonical_grade="Zytel 70G33L",
        polymer_family="PA66",
        manufacturer="Celanese",
        property_category="mechanical",
        property_name_std="tensile_strength",
        property_name_raw="Tensile Stress at Break",
        value_role="typical",
        raw_value_str="195",
        raw_unit="MPa",
        value_relation="exact",
        si_lower=195.0,
        si_lower_inclusive=True,
        si_upper=195.0,
        si_upper_inclusive=True,
        is_approximate=False,
        si_unit="MPa",
        enum_value_std=None,
        trust_level="model_extracted",
        review_status="auto_approved",
        scope_tag="public",
        match_certainty="strict_guaranteed",
        predicate_idx=0,
        conditions=cond,
        citation=CellCitation(
            doc_id="doc_tds1",
            block_id="blk_tds1",
            evidence_page=1,
        ),
    )
    bucket = ConditionBucketGroup(
        grade_id="grd_1",
        canonical_grade="Zytel 70G33L",
        property_name_std="tensile_strength",
        value_role_bucket="typical_or_nominal",
        conditions=cond,
        facts=[fact],
        multi_source_values=False,
    )
    return GatedQueryResult(
        abstained=False,
        abstention_reason=None,
        allow_cross_doc_join=False,
        cross_document_synthesis_warning=False,
        multi_source_values=False,
        multi_condition_bucket_warning=False,
        rows=[fact],
        allowed_block_ids=["blk_tds1"],
        buckets=[bucket],
    )


def _sample_mechanism() -> list[EvidenceItem]:
    return [
        EvidenceItem(
            chunk_id="blk_paper1",
            chunk_kind="parsed_chunk",
            block_type="text",
            evidence_role="literature_text",
            can_promote_numbers_as_verified_fact=False,
            doc_id="doc_paper1",
            block_id="blk_paper1",
            doc_type="PAPER",
            polymer_family="PA66",
            canonical_grade="",
            page_no=3,
            bbox_json=None,
            trust_level="raw_fact",
            scope_tag="public",
            header_context="3.1 Reinforcement",
            body_text=(
                "Glass fiber reinforcement effectively transfers tensile load across the PA66 matrix. "
                "However, excessive fiber loading above 40 wt% can reduce impact toughness."
            ),
            footnote_text="",
            searchable_text="Glass fiber reinforcement transfers tensile load.",
            retrieval_score=0.9,
            rerank_score=0.88,
            channels=("dense", "bm25"),
        )
    ]


class _FakeModeCRetriever:
    def __init__(self, *, mode: str = "C", delay_s: float = 0.0) -> None:
        self.mode = mode
        self.delay_s = delay_s

    def query(
        self,
        query_text: str,
        *,
        on_stage: Callable[..., None] | None = None,
        on_structured: Callable[..., None] | None = None,
        **kwargs: Any,
    ) -> QueryResponse:
        _ = kwargs
        if on_stage is not None:
            on_stage("retrieving", {"mode": self.mode})
        route = RouteDecision(
            mode=self.mode,  # type: ignore[arg-type]
            triggered_mode_a=self.mode in ("A", "C"),
            trigger_reasons=("comparator_or_range",) if self.mode in ("A", "C") else (),
            has_mechanism_intent=self.mode in ("B", "C"),
            routing_enabled=True,
        )
        gated = _sample_gated() if self.mode in ("A", "C") else None
        if gated is not None and on_structured is not None:
            on_structured(route, gated)
        if self.delay_s > 0:
            time.sleep(self.delay_s)
        mech = _sample_mechanism() if self.mode in ("B", "C") else []
        if mech and on_stage is not None:
            on_stage("reranking", {"candidates": len(mech)})
        return QueryResponse(
            query=query_text,
            route=route,
            abstained=False,
            abstention_reason=None,
            gated_structured_facts=gated,
            supplementary_context=[],
            mechanism_context=mech,
        )


def _streaming_synth(
    tokens: list[str],
    *,
    delay_s: float = 0.0,
) -> Callable[..., str]:
    def _fn(
        query: str,
        passages: Sequence[Mapping[str, Any]],
        *,
        on_token: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        _ = query, passages
        parts: list[str] = []
        for tok in tokens:
            if cancel_event is not None and cancel_event.is_set():
                break
            if delay_s > 0:
                time.sleep(delay_s)
            parts.append(tok)
            if on_token is not None:
                on_token(tok)
        return "".join(parts)

    return _fn


def test_answer_stream_mode_c_emits_structured_evidence_tokens_and_verified_status() -> None:
    tokens = [
        "- Glass fiber ",
        "transfers tensile load across the PA66 matrix ",
        "[doc_paper1|blk_paper1|p.3].",
    ]

    def _verifier(query: str, passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        _ = query, passages
        return draft.replace("transfers tensile load", "effectively transfers tensile load")

    svc = PolymerKBService(
        retriever=_FakeModeCRetriever(mode="C"),  # type: ignore[arg-type]
        synthesize_fn=_streaming_synth(tokens),
        answer_verifier=_verifier,
    )
    app = create_app(
        service=svc,
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
    )
    client = TestClient(app)

    res = client.post(
        "/api/v1/answer/stream",
        json={"query": "筛选拉伸强度 >= 190 MPa 的 PA66 并解释玻纤增强机理"},
    )
    assert res.status_code == 200
    events = _parse_sse(res.text)
    names = [name for name, _ in events]

    assert "structured" in names
    assert "evidence" in names
    assert names.count("token") == 3
    assert names[-1] == "done"
    assert names.index("structured") < names.index("evidence") < names.index("token") < names.index("done")

    structured_payload = next(p for n, p in events if n == "structured")
    assert structured_payload["route"]["mode"] == "C"
    assert len(structured_payload["gated_structured_facts"]["rows"]) == 1
    assert "Zytel 70G33L" in structured_payload["structured_answer_text"]

    evidence_payload = next(p for n, p in events if n == "evidence")
    assert len(evidence_payload["highlights"]) == 1
    assert "However, excessive fiber loading" in evidence_payload["highlights"][0]["excerpt"]

    streamed = "".join(p["delta"] for n, p in events if n == "token")
    assert streamed == "".join(tokens)

    done_payload = events[-1][1]
    assert done_payload["verification_status"] == "verified_patched"
    assert done_payload["verification_patch_count"] == 1
    assert "effectively transfers tensile load" in done_payload["mechanism_answer_text"]


def test_answer_stream_verified_pass_and_skipped_statuses() -> None:
    tokens = ["- Glass fiber transfers load [doc_paper1|blk_paper1|p.3]."]

    def _pass_verifier(query: str, passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        _ = query, passages
        return draft

    svc = PolymerKBService(
        retriever=_FakeModeCRetriever(mode="B"),  # type: ignore[arg-type]
        synthesize_fn=_streaming_synth(tokens),
        answer_verifier=_pass_verifier,
    )
    app = create_app(
        service=svc,
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
    )
    client = TestClient(app)

    res_pass = client.post("/api/v1/answer/stream", json={"query": "玻纤增强机理是什么？"})
    assert res_pass.status_code == 200
    ev_pass = _parse_sse(res_pass.text)
    assert ev_pass[-1][1]["verification_status"] == "verified_pass"
    assert ev_pass[-1][1]["verification_patch_count"] == 0

    res_skip = client.post(
        "/api/v1/answer/stream",
        json={"query": "玻纤增强机理是什么？", "verify_answer": False},
    )
    assert res_skip.status_code == 200
    ev_skip = _parse_sse(res_skip.text)
    assert ev_skip[-1][1]["verification_status"] == "skipped"
    assert ev_skip[-1][1]["verification_patch_count"] == 0


def test_openai_compat_live_token_streaming_mode_c_and_revision_and_slot_release() -> None:
    tokens = ["- Glass fiber ", "improves strength [doc_paper1|blk_paper1|p.3]."]

    def _patch_verifier(query: str, passages: Sequence[Mapping[str, Any]], draft: str) -> str:
        _ = query, passages
        return draft.replace("improves strength", "transfers tensile load")

    svc = PolymerKBService(
        retriever=_FakeModeCRetriever(mode="C"),  # type: ignore[arg-type]
        synthesize_fn=_streaming_synth(tokens),
        answer_verifier=_patch_verifier,
    )
    app = create_app(
        service=svc,
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        enable_openai_compat=True,
        max_concurrent_llm=1,
    )
    client = TestClient(app)

    res1 = client.post(
        "/v1/chat/completions",
        json={
            "model": "polymer-kb",
            "stream": True,
            "messages": [{"role": "user", "content": "筛选 >= 190 MPa PA66 并解释玻纤增强"}],
        },
    )
    assert res1.status_code == 200
    events = _parse_sse(res1.text)
    assert events[-1][1] == "[DONE]"
    deltas = [
        e[1]["choices"][0]["delta"].get("content", "")
        for e in events[:-1]
        if isinstance(e[1], dict)
    ]
    full_content = "".join(deltas)
    assert "[Mode C]" in full_content
    assert "### Structured Facts" in full_content
    assert "Zytel 70G33L" in full_content
    assert "### Mechanism & Literature Context" in full_content
    assert "### Verified Revision (Stage-2 Fact Check)" in full_content
    assert "transfers tensile load" in full_content
    assert "### Citations" in full_content
    # Multiple live token deltas were emitted (not one single lump)
    assert len([d for d in deltas if d]) >= 4

    # Verify LLM slot was cleanly released (max_concurrent_llm=1 allows immediate 2nd request)
    res2 = client.post(
        "/v1/chat/completions",
        json={
            "model": "polymer-kb",
            "stream": False,
            "messages": [{"role": "user", "content": "筛选 >= 190 MPa PA66 并解释玻纤增强"}],
        },
    )
    assert res2.status_code == 200
    assert "Zytel 70G33L" in res2.json()["choices"][0]["message"]["content"]

    # OpenAPI schema still strictly 12 paths (v2.0)
    assert len(client.get("/openapi.json").json()["paths"]) == 12


def test_openai_compat_mode_c_without_on_structured_preserves_label_and_facts() -> None:
    class _LegacyModeCRetriever:
        """Custom retriever that does NOT support on_structured callback."""

        def query(self, query_text: str, **kwargs: Any) -> QueryResponse:
            _ = kwargs
            route = RouteDecision(
                mode="C",
                triggered_mode_a=True,
                trigger_reasons=("comparator_or_range",),
                has_mechanism_intent=True,
                routing_enabled=True,
            )
            return QueryResponse(
                query=query_text,
                route=route,
                abstained=False,
                abstention_reason=None,
                gated_structured_facts=_sample_gated(),
                supplementary_context=[],
                mechanism_context=_sample_mechanism(),
            )

    svc = PolymerKBService(
        retriever=_LegacyModeCRetriever(),  # type: ignore[arg-type]
        synthesize_fn=_streaming_synth(["- Glass fiber ", "reinforces PA66 [doc_paper1|blk_paper1|p.3]."]),
    )
    app = create_app(
        service=svc,
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        enable_openai_compat=True,
    )
    client = TestClient(app)
    res = client.post(
        "/v1/chat/completions",
        json={
            "model": "polymer-kb",
            "stream": True,
            "messages": [{"role": "user", "content": "筛选 >= 190 MPa PA66 并解释玻纤增强"}],
        },
    )
    assert res.status_code == 200
    events = _parse_sse(res.text)
    full = "".join(
        e[1]["choices"][0]["delta"].get("content", "")
        for e in events[:-1]
        if isinstance(e[1], dict)
    )
    assert "[Mode B]" not in full
    assert "[Mode C]" in full
    assert "### Structured Facts" in full
    assert "Zytel 70G33L" in full
    assert "reinforces PA66" in full


def test_openai_compat_abstain_not_duplicated() -> None:
    svc = PolymerKBService(
        retriever=_FakeModeCRetriever(mode="B"),  # type: ignore[arg-type]
        synthesize_fn=_streaming_synth([ABSTAIN_TEXT]),
    )
    app = create_app(
        service=svc,
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        enable_openai_compat=True,
    )
    client = TestClient(app)
    res = client.post(
        "/v1/chat/completions",
        json={
            "model": "polymer-kb",
            "stream": True,
            "messages": [{"role": "user", "content": "unmatched mechanism query"}],
        },
    )
    assert res.status_code == 200
    events = _parse_sse(res.text)
    full = "".join(
        e[1]["choices"][0]["delta"].get("content", "")
        for e in events[:-1]
        if isinstance(e[1], dict)
    )
    assert full.count(ABSTAIN_TEXT) == 1
    assert "[Abstained:" in full
