"""S5-01: frozen corpus lock, isolated datasets, and live index integrity.

Schema and hash checks may read ``test_dataset_v1.jsonl``. They must not call
the retriever, the router, or the PostgreSQL gate on those questions.
"""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from eval.corpus_freeze import (
    E0_COLLECTION,
    E1_COLLECTION,
    CorpusFrozenError,
    freeze_corpus,
    lock_path,
)
from eval.dev_check import _FORBIDDEN_NAME, assert_dev_dataset

from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect
from polymer_kb.sync.milvus_store import MilvusIndexStore
from polymer_kb.sync.reconcile import check_reconcile

_QUESTION_TYPES = (
    "lookup",
    "interval_filter",
    "condition_grade_comparison",
    "mechanism_qa",
    "unanswerable_abstention",
)
_TEST_COUNTS = {
    "lookup": 8,
    "interval_filter": 8,
    "condition_grade_comparison": 7,
    "mechanism_qa": 7,
    "unanswerable_abstention": 10,
}
_REQUIRED_FIELDS = (
    "item_id",
    "question_type",
    "query",
    "language",
    "expected_mode",
    "should_abstain",
    "blocked_by_review",
    "expected_grades",
    "forbidden_grades",
    "expected_doc_ids",
    "expected_block_ids",
    "reference_answer",
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    digest.update(path.read_bytes())
    return digest.hexdigest()


def _read_json(path: Path) -> dict[str, Any]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(payload, dict)
    return payload


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        assert isinstance(item, dict)
        items.append(item)
    return items


def _eval_dir() -> Path:
    return get_settings().eval_dir


def test_corpus_lock_is_frozen_and_reconciled() -> None:
    payload = _read_json(lock_path())
    assert payload["frozen"] is True
    assert payload["mineru_locked"] is True
    assert payload["document_count"] == 12
    assert len(payload["documents"]) == 12
    assert payload["reconcile_total_diff"] == 0
    assert payload["e0_collection_name"] == E0_COLLECTION
    assert payload["e1_to_e4b_collection_name"] == E1_COLLECTION
    assert int(payload["e0_chunk_count"]) > 0
    names = [row["file_name"] for row in payload["documents"]]
    assert len(set(names)) == 12
    assert sum(1 for row in payload["documents"] if row["doc_type"] == "TDS") == 4
    assert sum(1 for row in payload["documents"] if row["doc_type"] == "PAPER") == 8


def test_frozen_corpus_refuses_mineru_reparse(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("MinerUClient must not be constructed when the corpus is frozen")

    monkeypatch.setattr("eval.corpus_freeze.MinerUClient", _boom)
    monkeypatch.setattr("eval.corpus_freeze.generate_tds_pdfs", _boom)
    with pytest.raises(CorpusFrozenError):
        freeze_corpus()


def test_dataset_hash_lock_matches_files() -> None:
    root = _eval_dir()
    manifest = root / "corpus_manifest.lock.json"
    dev = root / "dev_dataset.jsonl"
    test = root / "test_dataset_v1.jsonl"
    lock = _read_json(root / "dataset_hashes.lock.json")
    assert lock["corpus_manifest_lock_sha256"] == _sha256(manifest)
    assert lock["dev_dataset_sha256"] == _sha256(dev)
    assert lock["test_dataset_v1_sha256"] == _sha256(test)
    dev_items = _read_jsonl(dev)
    test_items = _read_jsonl(test)
    assert lock["dev_item_count"] == len(dev_items)
    assert lock["test_item_count"] == 40 == len(test_items)
    assert lock["dev_blocked_by_review"] == sum(bool(item["blocked_by_review"]) for item in dev_items)
    assert lock["test_blocked_by_review"] == 2
    assert lock["test_blocked_by_review"] == sum(
        bool(item["blocked_by_review"]) for item in test_items
    )


def test_datasets_are_isolated_and_well_typed() -> None:
    root = _eval_dir()
    dev_items = _read_jsonl(root / "dev_dataset.jsonl")
    test_items = _read_jsonl(root / "test_dataset_v1.jsonl")
    assert 15 <= len(dev_items) <= 20
    assert len(test_items) == 40
    counts = {name: 0 for name in _QUESTION_TYPES}
    for item in test_items:
        counts[item["question_type"]] += 1
    assert counts == _TEST_COUNTS
    dev_queries = {_query_key(item) for item in dev_items}
    test_queries = {_query_key(item) for item in test_items}
    assert len(dev_queries) == len(dev_items)
    assert len(test_queries) == len(test_items)
    assert dev_queries.isdisjoint(test_queries)
    dev_ids = {item["item_id"] for item in dev_items}
    test_ids = {item["item_id"] for item in test_items}
    assert len(dev_ids) == len(dev_items)
    assert len(test_ids) == len(test_items)
    assert dev_ids.isdisjoint(test_ids)
    assert sum(bool(item["blocked_by_review"]) for item in dev_items) >= 1
    lookup_blocked = [
        item
        for item in test_items
        if item["question_type"] == "lookup" and item["blocked_by_review"]
    ]
    assert len(lookup_blocked) == 2
    mechanism = [item for item in test_items if item["question_type"] == "mechanism_qa"]
    assert sum(item["language"] == "zh" for item in mechanism) == 4
    assert sum(item["language"] == "en" for item in mechanism) == 3
    abstain = [item for item in test_items if item["question_type"] == "unanswerable_abstention"]
    assert all(item["should_abstain"] is True for item in abstain)
    assert sum(item["expected_mode"] == "A" for item in abstain) == 5
    assert sum(item["expected_mode"] == "B" for item in abstain) == 5
    for item in test_items:
        if item["question_type"] == "interval_filter":
            assert item["expected_grades"]
            assert item["forbidden_grades"]
        _assert_item_schema(item)
    for item in dev_items:
        _assert_item_schema(item)
        assert set(_QUESTION_TYPES).issuperset({item["question_type"]})


def test_dataset_references_match_frozen_postgres() -> None:
    root = _eval_dir()
    manifest = _read_json(root / "corpus_manifest.lock.json")
    frozen_docs = {row["doc_id"] for row in manifest["documents"]}
    items = _read_jsonl(root / "dev_dataset.jsonl") + _read_jsonl(root / "test_dataset_v1.jsonl")
    doc_ids = sorted({doc_id for item in items for doc_id in item["expected_doc_ids"]})
    block_ids = sorted({block_id for item in items for block_id in item["expected_block_ids"]})
    assert set(doc_ids).issubset(frozen_docs)
    with connect() as conn:
        if doc_ids:
            rows = conn.execute(
                """
                SELECT doc_id FROM raw_documents
                WHERE doc_id = ANY(%(ids)s)
                  AND parse_status = 'ready_for_index'
                  AND is_latest_revision IS TRUE
                """,
                {"ids": doc_ids},
            ).fetchall()
            assert {row[0] for row in rows} == set(doc_ids)
        if block_ids:
            rows = conn.execute(
                """
                SELECT block_id, doc_id FROM parsed_blocks
                WHERE block_id = ANY(%(ids)s) AND is_active_parse IS TRUE
                """,
                {"ids": block_ids},
            ).fetchall()
            found = {row[0]: row[1] for row in rows}
            assert set(found) == set(block_ids)
            for item in items:
                for block_id in item["expected_block_ids"]:
                    if item["expected_doc_ids"]:
                        assert found[block_id] in item["expected_doc_ids"]
        for item in items:
            if not item["blocked_by_review"]:
                continue
            evidence = item["blocked_evidence"]
            if evidence["kind"] == "pending_property":
                searchable = conn.execute(
                    """
                    SELECT COUNT(*) FROM v_searchable_properties
                    WHERE canonical_grade = %(grade)s
                      AND property_name_std = %(prop)s
                      AND raw_value_str = %(raw)s
                    """,
                    {
                        "grade": evidence["canonical_grade"],
                        "prop": evidence["property_name_std"],
                        "raw": evidence["raw_value_str"],
                    },
                ).fetchone()
                deferred = conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM material_properties mp
                    JOIN material_grades g ON g.grade_id = mp.grade_id
                    WHERE g.canonical_grade = %(grade)s
                      AND mp.property_name_std = %(prop)s
                      AND mp.raw_value_str = %(raw)s
                      AND mp.is_latest_revision IS TRUE
                      AND mp.review_status IN ('pending_review', 'conflict')
                    """,
                    {
                        "grade": evidence["canonical_grade"],
                        "prop": evidence["property_name_std"],
                        "raw": evidence["raw_value_str"],
                    },
                ).fetchone()
            else:
                searchable = conn.execute(
                    """
                    SELECT COUNT(*) FROM v_searchable_properties
                    WHERE doc_id = %(doc_id)s AND block_id = %(block_id)s
                    """,
                    {"doc_id": evidence["doc_id"], "block_id": evidence["block_id"]},
                ).fetchone()
                deferred = conn.execute(
                    """
                    SELECT COUNT(*) FROM review_queue
                    WHERE doc_id = %(doc_id)s
                      AND block_id = %(block_id)s
                      AND is_safe_deferral IS TRUE
                      AND status = 'open'
                    """,
                    {"doc_id": evidence["doc_id"], "block_id": evidence["block_id"]},
                ).fetchone()
            assert int(searchable[0]) == 0
            assert int(deferred[0]) >= 1


def test_live_reconcile_and_e0_collection() -> None:
    settings = get_settings()
    main_store = MilvusIndexStore(settings.milvus_uri, E1_COLLECTION, timeout=120)
    e0_store = MilvusIndexStore(settings.milvus_uri, E0_COLLECTION, timeout=120)
    try:
        with connect(settings.database_url) as conn:
            report = check_reconcile(conn, main_store)
        assert report.total_diff == 0
        e0_ids = e0_store.list_chunk_ids()
        assert e0_ids
        lock = _read_json(lock_path())
        assert len(e0_ids) == int(lock["e0_chunk_count"])
    finally:
        main_store.close()
        e0_store.close()


def test_product_code_does_not_import_awr() -> None:
    root = Path(__file__).resolve().parents[1]
    offenders: list[str] = []
    for folder in (root / "src" / "polymer_kb", root / "eval"):
        for path in folder.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name.split(".", 1)[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [] if node.module is None else [node.module.split(".", 1)[0]]
                else:
                    continue
                if "awr" in names:
                    offenders.append(str(path))
    assert offenders == []


def test_dev_check_refuses_the_blind_test_file(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        assert_dev_dataset(tmp_path / _FORBIDDEN_NAME)
    with pytest.raises(SystemExit):
        assert_dev_dataset(tmp_path / "other.jsonl")


def _query_key(item: dict[str, Any]) -> str:
    return " ".join(str(item["query"]).split())


def _assert_item_schema(item: dict[str, Any]) -> None:
    for field in _REQUIRED_FIELDS:
        assert field in item
    assert item["question_type"] in _QUESTION_TYPES
    assert item["language"] in {"zh", "en"}
    assert item["expected_mode"] in {"A", "B", "C"}
    assert isinstance(item["should_abstain"], bool)
    assert isinstance(item["blocked_by_review"], bool)
    assert isinstance(item["expected_grades"], list)
    assert isinstance(item["forbidden_grades"], list)
    assert isinstance(item["expected_doc_ids"], list)
    assert isinstance(item["expected_block_ids"], list)
    assert isinstance(item["reference_answer"], str) and item["reference_answer"].strip()
    assert isinstance(item["query"], str) and item["query"].strip()
    if item["blocked_by_review"]:
        evidence = item["blocked_evidence"]
        assert evidence["kind"] in {"pending_property", "safe_deferral"}
        if evidence["kind"] == "pending_property":
            assert evidence["canonical_grade"]
            assert evidence["property_name_std"]
            assert evidence["raw_value_str"]
        else:
            assert evidence["doc_id"]
            assert evidence["block_id"]
