"""Offline unit tests for Wave 7D Track 1 (W7D-01) hardening fixes."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from polymer_kb import cli as cli_mod
from polymer_kb.api.schemas import (
    AnswerRequest,
    ConversationTurnPayload,
    LiteratureSearchRequest,
    RoutedQueryRequest,
)
from polymer_kb.ingestion.pipeline import _DOC_TYPES, DocumentMetadata, _parser
from polymer_kb.ingestion.verifier import _effective_allow_plus_minus


def test_cli_sync_outbox_for_target_passes_doc_ids_and_handles_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    drain_calls: list[Any] = []

    class _FakeClient:
        def __init__(self, *_a: Any, **_k: Any) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeStore:
        def close(self) -> None:
            pass

    class _FakeWorker:
        def __init__(self, _db_url: str, _store: Any, _embed_fn: Any) -> None:
            pass

        def drain(self, *, doc_ids: Any = None) -> dict[str, int]:
            drain_calls.append(doc_ids)
            return {"claimed_chunks": 1, "failed_chunks": 0}

    monkeypatch.setattr("polymer_kb.cli.DashScopeClient", _FakeClient)
    monkeypatch.setattr("polymer_kb.sync.create_index_store", lambda *_a, **_k: _FakeStore())
    monkeypatch.setattr("polymer_kb.sync.worker.MilvusSyncWorker", _FakeWorker)
    monkeypatch.setattr(
        "polymer_kb.sync.worker.dashscope_embedder",
        lambda _client: (lambda texts: []),
    )

    target = cli_mod.resolve_profile_target(profile="stress100")

    # Empty doc_ids short-circuits without calling worker.drain().
    empty_summary = cli_mod._sync_outbox_for_target(target, doc_ids=[])
    assert empty_summary.claimed_chunks == 0
    assert drain_calls == []

    # Non-empty doc_ids forwards tuple to worker.drain(doc_ids=...).
    cli_mod._sync_outbox_for_target(target, doc_ids=["doc_a", "doc_b"])
    assert drain_calls == [("doc_a", "doc_b")]

    # doc_ids=None remains backward compatible (no doc_ids override).
    cli_mod._sync_outbox_for_target(target)
    assert drain_calls == [("doc_a", "doc_b"), None]


def test_api_request_schemas_strip_and_reject_blank_queries() -> None:
    models = (
        LiteratureSearchRequest,
        RoutedQueryRequest,
        AnswerRequest,
        ConversationTurnPayload,
    )
    for model_cls in models:
        parsed = model_cls(query="   Zytel 70G33L   ")
        assert parsed.query == "Zytel 70G33L"
        for blank in ("", "   ", "\t\n  "):
            with pytest.raises(ValidationError):
                model_cls(query=blank)


def test_pipeline_doc_types_scope_tag_and_plus_minus_gate() -> None:
    assert _DOC_TYPES == frozenset({"TDS", "PAPER", "PATENT", "LAB_EXPERIMENT", "PROJECT_REPORT"})

    parser = _parser()
    for doc_type in ("LAB_EXPERIMENT", "PROJECT_REPORT"):
        args = parser.parse_args(["ingest", "dummy.pdf", "--doc-type", doc_type])
        assert args.doc_type == doc_type

    # 64-char project:<code> scope_tag is accepted.
    max_scope = "project:" + "a" * (64 - len("project:"))
    assert len(max_scope) == 64
    meta = DocumentMetadata(doc_type="PROJECT_REPORT", scope_tag=max_scope)
    assert meta.scope_tag == max_scope

    # >64-char scope_tag, blank/whitespace, and NUL bytes are rejected.
    with pytest.raises(ValueError, match="64"):
        DocumentMetadata(doc_type="PROJECT_REPORT", scope_tag="project:" + "a" * 57)
    with pytest.raises(ValueError, match="64"):
        DocumentMetadata(doc_type="PROJECT_REPORT", scope_tag=" " * 65)
    with pytest.raises(ValueError, match="64"):
        DocumentMetadata(doc_type="PROJECT_REPORT", scope_tag=" " + "project:" + "a" * 56 + " ")
    with pytest.raises(ValueError, match="blank"):
        DocumentMetadata(doc_type="PROJECT_REPORT", scope_tag="")
    with pytest.raises(ValueError, match="blank"):
        DocumentMetadata(doc_type="PROJECT_REPORT", scope_tag="   ")
    with pytest.raises(ValueError, match="NUL"):
        DocumentMetadata(doc_type="LAB_EXPERIMENT", scope_tag="project:bad\x00tag")

    # allow_paper_plus_minus ONLY applies to PAPER, never PROJECT_REPORT / LAB_EXPERIMENT / TDS / PATENT.
    class _StubCtx:
        allow_sample_codes = True

    assert _effective_allow_plus_minus(
        _StubCtx(),  # type: ignore[arg-type]
        allow_paper_plus_minus=True,
        doc_type="PAPER",
    ) is True
    for non_paper in ("TDS", "PATENT", "LAB_EXPERIMENT", "PROJECT_REPORT"):
        assert _effective_allow_plus_minus(
            _StubCtx(),  # type: ignore[arg-type]
            allow_paper_plus_minus=True,
            doc_type=non_paper,
        ) is False


def test_adversarial_audit_schema_nul_and_invisible() -> None:
    for bad_query in ("\x00", "PA66\x00test", "\u200b", "\ufeff\u200b\u2060"):
        for model_cls in (
            LiteratureSearchRequest,
            RoutedQueryRequest,
            AnswerRequest,
            ConversationTurnPayload,
        ):
            with pytest.raises(ValidationError):
                model_cls(query=bad_query)
