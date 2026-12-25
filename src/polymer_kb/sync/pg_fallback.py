"""PostgreSQL 16 stand-in for the Milvus hybrid index.

Dense score is cosine similarity. ``searchable_text`` uses BM25 over whole
grade tokens plus CJK unigrams, so ``70G33`` is not a prefix of ``70G33L``.
``exact_tokens`` is scored with the same ``extract_exact_tokens`` strings the
Milvus whitespace analyzer indexes. Two or more channels are fused with
reciprocal rank fusion at ``k`` (default 60).
"""

from __future__ import annotations

import json
import math
import re
import threading
from collections.abc import Mapping, Sequence
from typing import Any

from psycopg.types.json import Jsonb

from polymer_kb.db.connection import connect
from polymer_kb.domain.identity import extract_search_exact_tokens
from polymer_kb.sync.filter_builder import RetrievalFilter
from polymer_kb.sync.milvus_store import (
    CHANNEL_BM25,
    CHANNEL_DENSE,
    CHANNEL_EXACT,
    DENSE_DIM,
    SearchHit,
)
from polymer_kb.sync.property_card import (
    ChunkDocument,
    chunk_from_mapping,
    prepare_chunk_document,
)

_BM25_TOKEN = re.compile(r"[A-Za-z0-9]+(?:[-/][A-Za-z0-9]+)*|[\u4e00-\u9fff]")
_CREATE_TABLE = """
CREATE TABLE IF NOT EXISTS pg_fallback_chunks (
    chunk_id VARCHAR(110) PRIMARY KEY,
    chunk_kind VARCHAR(24) NOT NULL,
    block_type VARCHAR(24) NOT NULL,
    doc_id VARCHAR(64) NOT NULL,
    block_id VARCHAR(110) NOT NULL,
    doc_type VARCHAR(20) NOT NULL,
    polymer_family VARCHAR(32) NOT NULL,
    canonical_grade VARCHAR(128) NOT NULL,
    page_no INTEGER NOT NULL,
    bbox_json VARCHAR(2048) NOT NULL,
    trust_level VARCHAR(24) NOT NULL,
    is_searchable BOOLEAN NOT NULL,
    scope_tag VARCHAR(64) NOT NULL,
    header_context VARCHAR(1024) NOT NULL,
    body_text VARCHAR(6144) NOT NULL,
    footnote_text VARCHAR(2048) NOT NULL,
    searchable_text VARCHAR(8192) NOT NULL,
    exact_tokens VARCHAR(2048) NOT NULL,
    dense_vector JSONB
)
"""
_WIDEN_SCOPE_TAG = """
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'pg_fallback_chunks'
          AND column_name = 'scope_tag'
          AND character_maximum_length IS NOT NULL
          AND character_maximum_length < 64
    ) THEN
        ALTER TABLE pg_fallback_chunks ALTER COLUMN scope_tag TYPE VARCHAR(64);
    END IF;
END $$;
"""
_CREATE_INDEX = """
CREATE INDEX IF NOT EXISTS idx_pg_fallback_scope
    ON pg_fallback_chunks (is_searchable, scope_tag, chunk_kind)
"""
_UPSERT = """
INSERT INTO pg_fallback_chunks (
    chunk_id, chunk_kind, block_type, doc_id, block_id, doc_type,
    polymer_family, canonical_grade, page_no, bbox_json, trust_level,
    is_searchable, scope_tag, header_context, body_text, footnote_text,
    searchable_text, exact_tokens, dense_vector
) VALUES (
    %(chunk_id)s, %(chunk_kind)s, %(block_type)s, %(doc_id)s, %(block_id)s,
    %(doc_type)s, %(polymer_family)s, %(canonical_grade)s, %(page_no)s,
    %(bbox_json)s, %(trust_level)s, %(is_searchable)s, %(scope_tag)s,
    %(header_context)s, %(body_text)s, %(footnote_text)s, %(searchable_text)s,
    %(exact_tokens)s, %(dense_vector)s
)
ON CONFLICT (chunk_id) DO UPDATE SET
    chunk_kind = EXCLUDED.chunk_kind,
    block_type = EXCLUDED.block_type,
    doc_id = EXCLUDED.doc_id,
    block_id = EXCLUDED.block_id,
    doc_type = EXCLUDED.doc_type,
    polymer_family = EXCLUDED.polymer_family,
    canonical_grade = EXCLUDED.canonical_grade,
    page_no = EXCLUDED.page_no,
    bbox_json = EXCLUDED.bbox_json,
    trust_level = EXCLUDED.trust_level,
    is_searchable = EXCLUDED.is_searchable,
    scope_tag = EXCLUDED.scope_tag,
    header_context = EXCLUDED.header_context,
    body_text = EXCLUDED.body_text,
    footnote_text = EXCLUDED.footnote_text,
    searchable_text = EXCLUDED.searchable_text,
    exact_tokens = EXCLUDED.exact_tokens,
    dense_vector = EXCLUDED.dense_vector
"""
_SELECT = """
SELECT
    chunk_id, chunk_kind, block_type, doc_id, block_id, doc_type,
    polymer_family, canonical_grade, page_no, bbox_json, trust_level,
    is_searchable, scope_tag, header_context, body_text, footnote_text,
    searchable_text, exact_tokens, dense_vector
FROM pg_fallback_chunks
"""


