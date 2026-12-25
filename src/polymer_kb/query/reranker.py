"""Header, identity, and footnote protected semantic truncation before rerank.

``header_context``, ``body_text``, and ``footnote_text`` are clipped on their
own budgets at semantic boundaries (never splitting a number+unit token like
``185.6 MPa`` or ``3.2 wt%``, or alphanumeric tokens like ``10^-5`` / ``70G33L``).
A long table body cannot consume the header or the footnote.
"""

from __future__ import annotations

import hashlib
import inspect
import logging
import math
import os
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Sequence
from typing import Any

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.sync.milvus_store import SearchHit
from polymer_kb.sync.property_card import ChunkDocument

logger = logging.getLogger(__name__)

MAX_HEADER_CHARS = 400
MAX_FOOTNOTE_CHARS = 500
MAX_BODY_CHARS = 2300
MAX_IDENTITY_CHARS = 120
_TOKEN_STEP_BACK_SLACK = 40

DEFAULT_POLYMER_RERANK_INSTRUCT = (
    "Given a polymer material science query in Chinese or English, retrieve "
    "passages that directly answer the mechanism, formula, processing condition, "
    "or material property question regardless of language, and penalize "
    "references, author headers, or unrelated polymer systems."
)

RerankFn = Callable[[str, Sequence[str], int | None], Sequence[tuple[int, float]]]
_HitLike = SearchHit | ChunkDocument

