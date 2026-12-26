"""Offline guards for the isolated stress-100 harness."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from eval.stress100 import (
    assert_isolated_collection,
    infer_polymer_family,
    stress_database_url,
)

_ROOT = Path(__file__).resolve().parents[1]
_SOURCE = (_ROOT / "eval" / "stress100.py").read_text(encoding="utf-8")
_FROZEN_WRITE_TARGETS = (
    "corpus_manifest.lock.json",
    "dataset_hashes.lock.json",
    "dev_dataset.jsonl",
    "eval_report_v1_official.md",
)


def test_stress_database_url_refuses_frozen_database() -> None:
    with pytest.raises(ValueError, match="polymer_kb"):
        stress_database_url("polymer_kb")


def test_stress_database_url_targets_isolated_database() -> None:
    url = stress_database_url()
    assert url.endswith("/polymer_kb_stress100")


def test_collection_guard_refuses_frozen_milvus_collections() -> None:
    for name in ("polymer_knowledge_chunks", "polymer_eval_e0_pypdf"):
        with pytest.raises(ValueError, match="refusing Milvus collection"):
            assert_isolated_collection(name)
    allowed = "polymer_knowledge_chunks_stress100"
    assert assert_isolated_collection(allowed) == allowed


def test_infer_polymer_family_classifies_chinese_and_english_titles() -> None:
    assert infer_polymer_family("尼龙66的结晶行为", "001_pa.pdf") == "PA66"
    assert infer_polymer_family("聚酰胺66复合材料", "") == "PA66"
    assert infer_polymer_family("PA66 composite", "note.pdf") == "PA66"
    assert infer_polymer_family("无卤阻燃聚碳酸酯作用机理", "") == "PC"
    assert infer_polymer_family("polycarbonate blends", "blend.pdf") == "PC"
    assert infer_polymer_family("Effect of PC on impact strength", "") == "PC"
    assert infer_polymer_family("环氧树脂增韧", "epoxy.pdf") == "EPOXY"
    assert infer_polymer_family("epoxy flame retardancy", "") == "EPOXY"
    assert infer_polymer_family("聚乳酸水热全量解聚", "006_pla.pdf") == "PLA"
    assert infer_polymer_family("PCSPEC filler study", "pcspec.pdf") == "MULTI"
    # Wave 16: explicit Chinese dual-resin blends classify as MULTI.
    assert infer_polymer_family("环氧树脂与聚碳酸酯共混", "") == "MULTI"


def test_harness_source_does_not_import_awr_or_touch_frozen_files() -> None:
    tree = ast.parse(_SOURCE)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            modules = [node.module or ""]
        else:
            continue
        for module in modules:
            assert module.split(".")[0] != "awr"
    for name in _FROZEN_WRITE_TARGETS:
        assert name not in _SOURCE
    assert "test_dataset_v1.jsonl" in _SOURCE
    dataset_lines = [line for line in _SOURCE.splitlines() if "test_dataset_v1.jsonl" in line]
    assert dataset_lines
    for line in dataset_lines:
        assert "open(" not in line
        assert 'mode="w"' not in line
        assert "mode='w'" not in line
