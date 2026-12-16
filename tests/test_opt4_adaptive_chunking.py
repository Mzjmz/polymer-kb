"""Offline checks for adaptive cell-budget table chunking (OPT-4.1)."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from typing import Any

import pytest

from polymer_kb.clients.dashscope import CacheMissInOfflineModeError, DashScopeError
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.extractor import extract_block_properties
from polymer_kb.ingestion.grade_resolver import DocumentGradeContext


def _context() -> DocumentGradeContext:
    return DocumentGradeContext(polymer_family="MULTI", allow_sample_codes=True)


def _table(n_cols: int, n_data: int, content_hash: str) -> ParsedBlockDraft:
    header = [{"text": f"H{col}"} for col in range(n_cols)]
    cells = [header]
    for row_idx in range(1, n_data + 1):
        row = [{"text": f"r{row_idx}c{col}"} for col in range(n_cols)]
        if row_idx == n_data:
            row[0] = {"text": f"MARK{row_idx}"}
        cells.append(row)
    return ParsedBlockDraft(
        doc_id="doc-opt4",
        parser_run_id="run-opt4",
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
            "num_cols": n_cols,
            "cells": cells,
            "footnote_map": {},
        },
    )


class _ExtractClient:
    def __init__(
        self,
        *,
        fail_at: set[int] | None = None,
        error_factory: Any = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_at = fail_at or set()
        self.error_factory = error_factory

    def extract_structured(self, **kwargs: Any) -> SimpleNamespace:
        index = len(self.calls)
        self.calls.append(kwargs)
        if index in self.fail_at:
            factory = self.error_factory or (lambda i: DashScopeError(f"transient-{i}"))
            raise factory(index)
        payload = json.loads(kwargs["messages"][1]["content"])
        cells = payload["table_grid_json"]["cells"]
        source_row = len(cells) - 1
        for row_index, row in enumerate(cells):
            texts = [str(cell.get("text")) for cell in row if isinstance(cell, dict)]
            if any(text.startswith("MARK") for text in texts):
                source_row = row_index
        body = {
            "candidates": [
                {
                    "property_name_std": "tensile_strength",
                    "raw_value_str": str(index),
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


def _chunk_hashes(content_hash: str, spans: list[tuple[int, int]]) -> list[str]:
    return [
        hashlib.sha256(f"{content_hash}:rows:{start}:{end}".encode()).hexdigest()
        for start, end in spans
    ]


def test_narrow_four_column_table_stays_one_cache_compatible_call() -> None:
    client = _ExtractClient()
    block = _table(4, 10, "hash-narrow")
    extract_block_properties(block, _context(), client)  # type: ignore[arg-type]
    assert len(client.calls) == 1
    assert client.calls[0]["content_hash"] == "hash-narrow"
    assert client.calls[0].get("max_tokens") is None
    assert "max_tokens" not in client.calls[0]


def test_five_column_table_uses_six_row_batches_and_keeps_source_row() -> None:
    client = _ExtractClient()
    block = _table(5, 20, "hash-wide5")
    result = extract_block_properties(block, _context(), client)  # type: ignore[arg-type]
    spans = [(1, 6), (7, 12), (13, 18), (19, 20)]
    assert len(client.calls) == 4
    assert [call["content_hash"] for call in client.calls] == _chunk_hashes("hash-wide5", spans)
    assert [call["max_tokens"] for call in client.calls] == [4096, 4096, 4096, 4096]
    assert result.extraction_meta_json["effective_rows_per_call"] == 6
    assert result.extraction_meta_json["row_chunks"] == 4
    assert 20 in [item.source_row_idx for item in result.candidates]
    assert result.content_hash == "hash-wide5"


def test_seven_column_table_uses_four_row_batches() -> None:
    client = _ExtractClient()
    block = _table(7, 13, "hash-wide7")
    result = extract_block_properties(block, _context(), client)  # type: ignore[arg-type]
    spans = [(1, 4), (5, 8), (9, 12), (13, 13)]
    assert len(client.calls) == 4
    assert [call["content_hash"] for call in client.calls] == _chunk_hashes("hash-wide7", spans)
    assert result.extraction_meta_json["effective_rows_per_call"] == 4
    assert result.extraction_meta_json["row_chunks"] == 4


def test_fourteen_column_table_uses_two_row_batches() -> None:
    client = _ExtractClient()
    block = _table(14, 9, "hash-wide14")
    result = extract_block_properties(block, _context(), client)  # type: ignore[arg-type]
    spans = [(1, 2), (3, 4), (5, 6), (7, 8), (9, 9)]
    assert len(client.calls) == 5
    assert [call["content_hash"] for call in client.calls] == _chunk_hashes("hash-wide14", spans)
    assert result.extraction_meta_json["effective_rows_per_call"] == 2
    assert result.extraction_meta_json["row_chunks"] == 5


def test_partial_batch_failure_returns_succeeded_candidates() -> None:
    client = _ExtractClient(fail_at={1})
    block = _table(5, 20, "hash-partial")
    result = extract_block_properties(block, _context(), client)  # type: ignore[arg-type]
    assert len(client.calls) == 4
    assert [item.raw_value_str for item in result.candidates] == ["0", "2", "3"]
    assert result.extraction_meta_json["failed_chunks"] == [
        {"batch_idx": 1, "rows": [7, 12], "error": "DashScopeError"}
    ]
    assert result.extraction_meta_json["row_chunks"] == 4
    assert result.extraction_meta_json["effective_rows_per_call"] == 6


def test_total_batch_failure_reraises_last_dashscope_error() -> None:
    client = _ExtractClient(fail_at={0, 1, 2, 3})
    block = _table(5, 20, "hash-all-fail")
    with pytest.raises(DashScopeError, match="transient-3"):
        extract_block_properties(block, _context(), client)  # type: ignore[arg-type]
    assert len(client.calls) == 4


def test_cache_miss_in_any_batch_reraises_immediately() -> None:
    client = _ExtractClient(
        fail_at={1},
        error_factory=lambda _index: CacheMissInOfflineModeError("offline miss"),
    )
    block = _table(5, 20, "hash-offline")
    with pytest.raises(CacheMissInOfflineModeError, match="offline miss"):
        extract_block_properties(block, _context(), client)  # type: ignore[arg-type]
    assert len(client.calls) == 2