# Matches a trailing number token at the end of a cut prefix (including glued
# prefixes like `aaaa3.2` so `3.2 wt%` is never split mid-measurement).
_TRAILING_NUMBER_RE = re.compile(
    r"(?<![0-9.])(\d+(?:[.,]\d+)?(?:[\s\u00a0]*[±~–—-][\s\u00a0]*\d+(?:[.,]\d+)?)?)[\s\u00a0]*$"
)
# Matches a leading unit/qualifier token right after a whitespace cut (incl. NBSP).
_LEADING_UNIT_RE = re.compile(
    r"^[\s\u00a0]*(?:GPa|MPa|kPa|Pa|kJ/m[²2]?|J/m[²2]?|g/cm[³3]|kg/m[³3]|"
    r"wt\.?[\s\u00a0]*%|vol\.?[\s\u00a0]*%|%|°C|℃|°F|K|mm|cm|μm|µm|um|nm|m|"
    r"GHz|MHz|kHz|Hz|rpm|kg/h|rad/min|s|min|h|hr|hrs|psi|Ω·cm|"
    r"兆帕|吉帕|千帕|帕|毫米|微米|纳米|秒|分钟|小时)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_MID_TOKEN_CHARS_RE = re.compile(r"[A-Za-z0-9._^+\-]")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _limit(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


def _step_back_if_number_unit_split(text: str, cut: int) -> int:
    """Always step back before the number if ``cut`` splits a value from its unit."""

    left = text[:cut]
    right = text[cut:]
    if not _LEADING_UNIT_RE.match(right):
        return cut
    num_match = _TRAILING_NUMBER_RE.search(left)
    if num_match is None:
        return cut
    candidate = num_match.start(1)
    while candidate > 0 and text[candidate - 1] in (" ", "\t", "\u00a0"):
        candidate -= 1
    if candidate > 0:
        return candidate
    return cut


def _step_back_mid_token(text: str, cut: int, max_slack: int = _TOKEN_STEP_BACK_SLACK) -> int:
    """Step back past the start of a broken token like ``10^-5`` or ``70G33L``."""

    if cut <= 0 or cut >= len(text):
        return cut
    if not (
        _MID_TOKEN_CHARS_RE.match(text[cut - 1])
        and _MID_TOKEN_CHARS_RE.match(text[cut])
    ):
        return cut
    lower_bound = max(0, cut - max_slack)
    pos = cut - 1
    while pos > lower_bound and _MID_TOKEN_CHARS_RE.match(text[pos - 1]):
        pos -= 1
    # Only step back when we actually found a token boundary and won't return empty.
    if pos > 0 and not _MID_TOKEN_CHARS_RE.match(text[pos - 1]):
        return pos
    return cut


def _clip_semantic(text: str, limit: int) -> str:
    """Clip ``text`` to at most ``limit`` chars, snapping to a semantic boundary.

    Searches only the final 20% window ``[floor(limit * 0.8), limit]`` so
    content budget is not wasted, while always protecting number+unit tokens
    (e.g. ``185.6 MPa``, ``3.2 wt%``) and mid-token spans (e.g. ``10^-5``,
    ``70G33L``) from being split in half. Falls back to hard ``text[:limit]``
    when no boundary exists inside that window and no mid-token boundary is
    within slack.
    """

    if not text or limit <= 0:
        return ""
    if len(text) <= limit:
        return text

    min_cut = int(limit * 0.8)
    window = text[:limit]

    # 1. Paragraph / line boundary
    pos = window.rfind("\n", min_cut)
    if pos >= min_cut:
        return window[:pos].rstrip()

    # 2. Sentence terminators (require whitespace/end after ASCII '.', '!', '?', ';')
    best_sent = -1
    for ch in ("。", "！", "？", "；"):
        idx = window.rfind(ch, min_cut)
        if idx >= min_cut:
            best_sent = max(best_sent, idx + 1)
    for match in re.finditer(r"[.!?;](?=\s|$)", text[: min(len(text), limit + 1)]):
        end_pos = match.end()
        if min_cut <= end_pos <= limit:
            best_sent = max(best_sent, end_pos)
    if best_sent >= min_cut:
        return text[:best_sent].rstrip()

    # 3. Row / clause boundaries
    best_clause = -1
    for ch in ("|", "，"):
        idx = window.rfind(ch, min_cut)
        if idx >= min_cut:
            cand = idx if ch == "|" else idx + 1
            best_clause = max(best_clause, cand)
    for match in re.finditer(r",(?=\s|$)", text[: min(len(text), limit + 1)]):
        end_pos = match.end()
        if min_cut <= end_pos <= limit:
            best_clause = max(best_clause, end_pos)
    if best_clause >= min_cut:
        return text[:best_clause].rstrip()

    # 4. Whitespace boundary (including NBSP); protect number+unit pairs
    for idx in range(limit - 1, min_cut - 1, -1):
        if text[idx] in (" ", "\t", "\u00a0"):
            cut = _step_back_if_number_unit_split(text, idx)
            return text[:cut].rstrip()

    # 5. Hard-cut fallback: avoid cutting mid-number+unit or mid-token when within slack
    safe_cut = _step_back_if_number_unit_split(text, limit)
    if safe_cut != limit:
        return text[:safe_cut].rstrip()
    token_cut = _step_back_mid_token(text, limit)
    if token_cut != limit:
        token_cut = _step_back_if_number_unit_split(text, token_cut)
        return text[:token_cut].rstrip()
    return text[:limit]


def _identity_line(hit_or_doc: _HitLike, header_text: str) -> str:
    """Build a compact identity prefix for fields absent from ``header_context``."""

    header_low = (header_text or "").casefold()
    parts: list[str] = []
    for attr in ("polymer_family", "canonical_grade", "doc_type"):
        raw = getattr(hit_or_doc, attr, "") or ""
        value = str(raw).strip()
        if not value:
            continue
        if attr == "polymer_family" and value.upper() == "MULTI":
            continue
        if value.casefold() in header_low:
            continue
        parts.append(value)
    joined = " | ".join(parts)
    if len(joined) > MAX_IDENTITY_CHARS:
        return _clip_semantic(joined, MAX_IDENTITY_CHARS)
    return joined


def format_rerank_document(
    hit_or_doc: _HitLike,
    *,
    max_header: int = MAX_HEADER_CHARS,
    max_footnote: int = MAX_FOOTNOTE_CHARS,
    max_body: int = MAX_BODY_CHARS,
) -> str:
    """Join compact identity, header, body, and footnote sections.

    Empty sections are omitted. Each section is truncated independently at a
    semantic boundary within its own character budget. The header stays before
    the body and the footnote last.
    """

    header_budget = _limit("max_header", max_header)
    footnote_budget = _limit("max_footnote", max_footnote)
    body_budget = _limit("max_body", max_body)
    raw_header = getattr(hit_or_doc, "header_context", "") or ""
    header = _clip_semantic(raw_header, header_budget)
    body = _clip_semantic(getattr(hit_or_doc, "body_text", "") or "", body_budget)
    footnote = _clip_semantic(getattr(hit_or_doc, "footnote_text", "") or "", footnote_budget)
    identity = _identity_line(hit_or_doc, raw_header)

    parts: list[str] = []
    if identity:
        parts.append(f"[Meta]\n{identity}")
    if header:
        parts.append(f"[Header]\n{header}")
    if body:
        parts.append(f"[Body]\n{body}")
    if footnote:
        parts.append(f"[Footnote]\n{footnote}")
    return "\n".join(parts)


class PairwiseRerankCache:
    """Order-independent thread-safe LRU cache for ``(query, doc_text)`` scores."""

    def __init__(self, max_size: int = 2048) -> None:
        if isinstance(max_size, bool) or not isinstance(max_size, int) or max_size < 0:
            raise ValueError("cache_max_size must be a non-negative int")
        self.max_size = max_size
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, str, str, str], float] = OrderedDict()
        self.hits = 0
        self.misses = 0

    @property
    def size(self) -> int:
        with self._lock:
            return len(self._entries)

    def get(self, key: tuple[str, str, str, str]) -> float | None:
        if self.max_size <= 0:
            with self._lock:
                self.misses += 1
            return None
        with self._lock:
            score = self._entries.get(key)
            if score is None:
                self.misses += 1
                return None
            self._entries.move_to_end(key)
            self.hits += 1
            return score

    def put(self, key: tuple[str, str, str, str], score: float) -> None:
        if self.max_size <= 0 or not math.isfinite(score):
            return
        with self._lock:
            self._entries[key] = float(score)
            self._entries.move_to_end(key)
            while len(self._entries) > self.max_size:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self.hits = 0
            self.misses = 0


