"""Offline checks for the OPT-3 stress-100 production fixes."""

from __future__ import annotations

import hashlib
import inspect
import json
from types import SimpleNamespace
from typing import Any, Self

import httpx
import pytest

from polymer_kb.clients.dashscope import (
    CacheMissInOfflineModeError,
    DashScopeClient,
    DashScopeError,
)
from polymer_kb.clients.mineru import MinerUClient, MinerUHTTPError
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.extractor import extract_block_properties
from polymer_kb.ingestion.grade_resolver import (
    DocumentGradeContext,
    GradeStore,
    resolve_or_create_grade_id,
)
from polymer_kb.ingestion.pipeline import DocumentMetadata, ingest_mineru_payload
from polymer_kb.query.answerer import _SYSTEM_PROMPT, dashscope_answer_synthesizer
from polymer_kb.query.retriever import HybridRetriever, is_literature_noise_hit
from polymer_kb.query.router import StructuredParseError, parse_structured_query, route_query
from polymer_kb.sync.milvus_store import SearchHit

_MODE_A_TRAPS = (
    "Why does annealing at 120 °C increase PLA crystallinity?",
    "How does adding 5 wt% MWCNT improve epoxy flame retardancy?",
    "为什么在 800 °C 下残炭率升高？",
    "为什么添加 10% 玻纤会提高拉伸模量同时降低冲击强度？",
    "How does 20 wt% Spartium junceum fiber affect polycarbonate composites?",
    "为什么 0.5 mm 厚度变化会影响 LLDPE 流延膜的力学性能？",
    "Explain how 100 °C hydrothermal depolymerization degrades PLA",
    "Why does 30 wt% glass fiber reduce shrinkage in PA66?",
    "在 23 °C 下表面活性剂如何改善 ADP 团聚？",
    "How does 1 MHz frequency affect dielectric loss in polymer composites?",
    "Why does a 200 nm microcapsule improve self-healing in epoxy?",
    "为什么 50% RH 吸湿会降低尼龙66的玻璃化转变温度？",
)
_HB_QUERY = "扩链剂 Hb-Si@MAH 如何影响聚乳酸薄膜的力学、阻隔和抑菌性能？"
_UNSUPPORTED = (
    "PVC tensile strength >= 50 MPa",
    "PEKK tensile modulus >= 2 GPa",
    "PA610 melting point >= 210 °C",
    "polystyrene Tg >= 90 °C",
)
_SUPPORTED_FAMILIES = (
    ("PLA tensile strength >= 60 MPa", "PLA", "tensile_strength"),
    ("PA6 干态拉伸强度大于 80 MPa", "PA6", "tensile_strength"),
    ("polysulfone glass-transition temperature >= 180 °C", "PSU", "glass_transition_temp"),
    ("PBAT elongation at break >= 300%", "PBAT", "elongation_at_break"),
)


