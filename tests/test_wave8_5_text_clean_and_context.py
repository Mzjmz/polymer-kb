"""Offline tests for W8-05: MinerU text cleaning, Unicode author denoise, and adjacent blocks."""

from __future__ import annotations

import time
from typing import Any, Self

import pytest

from polymer_kb.api.app import create_app
from polymer_kb.api.schemas import AdjacentBlockContext, EvidenceSourceResponse
from polymer_kb.api.service import PolymerKBService
from polymer_kb.domain.text_clean import clean_mineru_text
from polymer_kb.ingestion.block_builder import build_parsed_blocks
from polymer_kb.ingestion.table_grid import _leading_marker
from polymer_kb.mcp.server import create_mcp_server
from polymer_kb.query.answerer import (
    _is_highlight_metadata_sentence,
    extract_evidence_highlights,
)
from polymer_kb.query.retriever import EvidenceItem, is_literature_noise_hit
from polymer_kb.sync.milvus_store import SearchHit
from polymer_kb.sync.property_card import build_parsed_chunk

# ---------------------------------------------------------------------------
# 1. clean_mineru_text
# ---------------------------------------------------------------------------


def test_clean_mineru_text_real_db_pua_and_ligatures() -> None:
    assert (
        clean_mineru_text("in is highly <sup>\ue104</sup>ammable and o\ue09den fails")
        == "in is highly flammable and often fails"
    )
    assert clean_mineru_text("eased signi<sup>\ue103</sup>cantly") == "eased significantly"
    assert clean_mineru_text("ole<sup>\ue103</sup>ns") == "olefins"
    assert clean_mineru_text("Niknejad<sup>1,2\uf02a</sup>") == "Niknejad¹,²*"
    assert clean_mineru_text("\ufb00 \ufb01 \ufb02 \ufb03 \ufb04 \ufb05 \ufb06") == (
        "ff fi fl ffi ffl st st"
    )


def test_clean_mineru_text_modes_sup_sub_and_tags() -> None:
    # Storage mode
    assert clean_mineru_text("results<sup>1-5</sup>", mode="storage") == "results¹⁻⁵"
    assert clean_mineru_text("model<sup>6</sup>", mode="storage") == "model⁶"
    assert clean_mineru_text("studies<sup>6,8</sup>", mode="storage") == "studies⁶,⁸"
    assert clean_mineru_text("10<sup>-3</sup>", mode="storage") == "10⁻³"
    assert clean_mineru_text("10<sup>−3</sup>", mode="storage") == "10⁻³"
    assert clean_mineru_text("Niknejad<sup>1,2*</sup>", mode="storage") == "Niknejad¹,²*"
    assert clean_mineru_text("25<sup>th</sup>", mode="storage") == "25th"
    assert clean_mineru_text("Brand<sup>®</sup>", mode="storage") == "Brand®"
    assert clean_mineru_text("CO<sub>2</sub> and H<sub>2</sub>O", mode="storage") == (
        "CO₂ and H₂O"
    )
    assert clean_mineru_text("T<sub>g</sub>", mode="storage") == "Tg"
    assert clean_mineru_text("a<sup> </sup>b", mode="storage") == "ab"
    assert clean_mineru_text("x<SUP>2</SUP>", mode="storage") == "x²"

    # Search mode
    assert clean_mineru_text("results<sup>1-5</sup>", mode="search") == "results"
    assert clean_mineru_text("studies<sup>6,8</sup>.", mode="search") == "studies."
    assert clean_mineru_text("alpha<sup>1,2*</sup>beta", mode="search") == "alpha beta"
    assert clean_mineru_text("25<sup>th</sup>", mode="search") == "25th"
    assert clean_mineru_text("CO<sub>2</sub>", mode="search") == "CO2"
    assert (
        clean_mineru_text("highly <sup>\ue104</sup>ammable o\ue09den", mode="search")
        == "highly flammable often"
    )

    # Footnote mode
    assert clean_mineru_text("<sup>1</sup>) dry as molded", mode="footnote") == (
        "1) dry as molded"
    )
    assert clean_mineru_text("<sup>*</sup> typical value", mode="footnote") == (
        "* typical value"
    )
    assert clean_mineru_text("CO<sub>2</sub> purged", mode="footnote") == "CO2 purged"

    # Bare tags only; attributes and other tags stay intact.
    assert clean_mineru_text('<sup class="fn">1</sup>', mode="storage") == (
        '<sup class="fn">1</sup>'
    )
    assert clean_mineru_text("<script>alert(1)</script>", mode="storage") == (
        "<script>alert(1)</script>"
    )
    assert clean_mineru_text("<sup>a<b>c</b></sup>", mode="storage") == (
        "<sup>a<b>c</b></sup>"
    )


