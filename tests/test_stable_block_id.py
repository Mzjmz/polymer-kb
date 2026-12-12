"""Stable block ids and parser-schema contract (PRD §3.1 / §6.1)."""

from __future__ import annotations

import copy
import hashlib

import pytest

from polymer_kb.domain.identity import (
    ParserSchemaContractError,
    assert_parser_schema_contract,
    assign_block_ids,
    compute_block_id,
    compute_parser_fingerprint,
    compute_schema_signature,
    normalize_block_text,
    quantize_bbox,
)

_DOC = "doc_zytel_70g33l"


def _box(x0: float, y0: float, x1: float, y1: float, page: int = 1) -> dict[str, object]:
    return {
        "page": page,
        "coords": [x0, y0, x1, y1],
        "page_size": [1000.0, 1000.0],
    }


def _block(
    content: str,
    *,
    block_type: str = "text",
    page_no: int = 1,
    bbox: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "doc_id": _DOC,
        "page_no": page_no,
        "block_type": block_type,
        "content": content,
        "bbox": bbox or _box(100, 200, 400, 280),
    }


def test_block_id_matches_sha256_formula() -> None:
    content = "Tensile   strength\n185 MPa"
    bbox = _box(100, 200, 400, 280)
    block_id = compute_block_id(_DOC, 2, "table", content, bbox)
    norm_text = normalize_block_text(content)
    bucket = quantize_bbox(bbox)
    digest = hashlib.sha256(f"{norm_text}|{bucket}".encode()).hexdigest()[:12]
    assert block_id == f"{_DOC}_p2_table_{digest}"
    assert len(digest) == 12


def test_whitespace_and_subgrid_nudge_keep_the_same_id() -> None:
    original = compute_block_id(_DOC, 1, "text", "Hello   world", _box(100, 200, 400, 280))
    folded = compute_block_id(_DOC, 1, "text", "Hello world", _box(100, 200, 400, 280))
    nudged = compute_block_id(_DOC, 1, "text", "Hello world", _box(100.1, 200.1, 400.1, 280.1))
    assert original == folded == nudged

    moved = compute_block_id(_DOC, 1, "text", "Hello world", _box(130, 200, 430, 280))
    assert moved != original


def test_unrelated_blocks_do_not_change_existing_ids() -> None:
    alpha = _block("alpha block")
    beta = _block("beta block", block_type="table", bbox=_box(100, 400, 800, 700))
    gamma = _block("gamma block", page_no=2, bbox=_box(40, 40, 200, 120, page=2))
    original = assign_block_ids([alpha, beta, gamma])

    extra = _block("footnote", block_type="footnote", bbox=_box(40, 900, 300, 960))
    inserted = assign_block_ids([extra, alpha, beta, gamma])
    assert inserted[1:] == original

    removed = assign_block_ids([alpha, gamma])
    assert removed == [original[0], original[2]]


def test_same_grid_text_collision_adds_c_suffix_without_mutating_input() -> None:
    block = _block("same text")
    assigned = assign_block_ids([block, block, block])
    assert assigned[1] == f"{assigned[0]}_c1"
    assert assigned[2] == f"{assigned[0]}_c2"

    pool = {assigned[0]}
    second = compute_block_id(
        _DOC,
        1,
        "text",
        "same text",
        block["bbox"],  # type: ignore[arg-type]
        pool,
    )
    assert second == f"{assigned[0]}_c1"
    assert pool == {assigned[0]}
    third = compute_block_id(
        _DOC,
        1,
        "text",
        "same text",
        block["bbox"],  # type: ignore[arg-type]
        {assigned[0], second},
    )
    assert third == f"{assigned[0]}_c2"


def test_schema_signature_ignores_values_and_key_order() -> None:
    payload = {
        "pdf_info": [
            {
                "page_idx": 0,
                "para_blocks": [
                    {
                        "type": "text",
                        "bbox": [0, 0, 10, 10],
                        "lines": [{"spans": [{"content": "Hi"}]}],
                    }
                ],
            }
        ]
    }
    reordered = {
        "pdf_info": [
            {
                "para_blocks": [
                    {
                        "lines": [{"spans": [{"content": "Yo"}]}],
                        "bbox": [9, 9, 12, 12],
                        "type": "table",
                    }
                ],
                "page_idx": 3,
            }
        ]
    }
    assert compute_schema_signature(payload) == compute_schema_signature(reordered)

    mutated = copy.deepcopy(payload)
    block = mutated["pdf_info"][0]["para_blocks"][0]
    block["block_type"] = block.pop("type")
    assert compute_schema_signature(mutated) != compute_schema_signature(payload)

    fingerprint = compute_parser_fingerprint("mineru-v4", payload)
    signature = compute_schema_signature(payload)
    assert fingerprint == f"mineru-v4:{signature[:8]}"
    assert compute_parser_fingerprint("mineru-v4", mutated) != fingerprint
    assert compute_parser_fingerprint("mineru-v4-alt", payload) != fingerprint


def test_parser_schema_contract_rejects_missing_keys() -> None:
    payload = {
        "pdf_info": [
            {
                "para_blocks": [
                    {"type": "text", "bbox": [0, 0, 1, 1]},
                ]
            }
        ]
    }
    required = [
        "pdf_info",
        "pdf_info.para_blocks.type",
        "pdf_info.para_blocks.bbox",
    ]
    assert_ok = compute_parser_fingerprint("mineru-v4", payload)
    assert_parser_schema_contract(payload, required)
    assert_parser_schema_contract(
        payload,
        {"pdf_info": {"para_blocks": {"type": None, "bbox": None}}},
    )
    assert assert_ok.startswith("mineru-v4:")

    mutated = copy.deepcopy(payload)
    mutated["pdf_info"][0]["para_blocks"][0]["block_type"] = mutated["pdf_info"][0][
        "para_blocks"
    ][0].pop("type")
    with pytest.raises(ParserSchemaContractError, match="para_blocks.type"):
        assert_parser_schema_contract(mutated, required)
    with pytest.raises(AssertionError):
        assert_parser_schema_contract(mutated, ["pdf_info.para_blocks.type"])