def _hit(**overrides: Any) -> SearchHit:
    data: dict[str, Any] = {
        "chunk_id": "chunk-1",
        "score": 0.4,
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


class _Index:
    def hybrid_search(self, *_args: Any, **_kwargs: Any) -> list[SearchHit]:
        raise AssertionError("unsupported family must abstain before retrieval")


def _paper_context() -> DocumentGradeContext:
    return DocumentGradeContext(polymer_family="MULTI", allow_sample_codes=True)


def test_unsupported_family_fails_closed_and_supported_queries_parse() -> None:
    retriever = HybridRetriever(_Index(), lambda texts: [[0.0] for _ in texts])
    for text in _UNSUPPORTED:
        with pytest.raises(StructuredParseError, match="unsupported_polymer_family"):
            parse_structured_query(text)
        response = retriever.query(text)
        assert response.abstained is True
        assert response.abstention_reason == "unsupported_polymer_family"
        gated = response.gated_structured_facts
        assert gated is None or gated.rows == []

    pa66 = parse_structured_query("PA66 干态拉伸强度 >= 150 MPa")
    assert pa66.polymer_family == "PA66"
    assert pa66.predicates
    assert pa66.predicates[0].property_name_std == "tensile_strength"

    for text, family, property_name in _SUPPORTED_FAMILIES:
        parsed = parse_structured_query(text)
        assert parsed.polymer_family == family
        assert parsed.polymer_family is not None
        assert parsed.predicates
        assert parsed.predicates[0].property_name_std == property_name

    zytel = parse_structured_query("Zytel 70G33L tensile strength")
    assert zytel.grade is not None
    assert "Zytel 70G33L" in zytel.grade
    assert zytel.predicates


def test_mechanism_quantities_stay_on_mode_b_and_real_lookups_do_not() -> None:
    for text in (*_MODE_A_TRAPS, _HB_QUERY):
        decision = route_query(text)
        assert decision.mode == "B", text
        assert decision.triggered_mode_a is False
        assert "value_with_unit_or_enum" not in decision.trigger_reasons

    hb = route_query("UL94 HB 聚碳酸酯")
    assert hb.mode == "A"
    assert "value_with_unit_or_enum" in hb.trigger_reasons

    lookup = route_query("Zytel 70G33L 拉伸强度是多少")
    assert lookup.mode == "A"
    assert "grade_filter_or_lookup" in lookup.trigger_reasons

    hybrid = route_query("Zytel 70G33L 干态拉伸强度 >= 150 MPa 吗，为什么？")
    assert hybrid.mode == "C"
    assert hybrid.has_mechanism_intent is True

    screen = route_query("推荐干态拉伸强度 >= 150 MPa 的 PA66 牌号，并解释增韧机理")
    assert screen.mode == "C"
    assert "comparator_or_range" in screen.trigger_reasons


def test_grade_resolver_rejects_garbage_and_keeps_real_samples() -> None:
    store = GradeStore()
    context = _paper_context()
    for raw in (
        "Experimental/Numerical Value",
        "kg/m3",
        "g/cm³",
        "kJ/m2",
        "135",
        "20",
        "A",
        "B",
        "P",
    ):
        resolved = resolve_or_create_grade_id(raw, context, store)
        assert resolved.resolved is False, raw

    for raw in ("EP", "Neat EP", "EP/5%DOPO", "Zytel 70G33L"):
        resolved = resolve_or_create_grade_id(raw, context, GradeStore())
        assert resolved.resolved is True, raw
        assert resolved.canonical_grade


def _cells(n_data: int) -> list[list[dict[str, str]]]:
    rows = [[{"text": "Sample"}, {"text": "Tensile strength"}]]
    for index in range(1, n_data + 1):
        rows.append([{"text": "EP"}, {"text": str(index)}])
    return rows


def _table(n_data: int, content_hash: str) -> ParsedBlockDraft:
    cells = _cells(n_data)
    return ParsedBlockDraft(
        doc_id="doc-opt3",
        parser_run_id="run-opt3",
        block_type="table",
        page_no=1,
        block_id="block-table",
        content_hash=content_hash,
        content_text="table",
        table_grid_json={
            "has_valid_header": True,
            "header_row_count": 1,
            "header_row_indices": [0],
            "num_rows": len(cells),
            "num_cols": 2,
            "cells": cells,
            "footnote_map": {},
        },
    )


class _ExtractClient:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def extract_structured(self, **kwargs: Any) -> SimpleNamespace:
        self.calls.append(kwargs)
        payload = json.loads(kwargs["messages"][1]["content"])
        cells = payload["table_grid_json"]["cells"]
        source_row = 0
        for index, row in enumerate(cells):
            texts = [str(cell.get("text")) for cell in row]
            if "24" in texts:
                source_row = index
        body = {
            "candidates": [
                {
                    "property_name_std": "tensile_strength",
                    "raw_value_str": "24",
                    "raw_unit": "MPa",
                    "source_row_idx": source_row,
                    "source_col_idx": 1,
                }
            ]
        }
        return SimpleNamespace(
            parsed_json=body,
            content=json.dumps(body),
            from_cache=False,
            cache_key="c" * 64,
        )


def test_giant_table_is_row_chunked_and_small_table_is_not() -> None:
    client = _ExtractClient()
    context = _paper_context()
    giant = _table(25, "hash-giant")
    result = extract_block_properties(giant, context, client)  # type: ignore[arg-type]
    assert len(client.calls) == 3
    assert [call["max_tokens"] for call in client.calls] == [4096, 4096, 4096]
    expected = []
    for start, end in ((1, 10), (11, 20), (21, 25)):
        digest = hashlib.sha256(f"hash-giant:rows:{start}:{end}".encode()).hexdigest()
        expected.append(digest)
    assert [call["content_hash"] for call in client.calls] == expected
    assert 24 in [item.source_row_idx for item in result.candidates]
    assert result.extraction_meta_json["row_chunks"] == 3
    assert result.content_hash == "hash-giant"

    small_client = _ExtractClient()
    small = _table(6, "hash-small")
    extract_block_properties(small, context, small_client)  # type: ignore[arg-type]
    assert len(small_client.calls) == 1
    assert small_client.calls[0]["content_hash"] == "hash-small"
    assert "max_tokens" not in small_client.calls[0]


class _Cursor:
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> bool:
        return False

    def execute(self, _sql: str, _params: Any = None) -> _Cursor:
        return self

    def fetchall(self) -> list[dict[str, Any]]:
        return []

    def fetchone(self) -> None:
        return None


class _Conn:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.reasons: list[str] = []

    def execute(self, sql: str, params: Any = None) -> _Cursor:
        if "SAVEPOINT" in str(sql):
            self.events.append("savepoint")
        if isinstance(params, dict) and params.get("reason"):
            self.reasons.append(str(params["reason"]))
        return _Cursor()

    def cursor(self, row_factory: Any = None) -> _Cursor:
        del row_factory
        return _Cursor()


class _PipelineClient:
    def __init__(self, events: list[str], *, boom: bool = True, miss: bool = False) -> None:
        self.events = events
        self.boom = boom
        self.miss = miss

    def extract_structured(self, **kwargs: Any) -> SimpleNamespace:
        self.events.append("extract")
        if self.miss:
            raise CacheMissInOfflineModeError("offline replay has no cached extraction")
        blob = json.dumps(kwargs.get("messages") or [])
        if self.boom and "BOOM" in blob:
            raise DashScopeError("table timeout")
        return SimpleNamespace(
            parsed_json={"candidates": []},
            content="{}",
            from_cache=False,
            cache_key="d" * 64,
        )


def _payload() -> list[dict[str, Any]]:
    return [
        {"type": "text", "page_idx": 0, "text": "Tensile strength is 80 MPa."},
        {"type": "text", "page_idx": 0, "text": "BOOM block tensile strength is 10 MPa."},
    ]


def test_pipeline_extracts_before_savepoint_and_defers_one_block() -> None:
    events: list[str] = []
    conn = _Conn(events)
    result = ingest_mineru_payload(
        conn,  # type: ignore[arg-type]
        _payload(),
        DocumentMetadata(doc_id="doc-opt3", doc_type="PAPER", polymer_family="MULTI"),
        dashscope_client=_PipelineClient(events),  # type: ignore[arg-type]
        parser_run_id="opt3",
        enable_headerless_table_merge=False,
        extract_text_blocks="all",
    )
    assert events.count("extract") == 2
    assert "savepoint" in events
    assert max(index for index, name in enumerate(events) if name == "extract") < events.index(
        "savepoint"
    )
    assert "extraction_failed_deferred" in conn.reasons
    assert result.blocks_extracted == 2
    assert result.safe_deferral_count >= 1
    assert result.doc_id == "doc-opt3"

    missed: list[str] = []
    with pytest.raises(CacheMissInOfflineModeError):
        ingest_mineru_payload(
            _Conn(missed),  # type: ignore[arg-type]
            _payload(),
            DocumentMetadata(doc_id="doc-miss", doc_type="PAPER"),
            dashscope_client=_PipelineClient(missed, miss=True),  # type: ignore[arg-type]
            parser_run_id="opt3-miss",
            enable_headerless_table_merge=False,
            extract_text_blocks="all",
        )
    assert "extract" in missed
    assert "savepoint" not in missed


def test_mineru_retries_transient_failures_and_trust_env() -> None:
    sleeps: list[float] = []
    counts = {"post": 0, "put": 0, "get": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            counts["post"] += 1
            if counts["post"] == 1:
                return httpx.Response(429, headers={"Retry-After": "12"})
            if counts["post"] == 2:
                return httpx.Response(503)
            return httpx.Response(200, json={"code": 0, "data": {}})
        if request.method == "PUT":
            counts["put"] += 1
            if counts["put"] == 1:
                raise httpx.ReadError("reset")
            return httpx.Response(200)
        counts["get"] += 1
        if counts["get"] == 1:
            raise httpx.RemoteProtocolError("rst")
        return httpx.Response(200, content=b"PK\x03\x04")

    client = MinerUClient(
        "unused-cache",
        api_key="mineru-key",
        base_url="https://mineru.test/api/v4",
        transport=httpx.MockTransport(handler),
        sleep_fn=sleeps.append,
        max_retries=3,
        retry_backoff_s=0.25,
        trust_env=False,
        allowed_download_hosts=("cdn.test", "mineru.test", "upload.test"),
    )
    assert client._trust_env is False
    assert client._client._trust_env is False
    posted = client._api("POST", "https://mineru.test/api/v4/file-urls/batch", json={"a": 1})
    assert posted.status_code == 200
    assert counts["post"] == 3
    assert sleeps[0] == 10.0
    client._upload_pdf("https://upload.test/object", b"%PDF")
    assert counts["put"] == 2
    blob = client._download_zip("https://cdn.test/z.zip")
    assert blob.startswith(b"PK")
    assert counts["get"] == 2
    client.close()

    bad_counts = {"n": 0}

    def bad(_request: httpx.Request) -> httpx.Response:
        bad_counts["n"] += 1
        return httpx.Response(400, text="no")

    with MinerUClient(
        "unused-cache",
        api_key="mineru-key",
        transport=httpx.MockTransport(bad),
        sleep_fn=sleeps.append,
        max_retries=3,
        allowed_download_hosts=("upload.test",),
    ) as closed:
        response = closed._api("GET", "https://mineru.test/nope")
        assert response.status_code == 400
        with pytest.raises(MinerUHTTPError):
            closed._upload_pdf("https://upload.test/missing", b"%PDF")
    assert bad_counts["n"] == 2


def test_dashscope_retries_read_error_and_optional_max_tokens(tmp_path: Any) -> None:
    sleeps: list[float] = []
    state = {"n": 0}

    def explode(_request: httpx.Request) -> httpx.Response:
        state["n"] += 1
        raise httpx.ReadError("reset")

    with (
        DashScopeClient(
            tmp_path / "fail",
            api_key="sk-test",
            transport=httpx.MockTransport(explode),
            sleep_fn=sleeps.append,
            max_retries=1,
            trust_env=False,
        ) as client,
        pytest.raises(DashScopeError, match=r"DashScope request failed \(ReadError\)"),
    ):
        client.extract_structured("a" * 64, [{"role": "user", "content": "x"}], "qwen-plus", "p", "s")
    assert state["n"] == 2
    assert client._trust_env is False

    seen: list[dict[str, Any]] = []

    def ok(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "{}"}}]},
        )

    with DashScopeClient(
        tmp_path / "ok",
        api_key="sk-test",
        transport=httpx.MockTransport(ok),
        trust_env=False,
    ) as client:
        assert client._client._trust_env is False
        client.extract_structured(
            "b" * 64,
            [{"role": "user", "content": "limited"}],
            "qwen-plus",
            "p",
            "s",
            max_tokens=4096,
        )
        client.extract_structured(
            "c" * 64,
            [{"role": "user", "content": "plain"}],
            "qwen-plus",
            "p",
            "s",
        )
    assert seen[0]["max_tokens"] == 4096
    assert "max_tokens" not in seen[1]
    assert seen[1]["temperature"] == 0