def test_clean_mineru_text_preserves_latex_math_and_unescapes_outside() -> None:
    src = (
        r"Author \* with $W_{1}$ and $\leqslant$ and $100\%$ and $a \* b$ "
        r"plus $$E = mc^{2} \text{ <sup>x</sup>}$$ and CO<sub>2</sub>"
    )
    out = clean_mineru_text(src, mode="storage")
    assert out.startswith("Author * with ")
    assert r"$W_{1}$" in out
    assert r"$\leqslant$" in out
    assert r"$100\%$" in out
    assert r"$a \* b$" in out
    assert r"$$E = mc^{2} \text{ <sup>x</sup>}$$" in out
    assert out.endswith("and CO₂")

    # Escaped dollar sign outside math must not swallow following superscript.
    assert clean_mineru_text(r"cost \$5 ref<sup>1</sup>", mode="storage") == (
        r"cost \$5 ref¹"
    )


def test_clean_mineru_text_p1_5_currency_guard_and_backslash_parity() -> None:
    assert (
        clean_mineru_text("price $50 and <sup>1</sup> and $100", mode="storage")
        == "price $50 and ¹ and $100"
    )
    assert (
        clean_mineru_text("price $50 and $100 $W_{1}$ <sup>2</sup>", mode="storage")
        == "price $50 and $100 $W_{1}$ ²"
    )
    assert (
        clean_mineru_text(r"foo \\$W_{1}$ <sup>2</sup> $x$", mode="storage")
        == r"foo \\$W_{1}$ ² $x$"
    )
    assert clean_mineru_text(r"foo \\* bar", mode="storage") == r"foo \\* bar"
    assert clean_mineru_text(r"foo \* bar", mode="storage") == "foo * bar"
    assert clean_mineru_text(r"foo \\\* bar", mode="storage") == r"foo \\* bar"
    assert clean_mineru_text(r"foo \\\\* bar", mode="storage") == r"foo \\\\* bar"
    assert (
        clean_mineru_text("cost $50,000 - $10k and <sup>3</sup>", mode="storage")
        == "cost $50,000 - $10k and ³"
    )
    assert (
        clean_mineru_text("formula $2x + 1$ <sup>3</sup>", mode="storage")
        == "formula $2x + 1$ ³"
    )
    assert (
        clean_mineru_text("value $100 = 50 + 50$ <sup>3</sup>", mode="storage")
        == "value $100 = 50 + 50$ ³"
    )
    assert (
        clean_mineru_text("power $10^{3}$ <sup>4</sup>", mode="storage")
        == "power $10^{3}$ ⁴"
    )


def test_clean_mineru_text_p1_1_leading_sup_spacing() -> None:
    assert (
        clean_mineru_text("<sup>a</sup>Data adapted from ref. 22", mode="footnote")
        == "a Data adapted from ref. 22"
    )
    assert (
        clean_mineru_text("<sup>a</sup>Data adapted from ref. 22", mode="storage")
        == "a Data adapted from ref. 22"
    )
    assert clean_mineru_text("<sup>a</sup>0 wt %", mode="footnote") == "a 0 wt %"
    assert clean_mineru_text("<sup>a</sup>0 wt %", mode="storage") == "a 0 wt %"
    assert clean_mineru_text("<sup>1</sup>Dry as molded", mode="footnote") == "1 Dry as molded"
    assert clean_mineru_text("<sup>1</sup>Dry as molded", mode="storage") == "¹ Dry as molded"
    assert clean_mineru_text("Note: <sup>a</sup>Data", mode="footnote") == "Note: a Data"
    # Non-leading superscripts must stay glued.
    assert clean_mineru_text("10<sup>-3</sup>m", mode="storage") == "10⁻³m"


