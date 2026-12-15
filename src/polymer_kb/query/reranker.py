"""Header and footnote protected truncation before DashScope rerank (PRD §4.4).

``header_context``, ``body_text``, and ``footnote_text`` are clipped on their
own budgets. A long table body cannot consume the header or the footnote.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.sync.milvus_store import SearchHit
from polymer_kb.sync.property_card import ChunkDocument

MAX_HEADER_CHARS = 400
MAX_FOOTNOTE_CHARS = 500
MAX_BODY_CHARS = 2300

RerankFn = Callable[[str, Sequence[str], int | None], Sequence[tuple[int, float]]]
_HitLike = SearchHit | ChunkDocument


def _limit(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


def _clip(text: str, limit: int) -> str:
    if not text:
        return ""
    return text[:limit]


def format_rerank_document(
    hit_or_doc: _HitLike,
    *,
    max_header: int = MAX_HEADER_CHARS,
    max_footnote: int = MAX_FOOTNOTE_CHARS,
    max_body: int = MAX_BODY_CHARS,
) -> str:
    """Join independently truncated header, body, and footnote sections.

    Empty sections are omitted. The header stays first and the footnote last,
    each within its own character budget.
    """

    header_budget = _limit("max_header", max_header)
    footnote_budget = _limit("max_footnote", max_footnote)
    body_budget = _limit("max_body", max_body)
    header = _clip(getattr(hit_or_doc, "header_context", "") or "", header_budget)
    body = _clip(getattr(hit_or_doc, "body_text", "") or "", body_budget)
    footnote = _clip(getattr(hit_or_doc, "footnote_text", "") or "", footnote_budget)
    parts: list[str] = []
    if header:
        parts.append(f"[Header]\n{header}")
    if body:
        parts.append(f"[Body]\n{body}")
    if footnote:
        parts.append(f"[Footnote]\n{footnote}")
    return "\n".join(parts)


def dashscope_reranker(
    client: DashScopeClient,
    *,
    model_id: str = "gte-rerank-v2",
) -> RerankFn:
    """Wrap ``client.rerank`` as ``(query, documents, top_n) -> [(index, score)]``."""

    def _rerank(
        query: str,
        documents: Sequence[str],
        top_n: int | None,
    ) -> list[tuple[int, float]]:
        response = client.rerank(query, documents, model_id=model_id, top_n=top_n)
        return [(int(item.index), float(item.relevance_score)) for item in response.results]

    return _rerank


def rerank_hits(
    query_text: str,
    hits: Sequence[SearchHit],
    *,
    rerank_fn: RerankFn,
    top_k: int = 5,
    max_header: int = MAX_HEADER_CHARS,
    max_footnote: int = MAX_FOOTNOTE_CHARS,
    max_body: int = MAX_BODY_CHARS,
) -> list[tuple[SearchHit, float]]:
    """Rerank ``hits`` and return the top scores, highest first.

    Equal scores keep the earlier original rank. ``top_k`` must be a positive
    integer.
    """

    if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:
        raise ValueError("top_k must be a positive int")
    if not hits:
        return []
    documents = [
        format_rerank_document(
            hit,
            max_header=max_header,
            max_footnote=max_footnote,
            max_body=max_body,
        )
        for hit in hits
    ]
    scored = list(rerank_fn(query_text, documents, top_k))
    ordered: list[tuple[int, float]] = []
    for index, score in scored:
        if isinstance(index, bool) or not isinstance(index, int):
            continue
        if index < 0 or index >= len(hits):
            continue
        ordered.append((index, float(score)))
    ordered.sort(key=lambda item: (-item[1], item[0]))
    seen: set[int] = set()
    ranked: list[tuple[SearchHit, float]] = []
    for index, score in ordered:
        if index in seen:
            continue
        seen.add(index)
        ranked.append((hits[index], score))
        if len(ranked) >= top_k:
            break
    return ranked


__all__ = [
    "MAX_BODY_CHARS",
    "MAX_FOOTNOTE_CHARS",
    "MAX_HEADER_CHARS",
    "RerankFn",
    "dashscope_reranker",
    "format_rerank_document",
    "rerank_hits",
]
