"""Wave 7A Track 1 regression tests: sync worker, Milvus thread safety, and MCP."""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

from polymer_kb.mcp import server as mcp_server
from polymer_kb.sync import milvus_store as milvus_store_mod
from polymer_kb.sync import pg_fallback as pg_fallback_mod
from polymer_kb.sync.property_card import (
    FIELD_BYTE_LIMITS,
    build_parsed_chunk,
    prepare_chunk_document,
)


@pytest.mark.parametrize("doc_type", ["LAB_EXPERIMENT", "PROJECT_REPORT"])
def test_build_and_prepare_experiment_doc_types_with_long_scope_tag(doc_type: str) -> None:
    scope_tag = "project:pa66_flame_retardant_2026_long_code"
    assert len(scope_tag.encode("utf-8")) > 32
    assert FIELD_BYTE_LIMITS["scope_tag"] == 64

    chunk = build_parsed_chunk(
        {
            "block_id": f"blk_{doc_type.lower()}_01",
            "block_type": "text",
            "page_no": 1,
            "section_path": "pa66_fr/Run-01/summary",
            "content_text": "UL94 V-0 achieved with 15 wt% ADP and 5 wt% toughener.",
            "bbox": [],
        },
        {
            "doc_id": f"doc_{doc_type.lower()}_01",
            "doc_type": doc_type,
            "polymer_family": "PA66",
            "scope_tag": scope_tag,
        },
    )
    prepared = prepare_chunk_document(chunk)
    assert prepared.doc_type == doc_type
    assert prepared.scope_tag == scope_tag

    # Exact 64-byte boundary succeeds; 65-byte scope_tag is rejected.
    max_scope = "p" * 64
    ok_chunk = build_parsed_chunk(
        {
            "block_id": "blk_scope_64",
            "block_type": "text",
            "page_no": 1,
            "content_text": "boundary check",
            "bbox": [],
        },
        {
            "doc_id": "doc_scope_64",
            "doc_type": doc_type,
            "polymer_family": "PA66",
            "scope_tag": max_scope,
        },
    )
    assert prepare_chunk_document(ok_chunk).scope_tag == max_scope

    with pytest.raises(ValueError, match="scope_tag"):
        build_parsed_chunk(
            {
                "block_id": "blk_scope_65",
                "block_type": "text",
                "page_no": 1,
                "content_text": "too long",
                "bbox": [],
            },
            {
                "doc_id": "doc_scope_65",
                "doc_type": doc_type,
                "polymer_family": "PA66",
                "scope_tag": "p" * 65,
            },
        )


def test_milvus_schema_scope_tag_64_and_pg_fallback_widening() -> None:
    schema = milvus_store_mod._collection_schema()
    scope_field = next(f for f in schema.fields if f.name == "scope_tag")
    assert int(scope_field.params["max_length"]) == 64

    assert "scope_tag VARCHAR(64) NOT NULL" in pg_fallback_mod._CREATE_TABLE
    assert "ALTER TABLE pg_fallback_chunks ALTER COLUMN scope_tag TYPE VARCHAR(64)" in pg_fallback_mod._WIDEN_SCOPE_TAG