def test_clean_mineru_text_p1_2_search_mode_grade_boundaries() -> None:
    out_sup = clean_mineru_text(
        "Zytel 70G33L<sup>a</sup> and UL94 V-0<sup>*</sup>", mode="search"
    )
    assert out_sup == "Zytel 70G33L a and UL94 V-0"

    out_sub = clean_mineru_text("Zytel 70G33L<sub>NC010</sub> test", mode="search")
    assert out_sub == "Zytel 70G33L NC010 test"

    assert clean_mineru_text("Zytel 70G33L<sub>2</sub>", mode="search") == "Zytel 70G33L 2"
    assert clean_mineru_text("CO<sub>2</sub> and H<sub>2</sub>O", mode="search") == (
        "CO2 and H2O"
    )
    assert (
        clean_mineru_text(
            "SiO<sub>2</sub>, TiO<sub>2</sub>, CH<sub>3</sub>, Mg(OH)<sub>2</sub>",
            mode="search",
        )
        == "SiO2, TiO2, CH3, Mg(OH)2"
    )
    assert clean_mineru_text("70G33L<sup>1</sup>foo", mode="search") == "70G33L foo"
    assert clean_mineru_text("Grade A<sub>2</sub>", mode="search") == "Grade A 2"

    doc_row = {
        "doc_id": "doc_p1_2",
        "doc_type": "TDS",
        "polymer_family": "PA66",
        "scope_tag": "public",
    }
    chunk_sup = build_parsed_chunk(
        {
            "block_id": "blk_sup",
            "block_type": "text",
            "page_no": 1,
            "section_path": "Properties",
            "content_text": "Zytel 70G33L<sup>a</sup> and UL94 V-0<sup>*</sup>",
            "bbox": [],
        },
        doc_row,
    )
    tokens_sup = chunk_sup.exact_tokens.split()
    assert "70G33L" in tokens_sup
    assert "70G33LA" not in tokens_sup

    chunk_sub = build_parsed_chunk(
        {
            "block_id": "blk_sub",
            "block_type": "text",
            "page_no": 1,
            "section_path": "Properties",
            "content_text": "Zytel 70G33L<sub>NC010</sub> test",
            "bbox": [],
        },
        doc_row,
    )
    tokens_sub = chunk_sub.exact_tokens.split()
    assert "70G33L" in tokens_sub
    assert "NC010" in tokens_sub
    assert "70G33LNC010" not in tokens_sub


def test_clean_mineru_text_linear_time_and_invalid_mode() -> None:
    tricky = ("$ unclosed " * 2000) + ("\n\n" + "x<sup>1-5</sup> ") * 2000
    t0 = time.perf_counter()
    cleaned = clean_mineru_text(tricky, mode="storage")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 250.0, f"Expected linear time, got {elapsed_ms:.1f} ms"
    assert "x¹⁻⁵" in cleaned

    with pytest.raises(ValueError, match="unsupported"):
        clean_mineru_text("abc", mode="invalid")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 2. Wiring: block_builder, property_card, answerer highlights
# ---------------------------------------------------------------------------


def test_block_builder_cleans_text_heading_footnote_but_preserves_table_and_formula() -> None:
    payload = [
        {
            "type": "title",
            "page_idx": 0,
            "bbox": [40, 20, 500, 40],
            "text": "Flame <sup>\ue103</sup>lm heading<sup>1</sup>",
            "text_level": 1,
        },
        {
            "type": "text",
            "page_idx": 0,
            "bbox": [40, 60, 500, 100],
            "text": "in is highly <sup>\ue104</sup>ammable and o\ue09den fails<sup>1-5</sup>",
        },
        {
            "type": "footnote",
            "page_idx": 0,
            "bbox": [40, 700, 500, 720],
            "text": "<sup>1</sup>) dry as molded",
        },
        {
            "type": "equation",
            "page_idx": 0,
            "bbox": [40, 200, 500, 240],
            "latex": r"W_{1} \leqslant 100\% \* x",
        },
        {
            "type": "table",
            "page_idx": 0,
            "bbox": [40, 300, 500, 500],
            "table_body": (
                "<table><thead><tr><th>Property</th><th>Value</th></tr></thead>"
                "<tbody><tr><td>Strength</td><td>100<sup>1</sup></td></tr></tbody></table>"
            ),
        },
    ]
    drafts = build_parsed_blocks("doc_clean", "run_1", payload)
    by_type = {d.block_type: d for d in drafts}

    assert by_type["heading"].content_text == "Flame film heading¹"
    assert by_type["text"].content_text == "in is highly flammable and often fails¹⁻⁵"
    assert by_type["text"].section_path == "Flame film heading¹"
    assert by_type["footnote"].content_text == "1) dry as molded"
    assert _leading_marker(by_type["footnote"].content_text) == "1"
    assert by_type["formula"].content_latex == r"W_{1} \leqslant 100\% \* x"
    assert "<sup>1</sup>" in (by_type["table"].content_html or "")