class PgLocalFallbackStore:
    """``VectorIndexBackend`` implemented with ordinary PostgreSQL rows."""

    def __init__(self, database_url: str, *, dense_dim: int = DENSE_DIM) -> None:
        if dense_dim != DENSE_DIM:
            raise ValueError(f"dense_dim must be {DENSE_DIM}")
        if not isinstance(database_url, str) or database_url == "":
            raise ValueError("database_url is required")
        self.dense_dim = dense_dim
        self._database_url = database_url
        self._ready = False
        self._ready_lock = threading.Lock()

    def ensure_ready(self) -> None:
        if self._ready:
            return
        with self._ready_lock:
            if self._ready:
                return
            with connect(self._database_url) as conn:
                conn.execute(_CREATE_TABLE)
                conn.execute(_WIDEN_SCOPE_TAG)
                conn.execute(_CREATE_INDEX)
                conn.commit()
            self._ready = True

    def upsert_chunks(self, chunks: Sequence[ChunkDocument]) -> None:
        if not chunks:
            return
        self.ensure_ready()
        with connect(self._database_url) as conn:
            for chunk in chunks:
                conn.execute(_UPSERT, _pg_params(chunk, self.dense_dim))
            conn.commit()

    def delete_chunks(self, chunk_ids: Sequence[str]) -> None:
        ids = _id_list(chunk_ids)
        if not ids:
            return
        self.ensure_ready()
        placeholders = ", ".join(["%s"] * len(ids))
        with connect(self._database_url) as conn:
            conn.execute(
                f"DELETE FROM pg_fallback_chunks WHERE chunk_id IN ({placeholders})",
                ids,
            )
            conn.commit()

    def get_chunks(self, chunk_ids: Sequence[str]) -> list[ChunkDocument]:
        ids = _id_list(chunk_ids)
        if not ids:
            return []
        self.ensure_ready()
        placeholders = ", ".join(["%s"] * len(ids))
        with connect(self._database_url) as conn:
            rows = conn.execute(
                f"{_SELECT} WHERE chunk_id IN ({placeholders})",
                ids,
            ).fetchall()
        by_id = {str(row[0]): _row_to_chunk(row) for row in rows}
        return [by_id[chunk_id] for chunk_id in ids if chunk_id in by_id]

    def list_chunk_ids(
        self,
        retrieval_filter: RetrievalFilter | None = None,
        *,
        chunk_kind: str | None = None,
    ) -> list[str]:
        self.ensure_ready()
        where, params = _where(retrieval_filter, chunk_kind)
        sql = "SELECT chunk_id FROM pg_fallback_chunks"
        if where:
            sql = f"{sql} WHERE {where}"
        with connect(self._database_url) as conn:
            rows = conn.execute(sql, params).fetchall()
        return sorted(str(row[0]) for row in rows)

    def hybrid_search(
        self,
        query_text: str,
        *,
        query_vector: Sequence[float] | None = None,
        retrieval_filter: RetrievalFilter | None = None,
        top_k: int = 10,
        use_dense: bool = True,
        use_bm25: bool = True,
        use_exact: bool = True,
        rrf_k: int = 60,
        alias_registry: Mapping[str, Any] | None = None,
    ) -> list[SearchHit]:
        if not isinstance(query_text, str):
            raise TypeError("query_text must be a string")
        if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:
            raise ValueError("top_k must be a positive int")
        if isinstance(rrf_k, bool) or not isinstance(rrf_k, int) or rrf_k < 1:
            raise ValueError("rrf_k must be a positive int")
        if retrieval_filter is not None and not isinstance(retrieval_filter, RetrievalFilter):
            raise TypeError("retrieval_filter must be a RetrievalFilter")
        self.ensure_ready()
        filt = retrieval_filter or RetrievalFilter()
        vector = _query_vector(query_vector, self.dense_dim) if use_dense else None
        exact_query = (
            extract_search_exact_tokens(query_text, alias_registry) if use_exact else []
        )
        where, params = _where(filt, None)
        sql = _SELECT if not where else f"{_SELECT} WHERE {where}"
        with connect(self._database_url) as conn:
            rows = conn.execute(sql, params).fetchall()
        documents = [_row_to_chunk(row) for row in rows]
        rankings = _channel_rankings(
            documents,
            query_text=query_text,
            query_vector=vector,
            exact_query=exact_query,
            use_dense=use_dense,
            use_bm25=use_bm25 and bool(query_text.strip()),
            use_exact=use_exact and bool(exact_query),
        )
        return _fuse(documents, rankings, top_k=top_k, rrf_k=rrf_k)

    def channel_search(
        self,
        query_text: str,
        *,
        query_vector: Sequence[float] | None = None,
        retrieval_filter: RetrievalFilter | None = None,
        dense_limit: int = 40,
        bm25_limit: int = 40,
        exact_limit: int = 20,
        use_dense: bool = True,
        use_bm25: bool = True,
        use_exact: bool = True,
        alias_registry: Mapping[str, Any] | None = None,
        consistency_level: str | None = None,
    ) -> dict[str, list[SearchHit]]:
        del consistency_level
        if not isinstance(query_text, str):
            raise TypeError("query_text must be a string")
        for name, value in (
            ("dense_limit", dense_limit),
            ("bm25_limit", bm25_limit),
            ("exact_limit", exact_limit),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive int")
        if retrieval_filter is not None and not isinstance(retrieval_filter, RetrievalFilter):
            raise TypeError("retrieval_filter must be a RetrievalFilter")
        self.ensure_ready()
        filt = retrieval_filter or RetrievalFilter()
        vector = _query_vector(query_vector, self.dense_dim) if use_dense else None
        exact_query = (
            extract_search_exact_tokens(query_text, alias_registry) if use_exact else []
        )
        where, params = _where(filt, None)
        sql = _SELECT if not where else f"{_SELECT} WHERE {where}"
        with connect(self._database_url) as conn:
            rows = conn.execute(sql, params).fetchall()
        documents = [_row_to_chunk(row) for row in rows]
        by_id = {doc.chunk_id: doc for doc in documents}
        rankings = _channel_rankings(
            documents,
            query_text=query_text,
            query_vector=vector,
            exact_query=exact_query,
            use_dense=use_dense,
            use_bm25=use_bm25 and bool(query_text.strip()),
            use_exact=use_exact and bool(exact_query),
        )
        limits = {
            CHANNEL_DENSE: dense_limit,
            CHANNEL_BM25: bm25_limit,
            CHANNEL_EXACT: exact_limit,
        }
        return {
            channel: [
                _hit(by_id[chunk_id], score, (channel,))
                for chunk_id, score in rankings.get(channel, [])[: limits[channel]]
            ]
            for channel in (CHANNEL_DENSE, CHANNEL_BM25, CHANNEL_EXACT)
        }

    def close(self) -> None:
        """Release nothing. Each call opens its own connection."""


def _pg_params(chunk: ChunkDocument, dense_dim: int) -> dict[str, Any]:
    prepared = prepare_chunk_document(chunk)
    vector = prepared.dense_vector
    if vector is None:
        raise ValueError(f"dense_vector is required for {prepared.chunk_id}")
    if len(vector) != dense_dim:
        raise ValueError(f"dense_vector must have {dense_dim} dimensions, got {len(vector)}")
    return {
        "chunk_id": prepared.chunk_id,
        "chunk_kind": prepared.chunk_kind,
        "block_type": prepared.block_type,
        "doc_id": prepared.doc_id,
        "block_id": prepared.block_id,
        "doc_type": prepared.doc_type,
        "polymer_family": prepared.polymer_family,
        "canonical_grade": prepared.canonical_grade,
        "page_no": prepared.page_no,
        "bbox_json": prepared.bbox_json,
        "trust_level": prepared.trust_level,
        "is_searchable": prepared.is_searchable,
        "scope_tag": prepared.scope_tag,
        "header_context": prepared.header_context,
        "body_text": prepared.body_text,
        "footnote_text": prepared.footnote_text,
        "searchable_text": prepared.searchable_text,
        "exact_tokens": prepared.exact_tokens,
        "dense_vector": Jsonb([float(item) for item in vector]),
    }


def _row_to_chunk(row: Sequence[Any]) -> ChunkDocument:
    vector = row[18]
    if isinstance(vector, str):
        vector = json.loads(vector)
    return chunk_from_mapping(
        {
            "chunk_id": row[0],
            "chunk_kind": row[1],
            "block_type": row[2],
            "doc_id": row[3],
            "block_id": row[4],
            "doc_type": row[5],
            "polymer_family": row[6],
            "canonical_grade": row[7],
            "page_no": row[8],
            "bbox_json": row[9],
            "trust_level": row[10],
            "is_searchable": row[11],
            "scope_tag": row[12],
            "header_context": row[13],
            "body_text": row[14],
            "footnote_text": row[15],
            "searchable_text": row[16],
            "exact_tokens": row[17],
            "dense_vector": vector,
        }
    )


def _where(
    retrieval_filter: RetrievalFilter | None,
    chunk_kind: str | None,
) -> tuple[str, list[Any]]:
    if retrieval_filter is not None and not isinstance(retrieval_filter, RetrievalFilter):
        raise TypeError("retrieval_filter must be a RetrievalFilter")
    clauses: list[str] = []
    params: list[Any] = []
    if retrieval_filter is not None:
        clauses.append("is_searchable = %s")
        params.append(retrieval_filter.is_searchable)
        clauses.append("scope_tag = %s")
        params.append(retrieval_filter.caller_scope_filter)
        _append_in(clauses, params, "chunk_kind", retrieval_filter.chunk_kinds)
        _append_in(clauses, params, "block_id", retrieval_filter.block_ids)
        _append_in(clauses, params, "chunk_id", retrieval_filter.chunk_ids)
        _append_eq(clauses, params, "doc_id", retrieval_filter.doc_id)
        _append_eq(clauses, params, "doc_type", retrieval_filter.doc_type)
        _append_eq(clauses, params, "polymer_family", retrieval_filter.polymer_family)
        _append_eq(clauses, params, "canonical_grade", retrieval_filter.canonical_grade)
        _append_eq(clauses, params, "trust_level", retrieval_filter.trust_level)
    if chunk_kind is not None:
        if not isinstance(chunk_kind, str):
            raise ValueError("chunk_kind must be a string")
        clauses.append("chunk_kind = %s")
        params.append(chunk_kind)
    return " AND ".join(clauses), params


def _append_in(
    clauses: list[str],
    params: list[Any],
    column: str,
    values: tuple[str, ...] | None,
) -> None:
    if values is None:
        return
    placeholders = ", ".join(["%s"] * len(values))
    clauses.append(f"{column} IN ({placeholders})")
    params.extend(values)


def _append_eq(clauses: list[str], params: list[Any], column: str, value: str | None) -> None:
    if value is None:
        return
    clauses.append(f"{column} = %s")
    params.append(value)


def _channel_rankings(
    documents: Sequence[ChunkDocument],
    *,
    query_text: str,
    query_vector: list[float] | None,
    exact_query: list[str],
    use_dense: bool,
    use_bm25: bool,
    use_exact: bool,
) -> dict[str, list[tuple[str, float]]]:
    rankings: dict[str, list[tuple[str, float]]] = {}
    if use_dense and query_vector is not None:
        scored = [
            (doc.chunk_id, _cosine(query_vector, doc.dense_vector))
            for doc in documents
            if doc.dense_vector is not None
        ]
        rankings[CHANNEL_DENSE] = _sort_scores(scored)
    if use_bm25:
        corpus = [tokenize_bm25(doc.searchable_text) for doc in documents]
        scores = _bm25_scores(corpus, tokenize_bm25(query_text))
        rankings[CHANNEL_BM25] = _sort_scores(
            [
                (doc.chunk_id, score)
                for doc, score in zip(documents, scores, strict=True)
                if score > 0
            ]
        )
    if use_exact:
        corpus = [doc.exact_tokens.split(" ") if doc.exact_tokens else [] for doc in documents]
        corpus = [[token for token in tokens if token] for tokens in corpus]
        scores = _bm25_scores(corpus, exact_query)
        rankings[CHANNEL_EXACT] = _sort_scores(
            [
                (doc.chunk_id, score)
                for doc, score in zip(documents, scores, strict=True)
                if score > 0
            ]
        )
    return {name: pairs for name, pairs in rankings.items() if pairs}


def _fuse(
    documents: Sequence[ChunkDocument],
    rankings: Mapping[str, Sequence[tuple[str, float]]],
    *,
    top_k: int,
    rrf_k: int,
) -> list[SearchHit]:
    active = {name: list(pairs) for name, pairs in rankings.items() if pairs}
    if not active:
        return []
    by_id = {doc.chunk_id: doc for doc in documents}
    order = (CHANNEL_DENSE, CHANNEL_BM25, CHANNEL_EXACT)
    if len(active) == 1:
        name, pairs = next(iter(active.items()))
        hits: list[SearchHit] = []
        for chunk_id, score in pairs[:top_k]:
            hits.append(_hit(by_id[chunk_id], score, (name,)))
        return hits
    fused: dict[str, float] = {}
    contributed: dict[str, set[str]] = {}
    for name, pairs in active.items():
        for rank, (chunk_id, _score) in enumerate(pairs, start=1):
            fused[chunk_id] = fused.get(chunk_id, 0.0) + 1.0 / (rrf_k + rank)
            contributed.setdefault(chunk_id, set()).add(name)
    ordered = sorted(fused.items(), key=lambda item: (-item[1], item[0]))
    hits = []
    for chunk_id, score in ordered[:top_k]:
        channels = tuple(name for name in order if name in contributed[chunk_id])
        hits.append(_hit(by_id[chunk_id], score, channels))
    return hits


def _hit(document: ChunkDocument, score: float, channels: tuple[str, ...]) -> SearchHit:
    return SearchHit(
        chunk_id=document.chunk_id,
        score=score,
        chunk_kind=document.chunk_kind,
        block_type=document.block_type,
        doc_id=document.doc_id,
        block_id=document.block_id,
        doc_type=document.doc_type,
        polymer_family=document.polymer_family,
        canonical_grade=document.canonical_grade,
        page_no=document.page_no,
        bbox_json=document.bbox_json,
        trust_level=document.trust_level,
        is_searchable=document.is_searchable,
        scope_tag=document.scope_tag,
        header_context=document.header_context,
        body_text=document.body_text,
        footnote_text=document.footnote_text,
        searchable_text=document.searchable_text,
        exact_tokens=document.exact_tokens,
        channels=channels,
    )


def tokenize_bm25(text: str) -> list[str]:
    """Whole alphanumeric tokens plus one token per CJK character."""

    tokens: list[str] = []
    for match in _BM25_TOKEN.finditer(text):
        token = match.group(0)
        tokens.append(token.lower() if token.isascii() else token)
    return tokens


def _bm25_scores(corpus: Sequence[Sequence[str]], query_tokens: Sequence[str]) -> list[float]:
    """Okapi BM25 with Lucene's strictly positive IDF.

    A term that occurs once in a two-document corpus has Robertson IDF 0, so
    ``BM25Okapi`` scores a real hit as 0 and the ranker drops it. Lucene's
    ``log(1 + (N - df + 0.5) / (df + 0.5))`` stays positive, so a token match
    always outranks a miss. ``70G33`` still does not match ``70G33L``.
    """

    if not corpus or not query_tokens:
        return [0.0] * len(corpus)
    indexed = [(index, list(tokens)) for index, tokens in enumerate(corpus) if tokens]
    if not indexed:
        return [0.0] * len(corpus)
    k1 = 1.5
    b = 0.75
    documents = [tokens for _index, tokens in indexed]
    frequencies: list[dict[str, int]] = []
    document_frequency: dict[str, int] = {}
    lengths: list[int] = []
    for tokens in documents:
        counts: dict[str, int] = {}
        for token in tokens:
            counts[token] = counts.get(token, 0) + 1
        frequencies.append(counts)
        lengths.append(len(tokens))
        for token in counts:
            document_frequency[token] = document_frequency.get(token, 0) + 1
    doc_count = len(documents)
    average_length = sum(lengths) / doc_count
    idf = {
        token: math.log(1.0 + (doc_count - freq + 0.5) / (freq + 0.5))
        for token, freq in document_frequency.items()
    }
    scores = [0.0] * len(corpus)
    for slot, (index, _tokens) in enumerate(indexed):
        total = 0.0
        length_norm = k1 * (1.0 - b + b * lengths[slot] / average_length)
        term_frequency = frequencies[slot]
        for query_token in query_tokens:
            seen = term_frequency.get(query_token, 0)
            if seen == 0:
                continue
            weight = idf.get(query_token, 0.0)
            total += weight * (seen * (k1 + 1.0)) / (seen + length_norm)
        scores[index] = total
    return scores


def _sort_scores(pairs: Sequence[tuple[str, float]]) -> list[tuple[str, float]]:
    return sorted(pairs, key=lambda item: (-item[1], item[0]))


def _cosine(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right) or not left:
        raise ValueError("vector dimension mismatch")
    dot = 0.0
    left_norm = 0.0
    right_norm = 0.0
    for x_value, y_value in zip(left, right, strict=True):
        dot += x_value * y_value
        left_norm += x_value * x_value
        right_norm += y_value * y_value
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    return dot / math.sqrt(left_norm * right_norm)


def _query_vector(query_vector: Sequence[float] | None, dense_dim: int) -> list[float] | None:
    if query_vector is None:
        return None
    if isinstance(query_vector, (str, bytes)):
        raise TypeError("query_vector must be a sequence of floats")
    vector = [float(item) for item in query_vector]
    if len(vector) != dense_dim:
        raise ValueError(f"query_vector must have {dense_dim} dimensions, got {len(vector)}")
    return vector


def _id_list(chunk_ids: Sequence[str]) -> list[str]:
    if isinstance(chunk_ids, (str, bytes)):
        raise TypeError("chunk_ids must be a sequence of strings")
    ids: list[str] = []
    for chunk_id in chunk_ids:
        if not isinstance(chunk_id, str) or chunk_id == "":
            raise ValueError("chunk_ids must be non-empty strings")
        ids.append(chunk_id)
    return ids