def test_milvus_ensure_ready_is_thread_safe_and_loads_once() -> None:
    class _FakeMilvusClient:
        def __init__(self) -> None:
            self.has_calls = 0
            self.create_calls = 0
            self.load_calls = 0
            self.active_loads = 0
            self.max_concurrent_loads = 0
            self._meta_lock = threading.Lock()

        def has_collection(self, _name: str) -> bool:
            with self._meta_lock:
                self.has_calls += 1
            time.sleep(0.02)
            return False

        def prepare_index_params(self) -> Any:
            class _Params:
                def add_index(self, **_kwargs: Any) -> None:
                    return None

            return _Params()

        def create_collection(self, **_kwargs: Any) -> None:
            with self._meta_lock:
                self.create_calls += 1
            time.sleep(0.02)

        def load_collection(self, _name: str, **_kwargs: Any) -> None:
            with self._meta_lock:
                self.load_calls += 1
                self.active_loads += 1
                self.max_concurrent_loads = max(self.max_concurrent_loads, self.active_loads)
            try:
                time.sleep(0.03)
            finally:
                with self._meta_lock:
                    self.active_loads -= 1

        def close(self) -> None:
            return None

    store = milvus_store_mod.MilvusIndexStore.__new__(milvus_store_mod.MilvusIndexStore)
    store.collection_name = "polymer_knowledge_chunks"
    store.dense_dim = milvus_store_mod.DENSE_DIM
    store._timeout = 30
    store._ready = False
    store._ready_lock = threading.RLock()
    fake = _FakeMilvusClient()
    store._client = fake  # type: ignore[assignment]

    barrier = threading.Barrier(12)

    def _worker() -> None:
        barrier.wait()
        store.ensure_ready()

    with ThreadPoolExecutor(max_workers=12) as pool:
        futures = [pool.submit(_worker) for _ in range(12)]
        for fut in futures:
            fut.result()

    assert fake.has_calls == 1
    assert fake.create_calls == 1
    assert fake.load_calls == 1
    assert fake.max_concurrent_loads == 1
    assert store._ready is True

    # Calling close clears state and closes client cleanly under lock.
    store.close()
    assert store._ready is False


def test_mcp_keeps_four_tools_and_accepts_experiment_doc_types() -> None:
    assert set(mcp_server.DocTypeName.__args__) == {
        "TDS",
        "PAPER",
        "PATENT",
        "LAB_EXPERIMENT",
        "PROJECT_REPORT",
    }
    tools = asyncio.run(mcp_server.mcp.list_tools())
    assert len(tools) == 4
    assert {t.name for t in tools} == {
        "resolve_material_entity",
        "query_structured_properties",
        "search_literature_evidence",
        "get_evidence_source",
    }


def test_existing_milvus_collection_scope_tag_32_guard() -> None:
    from dataclasses import replace

    class _LegacyMilvusClient:
        def __init__(self) -> None:
            self.upserted: list[dict[str, Any]] = []

        def has_collection(self, _name: str) -> bool:
            return True

        def describe_collection(self, _name: str) -> dict[str, Any]:
            return {
                "fields": [
                    {"name": "chunk_id", "params": {"max_length": 110}},
                    {"name": "scope_tag", "params": {"max_length": 32}},
                ]
            }

        def load_collection(self, _name: str, **_kwargs: Any) -> None:
            return None

        def upsert(self, _name: str, rows: list[dict[str, Any]], **_kwargs: Any) -> None:
            self.upserted.extend(rows)

        def close(self) -> None:
            return None

    store = milvus_store_mod.MilvusIndexStore.__new__(milvus_store_mod.MilvusIndexStore)
    store.collection_name = "polymer_knowledge_chunks_legacy"
    store.dense_dim = milvus_store_mod.DENSE_DIM
    store._timeout = 30
    store._ready = False
    store._ready_lock = threading.RLock()
    store._scope_tag_max_length = 64
    fake = _LegacyMilvusClient()
    store._client = fake  # type: ignore[assignment]

    def _make_chunk(scope_tag: str, chunk_suffix: str) -> Any:
        chunk = build_parsed_chunk(
            {
                "block_id": f"blk_legacy_{chunk_suffix}",
                "block_type": "text",
                "page_no": 1,
                "content_text": "legacy collection guard check",
                "bbox": [],
            },
            {
                "doc_id": f"doc_legacy_{chunk_suffix}",
                "doc_type": "LAB_EXPERIMENT",
                "polymer_family": "PA66",
                "scope_tag": scope_tag,
            },
        )
        return replace(chunk, dense_vector=[0.0] * milvus_store_mod.DENSE_DIM)

    short_scope = "project:pa66_fr_demo"
    assert len(short_scope.encode("utf-8")) == 20
    store.upsert_chunks([_make_chunk(short_scope, "ok")])
    assert store._scope_tag_max_length == 32
    assert len(fake.upserted) == 1
    assert fake.upserted[0]["scope_tag"] == short_scope

    long_scope = "project:" + "a" * 37
    assert len(long_scope.encode("utf-8")) == 45
    with pytest.raises(ValueError, match=r"max_length=32.*recreate"):
        store.upsert_chunks([_make_chunk(long_scope, "too_long")])
    assert len(fake.upserted) == 1