def test_block_builder_p1_1_preserves_footnote_binding_before_cleaning() -> None:
    payload = [
        {
            "type": "table",
            "page_idx": 0,
            "bbox": [40, 100, 500, 300],
            "table_body": (
                "<table><thead><tr><th>Property</th><th>Value</th></tr></thead>"
                "<tbody>"
                "<tr><td>Strength</td><td>100<sup>a</sup></td></tr>"
                "<tr><td>Elongation</td><td>5<sup>1</sup></td></tr>"
                "</tbody></table>"
            ),
        },
        {
            "type": "text",
            "page_idx": 0,
            "bbox": [40, 310, 500, 330],
            "text": "<sup>a</sup>Data adapted from ref. 22",
        },
        {
            "type": "footnote",
            "page_idx": 0,
            "bbox": [40, 340, 500, 360],
            "text": "<sup>1</sup>0 wt % filler",
        },
    ]
    drafts = build_parsed_blocks("doc_fn_bind", "run_1", payload)
    table = next(d for d in drafts if d.block_type == "table")
    text_note = next(d for d in drafts if d.block_type == "text")
    fn_note = next(d for d in drafts if d.block_type == "footnote")

    assert text_note.block_id in table.linked_footnote_ids
    assert fn_note.block_id in table.linked_footnote_ids
    assert text_note.content_text == "a Data adapted from ref. 22"
    assert fn_note.content_text == "1 0 wt % filler"
    assert table.linked_footnote_text is not None
    assert "<sup>" not in table.linked_footnote_text
    assert "a Data adapted from ref. 22" in table.linked_footnote_text
    assert "1 0 wt % filler" in table.linked_footnote_text
    assert "<sup>a</sup>" in (table.content_html or "")
    assert "<sup>1</sup>" in (table.content_html or "")


def test_property_card_build_parsed_chunk_uses_search_mode_clean_for_searchable_text() -> None:
    doc_row = {
        "doc_id": "doc_1",
        "doc_type": "PAPER",
        "polymer_family": "PA66",
        "scope_tag": "public",
    }
    text_block = {
        "block_id": "blk_txt",
        "block_type": "text",
        "page_no": 1,
        "section_path": "Results",
        "content_text": "CO<sub>2</sub> makes it <sup>\ue104</sup>ammable<sup>1-5</sup>",
        "bbox": [],
    }
    chunk = build_parsed_chunk(text_block, doc_row)
    assert chunk.body_text == text_block["content_text"]
    assert "CO2 makes it flammable" in chunk.searchable_text
    assert "<sup>" not in chunk.searchable_text
    assert "1-5" not in chunk.searchable_text

    formula_block = {
        "block_id": "blk_eq",
        "block_type": "formula",
        "page_no": 1,
        "section_path": "Model",
        "content_latex": r"$W_{1}$ \* <sup>2</sup>",
        "bbox": [],
    }
    eq_chunk = build_parsed_chunk(formula_block, doc_row)
    assert eq_chunk.searchable_text.endswith(r"$W_{1}$ \* <sup>2</sup>")


