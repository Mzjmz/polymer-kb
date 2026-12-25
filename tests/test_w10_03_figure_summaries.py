"""Tests for W10-03 optional image block retention, V2 figure chunks, and VLM enrichment."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from polymer_kb.ingestion.block_builder import (
    build_parsed_blocks,
    extract_image_block_drafts,
)
from polymer_kb.sync.property_card import (
    build_v2_parsed_chunks,
    format_figure_summary_text,
    is_figure_summary_block,
    is_ingest_noise_block,
)

_SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "enrich_figure_summaries.py"
_SPEC = importlib.util.spec_from_file_location("enrich_figure_summaries", _SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
_ENRICH = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = _ENRICH
_SPEC.loader.exec_module(_ENRICH)


_SQL001_ALLOWED_BLOCK_TYPES = frozenset({"text", "table", "formula", "footnote", "heading"})


def _sample_content_list() -> list[dict[str, Any]]:
    return [
        {"type": "title", "text": "3. Results and Discussion", "text_level": 1, "page_idx": 0, "bbox": [10, 10, 300, 30]},
        {"type": "text", "text": "Thermal stability was evaluated by TGA.", "page_idx": 0, "bbox": [10, 40, 400, 80]},
        {
            "type": "image",
            "img_path": "images/tga_curve.jpg",
            "image_caption": ["Figure 1. TGA curves of PVDF and PVDF-SiO2 composites."],
            "image_footnote": ["Tested under N2 at 10 C/min."],
            "page_idx": 0,
            "bbox": [20, 90, 420, 290],
        },
        {
            "type": "image",
            "img_path": "images/uncaptioned_1.jpg",
            "image_caption": [],
            "image_footnote": [],
            "page_idx": 1,
            "bbox": [0, 0, 0, 0],
        },
        {
            "type": "image",
            "img_path": "images/uncaptioned_2.jpg",
            "image_caption": [],
            "image_footnote": [],
            "page_idx": 1,
            "bbox": [0, 0, 0, 0],
        },
        {
            "type": "image",
            "img_path": "",
            "image_caption": [],
            "image_footnote": [],
            "page_idx": 1,
            "bbox": [10, 10, 20, 20],
        },
        {"type": "text", "text": "[Figure] Figure 1. TGA curves of PVDF and PVDF-SiO2 composites.", "page_idx": 0, "bbox": [20, 90, 420, 290]},
    ]


def test_build_parsed_blocks_backward_compat_vs_include_images() -> None:
    payload = _sample_content_list()
    default_blocks = build_parsed_blocks("doc_t1", "run_1", payload)
    explicit_false = build_parsed_blocks("doc_t1", "run_1", payload, include_image_blocks=False)
    assert [b.block_id for b in default_blocks] == [b.block_id for b in explicit_false]
    assert len(default_blocks) == 3
    assert all(b.merge_audit_json is None for b in default_blocks)

    with_images = build_parsed_blocks("doc_t1", "run_1", payload, include_image_blocks=True)
    # 3 core blocks + 3 valid images (empty img_path + empty caption skipped)
    assert len(with_images) == 6
    assert [b.reading_order_idx for b in with_images] == list(range(6))

    fig_blocks = [
        b
        for b in with_images
        if isinstance(b.merge_audit_json, dict) and b.merge_audit_json.get("kind") == "figure_summary"
    ]
    assert len(fig_blocks) == 3
    for fb in fig_blocks:
        assert fb.block_type in _SQL001_ALLOWED_BLOCK_TYPES
        assert fb.block_type == "text"
        assert fb.merge_audit_json is not None
        assert fb.merge_audit_json["evidence_role"] == "raw_figure_context"
        assert fb.merge_audit_json["vlm_enriched"] is False
        assert fb.section_path == "3. Results and Discussion"

    captioned = fig_blocks[0]
    assert captioned.caption == "Figure 1. TGA curves of PVDF and PVDF-SiO2 composites."
    assert captioned.content_text == "[Figure] Figure 1. TGA curves of PVDF and PVDF-SiO2 composites."
    assert captioned.merge_audit_json["img_path"] == "images/tga_curve.jpg"
    assert captioned.merge_audit_json["image_footnotes"] == ["Tested under N2 at 10 C/min."]

    # Uncaptioned figures with img_path retain deterministic distinct IDs
    uncap1, uncap2 = fig_blocks[1], fig_blocks[2]
    assert uncap1.caption is None
    assert uncap1.content_text == "[Figure] (uncaptioned figure)"
    assert uncap1.block_id != uncap2.block_id

    # Inline text block starting with identical "[Figure] ..." must NOT collide
    assert len({b.block_id for b in with_images}) == len(with_images)


def test_build_parsed_blocks_images_bypass_table_merge_and_footnote_binding() -> None:
    payload = [
        {
            "type": "table",
            "page_idx": 0,
            "bbox": [10, 100, 400, 220],
            "table_caption": ["Table 1. Tensile properties"],
            "table_body": "<table><tr><th>Sample</th><th>Strength (MPa)</th></tr><tr><td>A</td><td>60</td></tr></table>",
            "table_footnote": [],
        },
        {
            "type": "image",
            "img_path": "images/panel_a.jpg",
            "image_caption": ["(a) Stress-strain curve"],
            "page_idx": 0,
            "bbox": [10, 230, 400, 350],
        },
        {
            "type": "table",
            "page_idx": 1,
            "bbox": [10, 40, 400, 160],
            "table_caption": ["Table 1 (continued)"],
            "table_body": "<table><tr><th>Sample</th><th>Strength (MPa)</th></tr><tr><td>B</td><td>72</td></tr></table>",
            "table_footnote": [],
        },
    ]
    blocks = build_parsed_blocks("doc_tm", "run_1", payload, include_image_blocks=True)
    fig_blocks = [
        b
        for b in blocks
        if isinstance(b.merge_audit_json, dict) and b.merge_audit_json.get("kind") == "figure_summary"
    ]
    assert len(fig_blocks) == 1
    tables = [b for b in blocks if b.block_type == "table"]
    assert all(fig_blocks[0].block_id not in t.linked_footnote_ids for t in tables)


def test_extract_image_block_drafts_middle_json_and_determinism() -> None:
    middle_payload = {
        "pdf_info": [
            {
                "page_idx": 2,
                "page_size": [600.0, 800.0],
                "para_blocks": [
                    {
                        "type": "title",
                        "level": 1,
                        "bbox": [20, 20, 300, 45],
                        "lines": [{"spans": [{"content": "4. Thermal Analysis"}]}],
                    },
                    {
                        "type": "image",
                        "bbox": [30, 60, 500, 360],
                        "blocks": [
                            {
                                "type": "image_body",
                                "lines": [{"spans": [{"img_path": "images/dsc_01.jpg"}]}],
                            },
                            {
                                "type": "image_caption",
                                "lines": [{"spans": [{"content": "Fig. 2 DSC heating thermogram"}]}],
                            },
                            {
                                "type": "image_footnote",
                                "lines": [{"spans": [{"content": "Second heating scan."}]}],
                            },
                        ],
                    },
                ],
            }
        ]
    }
    first = extract_image_block_drafts("doc_mid", "run_1", middle_payload, base_reading_order=10)
    second = extract_image_block_drafts("doc_mid", "run_1", middle_payload, base_reading_order=10)
    assert len(first) == 1
    assert first[0].block_id == second[0].block_id
    assert first[0].content_hash == second[0].content_hash
    assert first[0].reading_order_idx == 10
    assert first[0].page_no == 3
    assert first[0].block_type == "text"
    assert first[0].section_path == "4. Thermal Analysis"
    assert first[0].merge_audit_json == {
        "kind": "figure_summary",
        "evidence_role": "raw_figure_context",
        "img_path": "images/dsc_01.jpg",
        "image_footnotes": ["Second heating scan."],
        "vlm_enriched": False,
    }


def test_format_figure_summary_and_v2_chunk_isolation() -> None:
    summary = {
        "figure_type": "FTIR spectrum",
        "x_axis": "Wavenumber (cm^-1)",
        "y_axis": "Transmittance (%)",
        "curves": ["PVDF", "PVDF-P", "PVDF-CP"],
        "key_trends": ["Beta-phase absorption strengthens after modification."],
        "peak_values": ["840 cm^-1 (beta phase)", "1180 cm^-1 (CF2 stretching)"],
        "summary": "FTIR spectra confirm PVDF polymorphic phases and additive incorporation.",
    }
    formatted = format_figure_summary_text(summary, caption="Figure 3. FTIR spectra of PVDF membranes.")
    assert formatted.startswith("[Figure Summary]")
    assert "[Context Only — Not Hard-Gated Structured Fact]" in formatted
    assert "Wavenumber (cm^-1)" in formatted
    assert "840 cm^-1" in formatted

    # Detection helpers trust ONLY structured merge_audit_json["kind"] == "figure_summary"
    assert is_figure_summary_block({"content_text": formatted}) is False
    assert is_figure_summary_block({"merge_audit_json": {"kind": "figure_summary"}, "content_text": "Figure 1."}) is True
    assert is_figure_summary_block({"merge_audit_json": json.dumps({"kind": "figure_summary"}), "content_text": "x"}) is True
    assert is_figure_summary_block({"merge_audit_json": "{bad-json", "content_text": formatted}) is False

    # Noise guard trusts explicit is_figure_summary=True, never free-text prefix spoofing
    assert is_ingest_noise_block(
        "Figure 1.",
        "Results",
        block_type="text",
        doc_type="PAPER",
        is_figure_summary=True,
    ) is False
    spoof_ref = "[Figure Summary] [1] Smith et al. Polymer 2020, 12(3), 456. DOI: 10.1000/xyz."
    assert is_ingest_noise_block(
        spoof_ref,
        "References",
        block_type="text",
        doc_type="PAPER",
    ) is True
    spoof_chunks = build_v2_parsed_chunks(
        {
            "block_id": "doc_spoof_p9_text_deadbeef1234",
            "doc_id": "doc_spoof",
            "block_type": "text",
            "page_no": 9,
            "section_path": "References",
            "bbox": [{"page": 9, "coords": [1.0, 2.0, 3.0, 4.0]}],
            "content_text": spoof_ref,
            "merge_audit_json": None,
        },
        {
            "doc_id": "doc_spoof",
            "doc_type": "PAPER",
            "polymer_family": "PA66",
            "scope_tag": "public",
            "title": "Spoof Test.pdf",
        },
    )
    assert len(spoof_chunks) == 1
    assert spoof_chunks[0].is_noise is True

    block_row = {
        "block_id": "doc_pvdf_p5_fig_0123456789ab",
        "doc_id": "doc_pvdf",
        "block_type": "text",
        "page_no": 5,
        "section_path": "3.2 Chemical Structure",
        "caption": "Figure 3. FTIR spectra of PVDF membranes.",
        "bbox": [{"page": 5, "coords": [10.0, 20.0, 300.0, 220.0]}],
        "content_text": formatted,
        "merge_audit_json": {"kind": "figure_summary", "evidence_role": "raw_figure_context"},
    }
    doc_row = {
        "doc_id": "doc_pvdf",
        "doc_type": "PAPER",
        "polymer_family": "PVDF",
        "scope_tag": "public",
        "title": "PVDF Membrane Modification.pdf",
    }
    chunks = build_v2_parsed_chunks(block_row, doc_row)
    assert len(chunks) == 1
    chunk = chunks[0]
    assert chunk.is_noise is False
    assert chunk.trust_level == "model_extracted"
    assert chunk.chunk_kind == "parsed_chunk"
    assert chunk.block_type == "text"
    assert "[Figure]" in chunk.header_context
    assert "Doc: PVDF Membrane Modification" in chunk.header_context
    assert "Family: PVDF" in chunk.header_context
    assert "Type: PAPER" in chunk.header_context
    assert "Sec: 3.2 Chemical Structure" in chunk.header_context
    assert "FTIR" in chunk.searchable_text_zh
    assert "FTIR" in chunk.searchable_text_en
    assert "840" in chunk.searchable_text_en


def test_enrich_script_guards_selector_parser_and_cache(tmp_path: Path) -> None:
    # Frozen target refusals
    with pytest.raises(ValueError, match="polymer_kb"):
        _ENRICH.assert_safe_targets(pg_database="polymer_kb", collection_name="polymer_knowledge_chunks_stress100_v2")
    with pytest.raises(ValueError, match="polymer_knowledge_chunks"):
        _ENRICH.assert_safe_targets(pg_database="polymer_kb_stress100", collection_name="polymer_knowledge_chunks")
    with pytest.raises(ValueError, match="polymer_knowledge_chunks"):
        _ENRICH.assert_safe_targets(
            pg_database="polymer_kb_stress100",
            collection_name="tmp_ok",
            alias="polymer_knowledge_chunks",
        )

    # Non-public scope refusals
    _ENRICH.assert_public_scope("public")
    for bad_scope in ("project:pa66_fr_demo", "project:secret", "", "internal"):
        with pytest.raises(ValueError, match="non-public"):
            _ENRICH.assert_public_scope(bad_scope)

    # Scientific figure selector
    keep, score, tags = _ENRICH.score_scientific_figure(
        "Figure 4. TGA and DTG curves showing thermal degradation of composites.",
        img_bytes=24000,
    )
    assert keep is True and score >= 5 and "tga_dtg" in tags

    keep_ftir, _, tags_ftir = _ENRICH.score_scientific_figure(
        "Fig. 2 FTIR spectrum of modified PLA film.",
        img_bytes=18000,
    )
    assert keep_ftir is True and "ftir" in tags_ftir

    keep_ss, _, tags_ss = _ENRICH.score_scientific_figure(
        "Figure 7. Stress-strain curves of glass fiber reinforced PA66.",
        img_bytes=15000,
    )
    assert keep_ss is True and "stress_strain" in tags_ss

    keep_sem, _, tags_sem = _ENRICH.score_scientific_figure(
        "Figure 5. SEM fracture surface micrographs.",
        img_bytes=12000,
    )
    assert keep_sem is True and "sem_tem" in tags_sem

    # Rejects tiny icons, logos, graphical abstracts, bare panel fragments
    assert _ENRICH.score_scientific_figure("Figure 1. TGA curve", img_bytes=1024)[0] is False
    assert _ENRICH.score_scientific_figure("Graphical abstract showing DSC curve", img_bytes=50000)[0] is False
    assert _ENRICH.score_scientific_figure("ABSTRACT: This study investigated FTIR and TGA.", img_bytes=50000)[0] is False
    assert _ENRICH.score_scientific_figure("Journal logo copyright notice", img_bytes=50000)[0] is False
    assert _ENRICH.score_scientific_figure("(a) (b)", img_bytes=50000)[0] is False

    # Strict JSON parser (fenced, raw, malformed fallback)
    fenced = '```json\n{"figure_type":"DSC curve","x_axis":"Temperature (C)","y_axis":"Heat flow","curves":["PA66"],"key_trends":["Melting peak at 262 C"],"peak_values":["Tm = 262 C"],"summary":"Shows melting transition."}\n```'
    parsed, status = _ENRICH.parse_figure_vlm_json(fenced)
    assert status == "ok"
    assert parsed["figure_type"] == "DSC curve"
    assert parsed["peak_values"] == ["Tm = 262 C"]

    parsed_bad, status_bad = _ENRICH.parse_figure_vlm_json("not valid json at all")
    assert status_bad == "fallback"
    assert parsed_bad["figure_type"] == "unknown"
    assert "not valid json" in parsed_bad["summary"]

    # Cache round-trip + secret redaction + zero network replay
    fake_secret = "sk-test-secret-key-1234567890"
    cache_dir = tmp_path / "figure_vlm"
    img_path = tmp_path / "fig.jpg"
    img_path.write_bytes(b"fake-jpeg-bytes" * 400)
    cand = _ENRICH.FigureCandidate(
        doc_id="doc_pub1",
        doc_type="PAPER",
        polymer_family="PVDF",
        manufacturer="",
        scope_tag="public",
        file_name="pvdf_paper.pdf",
        page_no=4,
        bbox=[{"page": 4, "coords": [1.0, 2.0, 3.0, 4.0]}],
        caption="Figure 2. FTIR transmittance spectrum of PVDF.",
        img_path_rel="images/fig.jpg",
        img_abs_path=img_path,
        img_bytes=img_path.stat().st_size,
        img_sha256="abcdef0123456789" * 4,
        matched_tags=("ftir",),
        score=7,
    )
    cache_key = _ENRICH.compute_vlm_cache_key(
        img_sha256=cand.img_sha256,
        model_id="qwen3-vl-plus",
        caption=cand.caption,
    )
    written_path = _ENRICH.write_vlm_cache(
        cache_dir,
        cache_key,
        {
            "parsed_summary": parsed,
            "api_key": fake_secret,
            "debug_header": f"Bearer {fake_secret}",
            "note": f"leaked {fake_secret}",
        },
        api_key=fake_secret,
    )
    raw_disk = written_path.read_text(encoding="utf-8")
    assert fake_secret not in raw_disk
    assert "[REDACTED]" in raw_disk

    replayed, hit = _ENRICH.call_figure_vlm(
        candidate=cand,
        cache_dir=cache_dir,
        model_id="qwen3-vl-plus",
        offline_only=True,
    )
    assert hit is True
    assert replayed["parsed_summary"]["figure_type"] == "DSC curve"

    # Build figure chunk document invariants
    chunk_doc = _ENRICH.build_figure_chunk_document(cand, parsed, model_id="qwen3-vl-plus")
    assert chunk_doc.chunk_id == f"doc_pub1_p4_fig_{cand.img_sha256[:12]}"
    assert chunk_doc.trust_level == "model_extracted"
    assert chunk_doc.is_noise is False
    assert chunk_doc.chunk_kind == "parsed_chunk"

    # Non-public candidate must fail even before cache lookup
    priv_cand = dataclasses.replace(cand, scope_tag="project:pa66_fr_demo")
    with pytest.raises(ValueError, match="non-public"):
        _ENRICH.call_figure_vlm(candidate=priv_cand, cache_dir=cache_dir, offline_only=True)


def test_sec03_path_traversal_size_cap_magic_bytes_and_dsc_regex(tmp_path: Path) -> None:
    # SEC-03: path traversal & absolute path & symlink escape rejection
    cache_root = tmp_path / "cache" / "sha_public"
    base_dir = cache_root / "vlm_run"
    images_dir = base_dir / "images"
    images_dir.mkdir(parents=True)
    secret_file = tmp_path / "cache" / "sha_secret" / "secret.png"
    secret_file.parent.mkdir(parents=True)
    secret_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 6000)

    valid_img = images_dir / "ok.jpg"
    valid_img.write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 6000)
    assert _ENRICH.validate_figure_image_path("images/ok.jpg", base_dir=base_dir, cache_root=cache_root) == valid_img.resolve()
    assert _ENRICH.validate_figure_image_path("../../sha_secret/secret.png", base_dir=base_dir, cache_root=cache_root) is None
    assert _ENRICH.validate_figure_image_path("images/../../etc/passwd", base_dir=base_dir, cache_root=cache_root) is None
    assert _ENRICH.validate_figure_image_path(str(secret_file.resolve()), base_dir=base_dir, cache_root=cache_root) is None
    assert _ENRICH.validate_figure_image_path("/etc/passwd", base_dir=base_dir, cache_root=cache_root) is None
    assert _ENRICH.validate_figure_image_path(r"C:\Windows\System32\cmd.exe", base_dir=base_dir, cache_root=cache_root) is None

    # Symlink escape check (skip gracefully if OS denies symlink privilege)
    link_path = images_dir / "escape.png"
    try:
        link_path.symlink_to(secret_file)
    except OSError:
        pass
    else:
        assert _ENRICH.validate_figure_image_path("images/escape.png", base_dir=base_dir, cache_root=cache_root) is None

    # SEC-03: magic-byte MIME verification
    assert _ENRICH.sniff_image_mime(b"\xff\xd8\xff\xe0rest") == "image/jpeg"
    assert _ENRICH.sniff_image_mime(b"\x89PNG\r\n\x1a\nrest") == "image/png"
    assert _ENRICH.sniff_image_mime(b"RIFF\x00\x00\x00\x00WEBPrest") == "image/webp"
    assert _ENRICH.sniff_image_mime(b"GIF89arest") == "image/gif"
    assert _ENRICH.sniff_image_mime(b"MZ\x90\x00binary") is None
    assert _ENRICH.sniff_image_mime(b"not an image") is None

    fake_ext_jpg = images_dir / "fake.jpg"
    fake_ext_jpg.write_bytes(b"MZ\x90\x00" + b"x" * 6000)
    assert _ENRICH._read_verified_image_bytes(fake_ext_jpg, min_bytes=5120) is None

    # SEC-03: oversize image (> 10 MiB) rejected before full read
    oversize_jpg = images_dir / "huge.jpg"
    with oversize_jpg.open("wb") as fh:
        fh.write(b"\xff\xd8\xff\xe0")
        fh.seek(_ENRICH.MAX_IMAGE_BYTES + 1024)
        fh.write(b"\x00")
    assert _ENRICH._read_verified_image_bytes(oversize_jpg, min_bytes=5120) is None

    # FIG-01: tightened DSC regex rejects plain crystallization schematic
    assert _ENRICH.score_scientific_figure(
        "Figure 3. Schematic of crystallization mechanism in hydrogels.",
        img_bytes=20000,
    )[0] is False
    keep_dsc, _, tags_dsc = _ENRICH.score_scientific_figure(
        "Figure 3. DSC heating curves of PA66 composites.",
        img_bytes=20000,
    )
    assert keep_dsc is True and "dsc" in tags_dsc

    # FIG-01: block_builder sanitizes traversal / absolute img_path
    sanitized_blocks = build_parsed_blocks(
        "doc_san",
        "run_1",
        [
            {
                "type": "image",
                "img_path": "../../etc/passwd",
                "image_caption": ["Figure 1. TGA curve."],
                "page_idx": 0,
                "bbox": [1, 2, 3, 4],
            },
            {
                "type": "image",
                "img_path": "/abs/secret.png",
                "image_caption": [],
                "page_idx": 0,
                "bbox": [1, 2, 3, 4],
            },
        ],
        include_image_blocks=True,
    )
    assert len(sanitized_blocks) == 1
    assert sanitized_blocks[0].merge_audit_json is not None
    assert sanitized_blocks[0].merge_audit_json["img_path"] == ""