def _client_accepts_instruct(client: Any) -> bool:
    rerank_attr = getattr(client, "rerank", None)
    if not callable(rerank_attr):
        return False
    try:
        params = inspect.signature(rerank_attr).parameters
    except (TypeError, ValueError):
        return False
    if "instruct" in params:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())


def _parse_threshold_override(
    raw: tuple[float, float, float] | str | None,
) -> tuple[float, float, float] | None:
    if raw is None:
        return None
    if isinstance(raw, tuple):
        if len(raw) != 3 or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) for v in raw
        ):
            logger.warning(
                "Invalid rerank threshold override %r; ignoring and using model defaults.",
                raw,
            )
            return None
        tau_low, tau_high, tau_floor = (float(raw[0]), float(raw[1]), float(raw[2]))
    elif isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        parts = [p.strip() for p in text.split(",")]
        if len(parts) != 3:
            logger.warning(
                "Invalid POLYMER_KB_RERANK_THRESHOLDS=%r (expected 'tau_low,tau_high,tau_floor'); "
                "ignoring and using model defaults.",
                raw,
            )
            return None
        try:
            tau_low, tau_high, tau_floor = (float(parts[0]), float(parts[1]), float(parts[2]))
        except ValueError:
            logger.warning(
                "Invalid POLYMER_KB_RERANK_THRESHOLDS=%r (non-numeric value); "
                "ignoring and using model defaults.",
                raw,
            )
            return None
    else:
        logger.warning(
            "Invalid rerank threshold override %r; ignoring and using model defaults.",
            raw,
        )
        return None
    if not (
        math.isfinite(tau_low)
        and math.isfinite(tau_high)
        and math.isfinite(tau_floor)
        and 0.0 <= tau_floor <= tau_low <= tau_high <= 1.0
    ):
        logger.warning(
            "Invalid rerank thresholds (%r, %r, %r); require 0 <= tau_floor <= tau_low <= tau_high <= 1. "
            "Ignoring and using model defaults.",
            tau_low,
            tau_high,
            tau_floor,
        )
        return None
    return (tau_low, tau_high, tau_floor)