def test_extract_evidence_highlights_cleans_frozen_v1_chunks() -> None:
    item = EvidenceItem(
        chunk_id="chk_1",
        chunk_kind="parsed_chunk",
        block_type="text",
        evidence_role="literature_text",
        can_promote_numbers_as_verified_fact=False,
        doc_id="doc_1",
        block_id="blk_1",
        doc_type="PAPER",
        polymer_family="PA66",
        canonical_grade="",
        page_no=2,
        bbox_json="",
        trust_level="raw_fact",
        scope_tag="public",
        header_context="",
        body_text=(
            "The resin is highly <sup>\ue104</sup>ammable and o\ue09den fails "
            "during testing<sup>1-5</sup>."
        ),
        footnote_text="",
        searchable_text="",
        retrieval_score=0.9,
        rerank_score=0.8,
        channels=("bm25",),
    )
    highlights = extract_evidence_highlights([item], "flammable testing")
    assert len(highlights) == 1
    assert highlights[0]["excerpt"] == (
        "The resin is highly flammable and often fails during testing¹⁻⁵."
    )


# ---------------------------------------------------------------------------
# 3. Unicode-accented author byline denoise
# ---------------------------------------------------------------------------


def _paper_hit(body: str) -> SearchHit:
    return SearchHit(
        chunk_id="chk_p",
        score=0.5,
        chunk_kind="parsed_chunk",
        block_type="text",
        doc_id="doc_paper",
        block_id="blk_p",
        doc_type="PAPER",
        polymer_family="PA66",
        canonical_grade="",
        page_no=1,
        bbox_json="[]",
        trust_level="raw_fact",
        is_searchable=True,
        scope_tag="public",
        header_context="Introduction",
        body_text=body,
        footnote_text="",
        searchable_text=body,
        exact_tokens="",
        channels=("bm25",),
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            r"Joaquín Marco-Sanjuan , Carlos Lazaro-Herdez , Mario Miranda-Pinzon and Octavio Fenollar \*",
            True,
        ),
        ("José García-López, François Müller and Åsa Lindqvist *", True),
        ("Łukasz Kowalski, Jean-François Gérard and María Pérez *", True),
        ("Sodium Chloride, Calcium Carbonate, Magnesium Hydroxide", False),
        ("Red Phosphorus, Melamine Cyanurate and Ammonium Polyphosphate", False),
        ("Łódź University, Kraków Institute *", False),
        ("Niknejad & Hadi Zarei", False),
        ("Yiwen Wang<sup>1,2</sup>, John Smith<sup>1</sup>, Jane Doe<sup>2</sup>", True),
        ("John Smith<sup>1,2</sup>, Jane Doe<sup>1</sup> and Bob Lee<sup>2</sup>", True),
        (
            "José García-López<sup>1</sup>, François Müller<sup>2</sup> and Åsa Lindqvist<sup>1</sup>",
            True,
        ),
        ("John Smith<sup>1,2\uf02a</sup>, Jane Doe<sup>1</sup>", True),
        ("Niknejad<sup>1,2\uf02a</sup> & Hadi Zarei", True),
        ("Niknejad¹,²* & Hadi Zarei", True),
        (r"Hongbo Li <sup>1,2,</sup>\*, Jiamin Wang <sup>1</sup>, Chao Liu <sup>2</sup>", True),
    ],
)
def test_unicode_author_bylines_and_chemical_lists(text: str, expected: bool) -> None:
    assert is_literature_noise_hit(_paper_hit(text)) is expected
    assert _is_highlight_metadata_sentence(text) is expected
    if "<sup>" in text:
        cleaned = clean_mineru_text(text, mode="storage")
        assert is_literature_noise_hit(_paper_hit(cleaned)) is expected
        assert _is_highlight_metadata_sentence(cleaned) is expected


def test_unicode_author_byline_linear_time_guard() -> None:
    for adversarial in (
        "Ab Cd " + "1" * 40 + ", Ee Ff!",
        "Ab Cd " + "1" * 40 + ", Ee Ff",
        "Ab Cd " + "¹," * 20 + " Ee Ff",
        "Ab Cd <sup>" + "1" * 30 + "</sup>, Ee Ff",
    ):
        t0 = time.perf_counter()
        is_literature_noise_hit(_paper_hit(adversarial))
        _is_highlight_metadata_sentence(adversarial)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 5.0, f"Expected <5 ms for {adversarial!r}, got {elapsed_ms:.2f} ms"


# ---------------------------------------------------------------------------
# 4. EvidenceSourceResponse.adjacent_blocks
# ---------------------------------------------------------------------------