def test_literature_noise_drops_boilerplate_and_keeps_prose() -> None:
    dropped = (
        "Author Contributions\nA.B. designed the study.",
        "Funding\nThis work was supported by a grant.",
        "Conflicts of Interest\nThe authors declare none.",
        "Data Availability\nData are in the supplement.",
        "Institutional Review Board Statement\nNot applicable.",
        "Acknowledgments\nWe thank the lab.",
        "Supplementary Materials\nThe following are available.",
        "Received: 12 January 2020\nAccepted: 2 March 2020",
        "Abbreviations\nGF, glass fiber.",
        "ORCID 0000-0001-2345-6789",
        "Figure 3. SEM images of the fracture surface.",
        "Fig. 2. Stress-strain curves of the films.",
    )
    for body in dropped:
        assert is_literature_noise_hit(_hit(body_text=body)), body

    kept = "As shown in Figure 3, annealing increases crystallinity of the film."
    assert not is_literature_noise_hit(_hit(body_text=kept))
    assert not is_literature_noise_hit(
        _hit(block_type="table", body_text="Figure 3. SEM images of the fracture surface.")
    )
    assert not is_literature_noise_hit(
        _hit(doc_type="TDS", body_text="Funding\nSupplier note.")
    )


def test_answer_prompt_is_answer_v3_and_forbids_extrapolation() -> None:
    assert inspect.signature(dashscope_answer_synthesizer).parameters["prompt_version"].default == (
        "answer-v7"
    )
    assert "explicitly written in the passages" in _SYSTEM_PROMPT
    assert "low shrinkage" in _SYSTEM_PROMPT
    assert "significantly decreased" in _SYSTEM_PROMPT
    assert "Do not blend or generalize mechanisms" in _SYSTEM_PROMPT
    assert "uncited summary" in _SYSTEM_PROMPT
    captured: dict[str, Any] = {}

    class _Client:
        def extract_structured(self, *args: Any, **_kwargs: Any) -> SimpleNamespace:
            captured["args"] = args
            return SimpleNamespace(content="cited")

    dashscope_answer_synthesizer(_Client())("为什么？", [])  # type: ignore[arg-type]
    assert captured["args"][3] == "answer-v7"
    assert captured["args"][4] == "answer-v7"