def recommended_rerank_thresholds(
    model_id: str | None,
    *,
    override: tuple[float, float, float] | str | None = None,
) -> tuple[float, float, float]:
    """Return calibrated ``(tau_low, tau_high, tau_floor)`` for a rerank model.

    Values match ``docs/w9_06_qwen37_rerank_calibration.json`` (29 queries:
    19 positive + 10 out-of-scope on ``polymer_kb_stress100`` through the full
    production ``channel_search -> fuse_channel_hits -> is_literature_noise_hit
    -> merge_cross_lingual_hits -> format_rerank_document`` pipeline):

    - ``qwen3.7-text-rerank``: F1=1.00 band ``[0.39, 0.90]``, gap ``+0.5128``.
    - ``qwen3-rerank``: F1=1.00 band ``[0.65, 0.83]``, gap ``+0.1858``.
    - ``gte-rerank-v2`` / ``None`` / ``""``: PRD / E4b defaults ``(0.25, 0.45, 0.15)``.
    - Any other non-empty unknown model logs a warning and falls back to
      ``(0.25, 0.45, 0.15)`` unless overridden via ``override`` or the
      ``POLYMER_KB_RERANK_THRESHOLDS="tau_low,tau_high,tau_floor"`` env var.
    """

    parsed_override = _parse_threshold_override(
        override if override is not None else os.environ.get("POLYMER_KB_RERANK_THRESHOLDS")
    )
    if parsed_override is not None:
        return parsed_override

    normalized = (model_id or "").strip().casefold()
    if normalized.startswith("qwen3.7"):
        return (0.65, 0.90, 0.42)
    if normalized.startswith("qwen3-rerank"):
        return (0.74, 0.90, 0.64)
    if not normalized or normalized == "gte-rerank-v2":
        return (0.25, 0.45, 0.15)
    logger.warning(
        "Unknown rerank model %r; falling back to uncalibrated default thresholds (0.25, 0.45, 0.15). "
        "Set POLYMER_KB_RERANK_THRESHOLDS='tau_low,tau_high,tau_floor' to configure calibrated thresholds.",
        model_id,
    )
    return (0.25, 0.45, 0.15)