class _FakeNeighborCursor:
    def __init__(self, conn: _FakeNeighborConn) -> None:
        self.conn = conn
        self._rows: list[dict[str, Any]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, sql: str, params: dict[str, Any]) -> None:
        self.conn.calls.append((sql, dict(params)))
        if "pb.reading_order_idx BETWEEN" in sql:
            doc_id = params["doc_id"]
            scope = params["scope"]
            exclude = params["block_id"]
            lo = params["lo"]
            hi = params["hi"]
            self._rows = [
                row
                for row in self.conn.blocks
                if row["doc_id"] == doc_id
                and row["scope_tag"] == scope
                and row["is_active_parse"] is True
                and row["block_id"] != exclude
                and row.get("reading_order_idx") is not None
                and lo <= row["reading_order_idx"] <= hi
            ]
            self._rows.sort(key=lambda r: r["reading_order_idx"])
        elif "FROM parsed_blocks pb" in sql:
            bid = params["block_id"]
            scope = params["scope"]
            self._rows = [
                row
                for row in self.conn.blocks
                if row["block_id"] == bid and row["scope_tag"] == scope
            ]
        else:
            self._rows = []

    def fetchone(self) -> dict[str, Any] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict[str, Any]]:
        return list(self._rows)


class _FakeNeighborConn:
    def __init__(self, blocks: list[dict[str, Any]]) -> None:
        self.blocks = blocks
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def cursor(self, **_kwargs: Any) -> _FakeNeighborCursor:
        return _FakeNeighborCursor(self)


def _block_row(
    block_id: str,
    *,
    doc_id: str = "doc_1",
    scope_tag: str = "public",
    page_no: int = 3,
    reading_order_idx: int | None = 10,
    block_type: str = "text",
    is_active_parse: bool = True,
    content_text: str | None = None,
    content_latex: str | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "block_id": block_id,
        "doc_id": doc_id,
        "is_active_parse": is_active_parse,
        "page_no": page_no,
        "page_span": [page_no],
        "block_type": block_type,
        "section_path": "Results",
        "bbox": [],
        "content_text": content_text,
        "content_html": None,
        "content_latex": content_latex,
        "table_grid_json": None,
        "linked_footnote_ids": [],
        "linked_footnote_text": None,
        "is_cross_page_merged": False,
        "merge_audit_json": None,
        "doc_revision": "r1",
        "is_latest_revision": True,
        "doc_type": "PAPER",
        "polymer_family": "PA66",
        "manufacturer": None,
        "scope_tag": scope_tag,
        "file_name": "paper.pdf",
        "source_url": None,
        "parser_fingerprint": "fp",
        "parse_status": "ready_for_index",
    }
    if reading_order_idx is not None:
        row["reading_order_idx"] = reading_order_idx
    return row


def test_get_evidence_source_returns_scoped_adjacent_blocks() -> None:
    blocks = [
        _block_row("blk_prev", page_no=3, reading_order_idx=9, content_text="Previous paragraph"),
        _block_row("blk_cur", page_no=3, reading_order_idx=10, content_text="Defined as:"),
        _block_row(
            "blk_eq_next_page",
            page_no=4,
            reading_order_idx=11,
            block_type="formula",
            content_latex=r"E = \sigma / \varepsilon",
        ),
        _block_row(
            "blk_next_page_text",
            page_no=4,
            reading_order_idx=12,
            block_type="text",
            content_text="Unrelated text on next page",
        ),
        _block_row(
            "blk_table",
            page_no=3,
            reading_order_idx=13,
            block_type="table",
            content_text="table text",
        ),
        _block_row(
            "blk_inactive",
            page_no=3,
            reading_order_idx=14,
            is_active_parse=False,
            content_text="stale",
        ),
        _block_row(
            "blk_foreign_scope",
            scope_tag="project:secret",
            page_no=3,
            reading_order_idx=11,
            content_text="secret",
        ),
        _block_row(
            "blk_no_idx",
            page_no=3,
            reading_order_idx=None,
            content_text="legacy mock",
        ),
    ]
    conn = _FakeNeighborConn(blocks)
    svc = PolymerKBService(conn=conn)

    res = svc.get_evidence_source("blk_cur", caller_scope_filter="public")
    assert isinstance(res, EvidenceSourceResponse)
    assert res.found is True
    assert res.reading_order_idx == 10
    assert [(b.relation, b.block_id, b.block_type) for b in res.adjacent_blocks] == [
        ("prev", "blk_prev", "text"),
        ("next", "blk_eq_next_page", "formula"),
    ]
    assert isinstance(res.adjacent_blocks[0], AdjacentBlockContext)
    assert res.adjacent_blocks[1].content_latex == r"E = \sigma / \varepsilon"

    # Neighbor SQL must enforce scope_tag and is_active_parse and must not filter block_type.
    nb_sqls = [sql for sql, _ in conn.calls if "pb.reading_order_idx BETWEEN" in sql]
    assert len(nb_sqls) == 1
    assert "rd.scope_tag = %(scope)s" in nb_sqls[0]
    assert "pb.is_active_parse = TRUE" in nb_sqls[0]
    assert "pb.block_type IN" not in nb_sqls[0]

    # Table, inactive, and missing reading_order_idx skip neighbor query.
    calls_before = len(conn.calls)
    assert svc.get_evidence_source("blk_table", caller_scope_filter="public").adjacent_blocks == []
    assert (
        svc.get_evidence_source("blk_inactive", caller_scope_filter="public").adjacent_blocks == []
    )
    assert svc.get_evidence_source("blk_no_idx", caller_scope_filter="public").adjacent_blocks == []
    assert not any(
        "pb.reading_order_idx BETWEEN" in sql for sql, _ in conn.calls[calls_before:]
    )


