"""Hybrid index sync: property cards, Milvus, and the PostgreSQL fallback.

The outbox worker and reconciler are loaded on first attribute access so
``python -m polymer_kb.sync.worker`` does not import the module twice.
"""

from __future__ import annotations

from typing import Any

from polymer_kb.config import Settings, get_settings
from polymer_kb.sync.filter_builder import MilvusFilterBuilder, RetrievalFilter
from polymer_kb.sync.milvus_store import (
    MilvusIndexStore,
    SearchHit,
    VectorIndexBackend,
)
from polymer_kb.sync.pg_fallback import PgLocalFallbackStore
from polymer_kb.sync.property_card import (
    ChunkDocument,
    build_parsed_chunk,
    build_property_card_chunk,
    render_property_card_line,
    render_property_card_text,
    truncate_utf8_bytes,
)

_WORKER_EXPORTS = (
    "Embedder",
    "MilvusSyncWorker",
    "SyncBatchSummary",
    "dashscope_embedder",
)
_RECONCILE_EXPORTS = (
    "ReconcileReport",
    "check_reconcile",
    "repair_reconcile",
)

__all__ = [
    "ChunkDocument",
    "MilvusFilterBuilder",
    "MilvusIndexStore",
    "PgLocalFallbackStore",
    "RetrievalFilter",
    "SearchHit",
    "VectorIndexBackend",
    "build_parsed_chunk",
    "build_property_card_chunk",
    "create_index_store",
    "render_property_card_line",
    "render_property_card_text",
    "truncate_utf8_bytes",
]
__all__.extend(_WORKER_EXPORTS)
__all__.extend(_RECONCILE_EXPORTS)


def create_index_store(
    settings: Settings | None = None,
    *,
    collection_name: str | None = None,
    database_url: str | None = None,
    dense_dim: int = 1024,
    expected_embedding_model: str | None = None,
) -> VectorIndexBackend:
    """Select ``MilvusIndexStore`` or ``PgLocalFallbackStore`` from settings."""

    resolved = settings if settings is not None else get_settings()
    if resolved.retrieval_backend == "milvus":
        return MilvusIndexStore(
            uri=resolved.milvus_uri,
            collection_name=collection_name or resolved.milvus_collection_name,
            dense_dim=dense_dim,
            expected_embedding_model=expected_embedding_model,
        )
    if resolved.retrieval_backend == "pg_local_fallback":
        url = database_url or resolved.database_url
        return PgLocalFallbackStore(database_url=url, dense_dim=dense_dim)
    raise ValueError(f"unsupported retrieval_backend: {resolved.retrieval_backend!r}")


def __getattr__(name: str) -> Any:
    """Load the worker and reconciler the first time a caller asks for them."""

    if name in _WORKER_EXPORTS:
        from polymer_kb.sync import worker

        value = getattr(worker, name)
        globals()[name] = value
        return value
    if name in _RECONCILE_EXPORTS:
        from polymer_kb.sync import reconcile

        value = getattr(reconcile, name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