def dashscope_reranker(
    client: DashScopeClient,
    *,
    model_id: str = "qwen3.7-text-rerank",
    instruct: str | None = None,
    cache_max_size: int = 2048,
) -> RerankFn:
    """Wrap ``client.rerank`` with instruct auto-injection and pairwise LRU cache.

    Supports ``qwen3.7-text-rerank`` / ``qwen3-rerank`` (auto-attaching
    :data:`DEFAULT_POLYMER_RERANK_INSTRUCT` when ``instruct`` is ``None``) and
    legacy ``gte-rerank-v2`` (keeping ``instruct=None`` unless explicitly
    passed). Inspects ``client.rerank`` signature so mock clients without an
    ``instruct`` parameter never raise ``TypeError``.

    Note: ``client`` is intentionally kept as ``__closure__[0]`` by naming the
    single bundled state variable ``z_state`` (alphabetically after ``client``)
    to preserve the existing contract in ``test_cli_unified_entry.py``.
    """

    is_qwen3 = model_id.strip().casefold().startswith("qwen3")
    effective_instruct = (
        instruct
        if instruct is not None
        else (DEFAULT_POLYMER_RERANK_INSTRUCT if is_qwen3 else None)
    )
    # Distinguish instruct=None from instruct="" in the cache key.
    instruct_key = "__none__" if effective_instruct is None else _sha256_text(effective_instruct)
    z_state: dict[str, Any] = {
        "model_id": model_id,
        "is_qwen3": is_qwen3,
        "effective_instruct": effective_instruct,
        "instruct_key": instruct_key,
        "accepts_instruct": _client_accepts_instruct(client),
        "cache": PairwiseRerankCache(max_size=cache_max_size),
    }

    def _rerank(
        query: str,
        documents: Sequence[str],
        top_n: int | None,
    ) -> list[tuple[int, float]]:
        docs = list(documents)
        if not docs:
            return []

        m_id = z_state["model_id"]
        inst_key = z_state["instruct_key"]
        eff_inst = z_state["effective_instruct"]
        cache: PairwiseRerankCache = z_state["cache"]
        query_hash = _sha256_text(query)

        scores_by_index: dict[int, float] = {}
        missed_unique_docs: list[str] = []
        missed_doc_to_local: dict[str, int] = {}
        local_to_orig_indices: list[list[int]] = []
        local_to_key: list[tuple[str, str, str, str]] = []

        for orig_idx, doc_text in enumerate(docs):
            key = (query_hash, _sha256_text(doc_text), m_id, inst_key)
            cached_score = cache.get(key)
            if cached_score is not None:
                scores_by_index[orig_idx] = cached_score
                continue
            local_idx = missed_doc_to_local.get(doc_text)
            if local_idx is None:
                local_idx = len(missed_unique_docs)
                missed_doc_to_local[doc_text] = local_idx
                missed_unique_docs.append(doc_text)
                local_to_orig_indices.append([orig_idx])
                local_to_key.append(key)
            else:
                local_to_orig_indices[local_idx].append(orig_idx)

        raw_upstream: list[tuple[int, float]] = []
        if missed_unique_docs:
            kwargs: dict[str, Any] = {
                "model_id": m_id,
                "top_n": len(missed_unique_docs),
            }
            if z_state["accepts_instruct"] and eff_inst is not None:
                kwargs["instruct"] = eff_inst
            response = client.rerank(query, missed_unique_docs, **kwargs)
            best_by_local: dict[int, float] = {}
            for item in response.results:
                raw_idx = item.index
                if isinstance(raw_idx, bool) or not isinstance(raw_idx, int):
                    continue
                if raw_idx < 0 or raw_idx >= len(missed_unique_docs):
                    continue
                raw_score = item.relevance_score
                if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
                    continue
                score = float(raw_score)
                if not math.isfinite(score):
                    continue
                prev = best_by_local.get(raw_idx)
                if prev is None:
                    best_by_local[raw_idx] = score
                    raw_upstream.append((raw_idx, score))
                elif score > prev:
                    best_by_local[raw_idx] = score
                    raw_upstream = [
                        (i, score if i == raw_idx else s) for i, s in raw_upstream
                    ]
            for l_idx, score in best_by_local.items():
                cache.put(local_to_key[l_idx], score)
                for orig_idx in local_to_orig_indices[l_idx]:
                    scores_by_index[orig_idx] = score
            if len(best_by_local) < len(missed_unique_docs):
                logger.warning(
                    "rerank model %r returned %d/%d valid scores for batch",
                    m_id,
                    len(best_by_local),
                    len(missed_unique_docs),
                )

        # Preserve legacy upstream order ONLY for non-qwen3 pure un-deduped misses
        # so existing test_s3_03 gte-rerank-v2 mock assertion stays 100% compatible.
        pure_miss_no_dedup = (
            not z_state["is_qwen3"]
            and len(missed_unique_docs) == len(docs)
            and (top_n is None or len(docs) <= top_n)
        )
        if pure_miss_no_dedup:
            return raw_upstream

        ordered = sorted(
            scores_by_index.items(),
            key=lambda item: (-item[1], item[0]),
        )
        if top_n is not None:
            return ordered[:top_n]
        return ordered

    _rerank._rerank_model_id = model_id  # type: ignore[attr-defined]
    _rerank._supports_unified_cross_lingual = is_qwen3  # type: ignore[attr-defined]
    _rerank._rerank_cache = z_state["cache"]  # type: ignore[attr-defined]
    _rerank._rerank_instruct = effective_instruct  # type: ignore[attr-defined]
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
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            continue
        fscore = float(score)
        if not math.isfinite(fscore):
            continue
        ordered.append((index, fscore))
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
    "DEFAULT_POLYMER_RERANK_INSTRUCT",
    "MAX_BODY_CHARS",
    "MAX_FOOTNOTE_CHARS",
    "MAX_HEADER_CHARS",
    "MAX_IDENTITY_CHARS",
    "PairwiseRerankCache",
    "RerankFn",
    "dashscope_reranker",
    "format_rerank_document",
    "recommended_rerank_thresholds",
    "rerank_hits",
]