def test_get_evidence_source_p1_4_strict_contiguity() -> None:
    # 1. text(10) -> table(11) -> formula(12): MUST NOT jump over table.
    conn_table = _FakeNeighborConn(
        [
            _block_row("t10", page_no=1, reading_order_idx=10, content_text="before table"),
            _block_row("tbl11", page_no=1, reading_order_idx=11, block_type="table"),
            _block_row(
                "eq12",
                page_no=1,
                reading_order_idx=12,
                block_type="formula",
                content_latex="y = mx + b",
            ),
        ]
    )
    res_table = PolymerKBService(conn=conn_table).get_evidence_source(
        "t10", caller_scope_filter="public"
    )
    assert res_table.reading_order_idx == 10
    assert res_table.adjacent_blocks == []

    # 2. text(10, p=1) -> text(11, p=2) -> formula(12, p=2): MUST NOT jump over cross-page text.
    conn_xpage = _FakeNeighborConn(
        [
            _block_row("t10", page_no=1, reading_order_idx=10, content_text="p1 text"),
            _block_row("t11", page_no=2, reading_order_idx=11, content_text="p2 text"),
            _block_row(
                "eq12",
                page_no=2,
                reading_order_idx=12,
                block_type="formula",
                content_latex="z = 1",
            ),
        ]
    )
    res_xpage = PolymerKBService(conn=conn_xpage).get_evidence_source(
        "t10", caller_scope_filter="public"
    )
    assert res_xpage.adjacent_blocks == []

    # 3. text(45, p=3) -> text(46, p=3) -> formula(47, p=3) -> text(48, p=3): returns all three.
    conn_ok = _FakeNeighborConn(
        [
            _block_row("t45", page_no=3, reading_order_idx=45, content_text="prev"),
            _block_row("t46", page_no=3, reading_order_idx=46, content_text="anchor"),
            _block_row(
                "eq47",
                page_no=3,
                reading_order_idx=47,
                block_type="formula",
                content_latex="a + b = c",
            ),
            _block_row("t48", page_no=3, reading_order_idx=48, content_text="where a is"),
        ]
    )
    res_ok = PolymerKBService(conn=conn_ok).get_evidence_source(
        "t46", caller_scope_filter="public"
    )
    assert res_ok.reading_order_idx == 46
    assert [(b.relation, b.reading_order_idx, b.block_type) for b in res_ok.adjacent_blocks] == [
        ("prev", 45, "text"),
        ("next", 47, "formula"),
        ("next", 48, "text"),
    ]


def test_openapi_paths_and_mcp_tool_count_invariants() -> None:
    app = create_app(PolymerKBService())
    paths = app.openapi()["paths"]
    assert len(paths) == 15

    mcp = create_mcp_server(PolymerKBService())
    import asyncio

    tools = asyncio.run(mcp.list_tools())
    assert len(tools) == 4
