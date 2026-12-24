"""Aliyun Bailian DashScope client with a temperature lock and disk cache.

PRD §4.2: structured extraction is cached at temperature 0 under
``sha256([content_hash, model_id, prompt_version, schema_version])``.
PRD §3.4: dense vectors are 1024-dimensional. The client never stores the
API key or an ``Authorization`` header, and ``offline_replay_only`` refuses
a miss instead of opening a socket.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import re
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Self
from urllib.parse import quote

import httpx

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_RERANK_URL = (
    "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
)
DEFAULT_EMBEDDING_MODEL = "text-embedding-v3"
DEFAULT_EMBEDDING_DIMENSIONS = 1024
DEFAULT_RERANK_MODEL = "gte-rerank-v2"

_EXTRACTION_NS = "extraction"
_EMBEDDING_NS = "embedding"
_RERANK_NS = "rerank"
_RECORD_FIELDS = (
    "cache_key",
    "cached_at",
    "model_id",
    "payload",
    "prompt_version",
    "schema_version",
    "temperature",
    "usage",
)
_RERANK_API_FORMATS = frozenset({"dashscope", "openai_compat"})
_RESERVED_CHAT_KEYS = frozenset({"model", "messages", "response_format", "temperature"})
_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "api-key",
        "apikey",
        "authorization",
        "dashscope_api_key",
        "x-api-key",
    }
)
_BEARER_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_CACHE_KEY_RE = re.compile(r"^[0-9a-f]{64}$")
_CACHE_IO_LOCK = threading.RLock()
_CACHE_IO_MAX_ATTEMPTS = 5
_CACHE_IO_BASE_DELAY_S = 0.01
_CACHE_IO_MAX_DELAY_S = 0.16
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_RETRY_AFTER_STATUS = frozenset({429, 503})
_RETRY_AFTER_CAP_S = 10.0
_TRANSIENT_HTTPX = (
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)


class DashScopeError(RuntimeError):
    """Base failure for the DashScope client."""


class DashScopeConfigError(DashScopeError):
    """Live call is blocked because required client configuration is missing."""


class NonZeroTemperatureError(ValueError):
    """Caller asked for a temperature other than exactly 0."""


class CacheMissInOfflineModeError(DashScopeError):
    """Offline replay has no disk record and must not call the network."""


class EmbeddingDimensionError(DashScopeError):
    """A vector length does not match the requested dimension."""


class DashScopeHTTPError(DashScopeError):
    """DashScope returned a non-success status. The message is redacted."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class ExtractionResponse:
    """One structured-extraction result, either fresh or read from disk."""

    cache_key: str
    model_id: str
    prompt_version: str
    schema_version: str
    content: str
    parsed_json: Any
    usage: dict[str, Any] | None
    from_cache: bool


@dataclass(frozen=True, slots=True)
class EmbeddingResponse:
    """Vectors aligned to the original ``texts`` order."""

    vectors: list[list[float]]
    model_id: str
    dimensions: int
    cache_hits: int
    cache_misses: int


@dataclass(frozen=True, slots=True)
class RerankItem:
    """One reranked document. ``index`` refers to the request document list."""

    index: int
    relevance_score: float
    document: str | None = None


@dataclass(frozen=True, slots=True)
class RerankResponse:
    """Rerank results sorted by descending ``relevance_score``."""

    results: list[RerankItem]
    model_id: str
    from_cache: bool


def compute_extraction_cache_key(
    content_hash: str,
    model_id: str,
    prompt_version: str,
    schema_version: str,
    *,
    enable_thinking: bool | None = None,
) -> str:
    """Return the PRD §4.2 key for one structured extraction.

    The digest is SHA-256 of a four-element JSON array
    ``[content_hash, model_id, prompt_version, schema_version]``. Message
    text is not part of the key; callers fold that identity into
    ``content_hash``. Any one of the four values changes the digest.
    Explicit ``enable_thinking`` is folded in only when provided (not
    ``None``) so existing PRD §4.2 cache keys (including calls passing
    ``extra_body``) remain 100% unchanged.
    """

    base: list[Any] = [content_hash, model_id, prompt_version, schema_version]
    if enable_thinking is not None:
        return _sha256_json([*base, {"enable_thinking": enable_thinking}], sort_keys=True)
    return _sha256_json(base)


def compute_embedding_cache_key(text: str, model_id: str, dimensions: int) -> str:
    """Return the disk key for one embedding input."""

    return _sha256_json([text, model_id, dimensions])


def compute_rerank_cache_key(
    query: str,
    documents: Sequence[str],
    model_id: str,
    top_n: int | None,
    *,
    instruct: str | None = None,
    rerank_api_format: str = "dashscope",
) -> str:
    """Return the disk key for one rerank request.

    Document order is significant because result indexes point into that
    list. ``top_n`` is part of the key so a shorter cutoff cannot reuse a
    longer response. ``instruct`` is folded in only when not ``None``, and
    ``rerank_api_format`` is folded in only when not ``"dashscope"``.
    """

    base: list[Any] = [query, list(documents), model_id, top_n]
    if instruct is not None:
        base.append(instruct)
    if rerank_api_format != "dashscope":
        base.append({"rerank_api_format": rerank_api_format})
    return _sha256_json(base)


def _sha256_json(value: Any, *, sort_keys: bool = False) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=sort_keys,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _require_zero_temperature(temperature: object) -> None:
    if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
        raise NonZeroTemperatureError("temperature must be exactly 0")
    if temperature != 0:
        raise NonZeroTemperatureError("temperature must be exactly 0")


def _validate_enable_thinking(
    enable_thinking: bool | None,
    extra: Mapping[str, Any],
) -> None:
    if enable_thinking is None:
        return
    if not isinstance(enable_thinking, bool):
        raise TypeError("enable_thinking must be a boolean or None")
    if "enable_thinking" in extra:
        extra_val = extra["enable_thinking"]
        if not isinstance(extra_val, bool) or extra_val != enable_thinking:
            raise ValueError(
                "conflicting enable_thinking values between parameter and extra_body"
            )


def _retry_after_delay(response: httpx.Response) -> float | None:
    """Return a numeric Retry-After delay capped at 10 seconds."""

    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        value = float(str(raw).strip())
    except ValueError:
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return min(value, _RETRY_AFTER_CAP_S)


def _redact_text(text: str, secret: str) -> str:
    redacted = text
    if secret:
        redacted = redacted.replace(secret, "[REDACTED]")
        encoded = quote(secret, safe="")
        if encoded and encoded != secret:
            redacted = redacted.replace(encoded, "[REDACTED]")
    return _BEARER_RE.sub("Bearer [REDACTED]", redacted)


def _scrub(value: Any, secret: str) -> Any:
    if isinstance(value, str):
        return _redact_text(value, secret)
    if isinstance(value, list):
        return [_scrub(item, secret) for item in value]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in _SENSITIVE_KEYS:
                continue
            cleaned[str(key)] = _scrub(item, secret)
        return cleaned
    return value


def _cache_io_delay(attempt: int) -> float:
    base = min(_CACHE_IO_MAX_DELAY_S, _CACHE_IO_BASE_DELAY_S * (2**attempt))
    return min(_CACHE_IO_MAX_DELAY_S, base + random.uniform(0.0, base * 0.25))


def _atomic_write_text(path: Path, text: str) -> None:
    """Write ``text`` via a same-directory temp file and ``os.replace``.

    The temporary file sits next to the destination so the replace stays on
    one volume and a crash cannot leave a half-written cache record in place.
    Guards only the ``os.replace`` step with ``_CACHE_IO_LOCK`` and retries
    transient ``PermissionError`` failures (Windows sharing violations)
    without holding the lock during backoff sleeps.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(_CACHE_IO_MAX_ATTEMPTS):
            try:
                with _CACHE_IO_LOCK:
                    os.replace(tmp_path, path)
                break
            except PermissionError:
                if attempt >= _CACHE_IO_MAX_ATTEMPTS - 1:
                    raise
                time.sleep(_cache_io_delay(attempt))
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _record(
    *,
    cache_key: str,
    model_id: str,
    prompt_version: str,
    schema_version: str,
    payload: dict[str, Any],
    usage: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "cache_key": cache_key,
        "model_id": model_id,
        "prompt_version": prompt_version,
        "schema_version": schema_version,
        "temperature": 0,
        "payload": payload,
        "usage": usage,
        "cached_at": datetime.now(UTC).isoformat(),
    }


def _parse_json_text(content: str) -> Any | None:
    stripped = content.strip()
    if not stripped:
        return None
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        return None


def _usage(payload: Mapping[str, Any]) -> dict[str, Any] | None:
    if "usage" not in payload or payload["usage"] is None:
        return None
    usage = payload["usage"]
    if not isinstance(usage, dict):
        raise DashScopeError("DashScope usage must be an object")
    return dict(usage)


def _chat_message(payload: Mapping[str, Any]) -> tuple[str, Any]:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        raise DashScopeError("DashScope response missing choices")
    first = choices[0]
    if not isinstance(first, dict):
        raise DashScopeError("DashScope response missing choices")
    message = first.get("message")
    if not isinstance(message, dict):
        raise DashScopeError("DashScope response missing message content")
    raw = message.get("content")
    if raw is None:
        return "", None
    if isinstance(raw, str):
        return raw, _parse_json_text(raw)
    if isinstance(raw, (dict, list)):
        content = json.dumps(
            raw,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        return content, raw
    raise DashScopeError("DashScope message content is not text")


def _chat_body(
    model_id: str,
    messages: Sequence[Mapping[str, Any]],
    response_format: Mapping[str, Any] | None,
    extra: Mapping[str, Any],
    *,
    enable_thinking: bool | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {}
    for key, value in extra.items():
        lowered = str(key).lower()
        if lowered in _SENSITIVE_KEYS or lowered in _RESERVED_CHAT_KEYS:
            continue
        body[str(key)] = value
    if enable_thinking is not None:
        body["enable_thinking"] = enable_thinking
    body["model"] = model_id
    body["messages"] = [dict(message) for message in messages]
    if response_format is not None:
        body["response_format"] = dict(response_format)
    body["temperature"] = 0
    return body


def _as_text_list(values: Sequence[str], name: str) -> list[str]:
    if isinstance(values, str):
        raise TypeError(f"{name} must be a sequence of strings, not a single string")
    return list(values)


def _finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise DashScopeError(f"DashScope {label} is not a number")
    number = float(value)
    if not math.isfinite(number):
        raise DashScopeError(f"DashScope {label} is not finite")
    return number


def _require_dimensions(vector: Sequence[float], dimensions: int) -> None:
    if len(vector) != dimensions:
        raise EmbeddingDimensionError(
            f"embedding length {len(vector)} does not match dimensions {dimensions}"
        )


def _as_vector(raw: Any) -> list[float]:
    if not isinstance(raw, list):
        raise DashScopeError("DashScope embedding vector is not a list")
    return [_finite_float(item, "embedding value") for item in raw]


def _embedding_rows(payload: Mapping[str, Any]) -> list[tuple[int | None, list[float]]]:
    raw_items: list[Any] | None = None
    index_names: tuple[str, ...] = ("index",)
    data = payload.get("data")
    if isinstance(data, list):
        raw_items = data
    else:
        output = payload.get("output")
        if isinstance(output, dict) and isinstance(output.get("embeddings"), list):
            raw_items = output["embeddings"]
            index_names = ("text_index", "index")
    if raw_items is None:
        raise DashScopeError("DashScope embedding response missing vectors")
    rows: list[tuple[int | None, list[float]]] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise DashScopeError("DashScope embedding item is not an object")
        index: int | None = None
        for name in index_names:
            candidate = item.get(name)
            if isinstance(candidate, int) and not isinstance(candidate, bool):
                index = candidate
                break
        rows.append((index, _as_vector(item.get("embedding"))))
    return rows


def _align_embeddings(
    rows: Sequence[tuple[int | None, list[float]]],
    expected: int,
) -> list[list[float]]:
    if len(rows) != expected:
        raise DashScopeError(
            "DashScope embedding response count does not match the request"
        )
    if any(index is None for index, _vector in rows):
        if any(index is not None for index, _vector in rows):
            raise DashScopeError("DashScope embedding response has an invalid index")
        return [vector for _index, vector in rows]
    ordered: list[list[float] | None] = [None] * expected
    seen: set[int] = set()
    for index, vector in rows:
        if index is None or index < 0 or index >= expected or index in seen:
            raise DashScopeError("DashScope embedding response has an invalid index")
        seen.add(index)
        ordered[index] = vector
    if any(vector is None for vector in ordered):
        raise DashScopeError("DashScope embedding response did not cover every input")
    return [vector for vector in ordered if vector is not None]


def _rerank_document(raw: Any) -> str | None:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        text = raw.get("text")
        if isinstance(text, str):
            return text
    return None


def _rerank_rows(payload: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    output = payload.get("output")
    raw: Any = None
    if isinstance(output, dict) and isinstance(output.get("results"), list):
        raw = output["results"]
    elif isinstance(payload.get("results"), list):
        raw = payload["results"]
    elif isinstance(payload.get("data"), list):
        raw = payload["data"]
    if not isinstance(raw, list):
        raise DashScopeError("DashScope rerank response missing results")
    rows: list[Mapping[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise DashScopeError("DashScope rerank result is not an object")
        rows.append(item)
    return rows


def _parse_rerank(
    payload: Mapping[str, Any],
    documents: Sequence[str],
) -> list[RerankItem]:
    items: list[RerankItem] = []
    for item in _rerank_rows(payload):
        index_raw = item.get("index")
        if isinstance(index_raw, bool) or not isinstance(index_raw, int):
            raise DashScopeError("DashScope rerank result missing index")
        if index_raw < 0 or index_raw >= len(documents):
            raise DashScopeError(
                f"DashScope rerank result index {index_raw} out of range for "
                f"{len(documents)} documents"
            )
        document = _rerank_document(item.get("document"))
        if document is None:
            document = documents[index_raw]
        score_raw = item.get("relevance_score")
        if score_raw is None:
            score_raw = item.get("score")
        items.append(
            RerankItem(
                index=index_raw,
                relevance_score=_finite_float(
                    score_raw,
                    "relevance_score",
                ),
                document=document,
            )
        )
    items.sort(key=lambda row: (-row.relevance_score, row.index))
    return items


def _item_dict(item: RerankItem) -> dict[str, Any]:
    return {
        "index": item.index,
        "relevance_score": item.relevance_score,
        "document": item.document,
    }


def _require_record(data: Mapping[str, Any], cache_key: str) -> None:
    missing = [field for field in _RECORD_FIELDS if field not in data]
    if missing:
        raise DashScopeError(f"corrupt cache file {cache_key}.json")
    if data.get("cache_key") != cache_key:
        raise DashScopeError(f"corrupt cache file {cache_key}.json")
    temperature = data.get("temperature")
    if isinstance(temperature, bool) or temperature != 0:
        raise DashScopeError(f"corrupt cache file {cache_key}.json")


def _extraction_from_record(
    record: Mapping[str, Any],
    *,
    from_cache: bool,
) -> ExtractionResponse:
    payload = record.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("content"), str):
        raise DashScopeError("corrupt extraction cache payload")
    usage = record.get("usage")
    if usage is not None and not isinstance(usage, dict):
        raise DashScopeError("corrupt extraction cache usage")
    return ExtractionResponse(
        cache_key=str(record["cache_key"]),
        model_id=str(record["model_id"]),
        prompt_version=str(record["prompt_version"]),
        schema_version=str(record["schema_version"]),
        content=payload["content"],
        parsed_json=payload.get("parsed_json"),
        usage=dict(usage) if isinstance(usage, dict) else None,
        from_cache=from_cache,
    )


def _vector_from_payload(payload: Mapping[str, Any], dimensions: int) -> list[float]:
    if payload.get("dimensions") != dimensions:
        raise EmbeddingDimensionError(
            f"cached embedding dimensions do not match {dimensions}"
        )
    vector = _as_vector(payload.get("vector"))
    _require_dimensions(vector, dimensions)
    return vector


def _rerank_from_record(record: Mapping[str, Any], *, from_cache: bool) -> RerankResponse:
    payload = record.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise DashScopeError("corrupt rerank cache payload")
    items: list[RerankItem] = []
    for item in payload["results"]:
        if not isinstance(item, dict):
            raise DashScopeError("corrupt rerank cache payload")
        index = item.get("index")
        if isinstance(index, bool) or not isinstance(index, int):
            raise DashScopeError("corrupt rerank cache payload")
        document = item.get("document")
        if document is not None and not isinstance(document, str):
            raise DashScopeError("corrupt rerank cache payload")
        items.append(
            RerankItem(
                index=index,
                relevance_score=_finite_float(item.get("relevance_score"), "relevance_score"),
                document=document,
            )
        )
    items.sort(key=lambda row: (-row.relevance_score, row.index))
    return RerankResponse(
        results=items,
        model_id=str(record["model_id"]),
        from_cache=from_cache,
    )


class DashScopeClient:
    """Synchronous DashScope client with deterministic disk replay.

    Pass ``transport`` or ``http_client`` for tests. The owned client is
    closed by :meth:`close` and by the context manager. An injected client
    stays open. ``offline_replay_only`` serves warm cache files and raises
    :class:`CacheMissInOfflineModeError` on a miss without calling HTTP.
    """

    def __init__(
        self,
        cache_dir: str | os.PathLike[str],
        *,
        api_key: str | None = None,
        base_url: str = DEFAULT_BASE_URL,
        rerank_url: str = DEFAULT_RERANK_URL,
        rerank_api_format: str = "dashscope",
        allow_empty_api_key: bool = False,
        offline_replay_only: bool = False,
        transport: httpx.BaseTransport | None = None,
        http_client: httpx.Client | None = None,
        timeout: float = 180.0,
        max_retries: int = 3,
        retry_backoff_s: float = 0.5,
        sleep_fn: Callable[[float], None] | None = None,
        trust_env: bool = True,
        embed_lru_max_size: int = 2048,
    ) -> None:
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError("max_retries must be an integer >= 0")
        if (
            isinstance(embed_lru_max_size, bool)
            or not isinstance(embed_lru_max_size, int)
            or embed_lru_max_size < 0
        ):
            raise ValueError("embed_lru_max_size must be an integer >= 0")
        if (
            isinstance(retry_backoff_s, bool)
            or not isinstance(retry_backoff_s, (int, float))
            or not math.isfinite(float(retry_backoff_s))
            or retry_backoff_s < 0
        ):
            raise ValueError("retry_backoff_s must be a number >= 0")
        if http_client is not None and transport is not None:
            raise DashScopeConfigError("pass only one of http_client or transport")
        if not str(base_url).strip():
            raise DashScopeConfigError("dashscope base_url is required")
        if not str(rerank_url).strip():
            raise DashScopeConfigError("dashscope rerank_url is required")
        normalized_rerank_format = str(rerank_api_format).strip().lower()
        if normalized_rerank_format not in _RERANK_API_FORMATS:
            raise ValueError(
                f"rerank_api_format must be one of {sorted(_RERANK_API_FORMATS)}, "
                f"got {rerank_api_format!r}"
            )
        self._cache_dir = Path(cache_dir)
        self._api_key = (api_key or "").strip()
        self._base_url = str(base_url).strip()
        self._rerank_url = str(rerank_url).strip()
        self.rerank_url = self._rerank_url
        self._rerank_api_format = normalized_rerank_format
        self.rerank_api_format = self._rerank_api_format
        self._allow_empty_api_key = bool(allow_empty_api_key)
        self._offline_replay_only = offline_replay_only
        self._max_retries = max_retries
        self._retry_backoff_s = float(retry_backoff_s)
        self._sleep_fn = time.sleep if sleep_fn is None else sleep_fn
        self._trust_env = trust_env
        self._embed_lru_max_size = embed_lru_max_size
        self._embed_lru: OrderedDict[tuple[str, int, str], tuple[float, ...]] = OrderedDict()
        self._embed_lru_lock = threading.Lock()
        self._owns_client = http_client is None
        if http_client is None:
            self._client = httpx.Client(
                transport=transport,
                timeout=timeout,
                trust_env=trust_env,
                limits=httpx.Limits(
                    max_keepalive_connections=16,
                    max_connections=32,
                    keepalive_expiry=60.0,
                ),
            )
        else:
            self._client = http_client
        self._closed = False

    def __enter__(self) -> Self:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        """Close the HTTP client when this object created it."""

        if self._owns_client and not self._closed:
            self._closed = True
            self._client.close()

    def __repr__(self) -> str:
        return (
            "DashScopeClient("
            f"base_url={self._base_url!r}, "
            f"cache_dir={self._cache_dir!r}, "
            f"offline_replay_only={self._offline_replay_only!r})"
        )

    def extract_structured(
        self,
        content_hash: str,
        messages: Sequence[Mapping[str, Any]],
        model_id: str,
        prompt_version: str,
        schema_version: str,
        temperature: float = 0.0,
        response_format: Mapping[str, Any] | None = None,
        extra_body: Mapping[str, Any] | None = None,
        max_tokens: int | None = None,
        enable_thinking: bool | None = None,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> ExtractionResponse:
        """Extract JSON at temperature 0, replaying ``cache_dir`` on a hit.

        A hit performs no HTTP. A miss in offline mode raises
        :class:`CacheMissInOfflineModeError`. Otherwise the client posts to
        ``{base_url}/chat/completions`` and stores only the response record.
        """

        _require_zero_temperature(temperature)
        extra = dict(extra_body) if extra_body is not None else {}
        if "temperature" in extra:
            _require_zero_temperature(extra["temperature"])
        _validate_enable_thinking(enable_thinking, extra)
        cache_key = compute_extraction_cache_key(
            content_hash,
            model_id,
            prompt_version,
            schema_version,
            enable_thinking=enable_thinking,
        )
        cached = self._load(_EXTRACTION_NS, cache_key)
        if cached is not None:
            self._require_extraction_meta(
                cached,
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
            )
            return _extraction_from_record(cached, from_cache=True)
        self._ensure_live("extraction")
        body = _chat_body(
            model_id,
            messages,
            response_format,
            extra,
            enable_thinking=enable_thinking,
        )
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        payload = self._post_json(
            self._url("chat/completions"),
            body,
            timeout=timeout,
            max_retries=max_retries,
        )
        content, parsed = _chat_message(payload)
        stored = self._store(
            _EXTRACTION_NS,
            _record(
                cache_key=cache_key,
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
                payload={"content": content, "parsed_json": parsed},
                usage=_usage(payload),
            ),
        )
        return _extraction_from_record(stored, from_cache=False)

    def stream_chat(
        self,
        content_hash: str,
        messages: Sequence[Mapping[str, Any]],
        model_id: str,
        prompt_version: str,
        schema_version: str,
        temperature: float = 0.0,
        extra_body: Mapping[str, Any] | None = None,
        max_tokens: int | None = None,
        enable_thinking: bool | None = None,
        *,
        on_token: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ExtractionResponse:
        """Stream chat completion tokens at temperature 0 with extraction-cache parity.

        On a disk-cache hit, replays the cached text to ``on_token`` in ~48-char
        chunks with zero HTTP. On an online miss, streams SSE chunks from
        ``{base_url}/chat/completions`` (falling back cleanly to non-stream JSON
        if the server ignores ``stream=True``). Retries transient failures only
        before the first token has been emitted, and writes to disk cache only
        when the stream completes cleanly without cancellation.
        """

        _require_zero_temperature(temperature)
        extra = dict(extra_body) if extra_body is not None else {}
        if "temperature" in extra:
            _require_zero_temperature(extra["temperature"])
        _validate_enable_thinking(enable_thinking, extra)
        cache_key = compute_extraction_cache_key(
            content_hash,
            model_id,
            prompt_version,
            schema_version,
            enable_thinking=enable_thinking,
        )
        cached = self._load(_EXTRACTION_NS, cache_key)
        if cached is not None:
            self._require_extraction_meta(
                cached,
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
            )
            result = _extraction_from_record(cached, from_cache=True)
            if on_token is not None and result.content:
                for idx in range(0, len(result.content), 48):
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    with suppress(Exception):
                        on_token(result.content[idx : idx + 48])
            return result

        self._ensure_live("extraction")
        if cancel_event is not None and cancel_event.is_set():
            return ExtractionResponse(
                cache_key=cache_key,
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
                content="",
                parsed_json=None,
                usage=None,
                from_cache=False,
            )

        body = _chat_body(
            model_id,
            messages,
            None,
            extra,
            enable_thinking=enable_thinking,
        )
        body["stream"] = True
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        try:
            encoded = json.dumps(dict(body), ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raise DashScopeError("DashScope request body is not JSON serializable") from None
        payload_bytes = encoded.encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        url = self._url("chat/completions")

        chunks: list[str] = []
        emitted_any_token = False
        stream_done = False
        cancelled = False
        finish_reason: str | None = None
        usage: dict[str, Any] | None = None

        attempt = 0
        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            try:
                with self._client.stream(
                    "POST", url, content=payload_bytes, headers=headers
                ) as response:
                    if response.status_code >= 400:
                        response.read()
                        if (
                            response.status_code in _RETRYABLE_STATUS
                            and attempt < self._max_retries
                            and not emitted_any_token
                        ):
                            self._sleep_before_retry(attempt, response)
                            attempt += 1
                            continue
                        self._raise_http(response)

                    content_type = (response.headers.get("content-type") or "").lower()
                    if (
                        "application/json" in content_type
                        and "text/event-stream" not in content_type
                    ):
                        response.read()
                        try:
                            payload = response.json()
                        except json.JSONDecodeError:
                            raise DashScopeError("DashScope response was not JSON") from None
                        if not isinstance(payload, dict):
                            raise DashScopeError("DashScope response was not a JSON object")
                        if payload.get("error"):
                            self._raise_payload_error(payload["error"])
                        choices = payload.get("choices")
                        if (
                            isinstance(choices, list)
                            and choices
                            and isinstance(choices[0], dict)
                        ):
                            raw_finish = choices[0].get("finish_reason")
                            if isinstance(raw_finish, str) and raw_finish:
                                finish_reason = raw_finish
                        content_text, _ = _chat_message(payload)
                        usage = _usage(payload)
                        if content_text:
                            chunks.append(content_text)
                            emitted_any_token = True
                            if on_token is not None:
                                if cancel_event is not None and cancel_event.is_set():
                                    cancelled = True
                                else:
                                    with suppress(Exception):
                                        on_token(content_text)
                        if cancel_event is not None and cancel_event.is_set():
                            cancelled = True
                        else:
                            stream_done = True
                        break

                    for raw_line in response.iter_lines():
                        if cancel_event is not None and cancel_event.is_set():
                            cancelled = True
                            break
                        line = raw_line.rstrip("\r")
                        if not line or line.startswith(":"):
                            continue
                        if not line.startswith("data:"):
                            continue
                        payload_str = line[5:].strip()
                        if not payload_str:
                            continue
                        if payload_str == "[DONE]":
                            stream_done = True
                            break
                        try:
                            chunk_obj = json.loads(payload_str)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(chunk_obj, dict):
                            continue
                        if chunk_obj.get("error"):
                            self._raise_payload_error(chunk_obj["error"])
                        chunk_usage = chunk_obj.get("usage")
                        if isinstance(chunk_usage, dict):
                            usage = dict(chunk_usage)
                        choices = chunk_obj.get("choices")
                        if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                            choice = choices[0]
                            raw_finish = choice.get("finish_reason")
                            if isinstance(raw_finish, str) and raw_finish:
                                finish_reason = raw_finish
                            delta = choice.get("delta")
                            piece: Any = None
                            if isinstance(delta, dict):
                                piece = delta.get("content")
                            elif isinstance(choice.get("message"), dict):
                                piece = choice["message"].get("content")
                            if isinstance(piece, str) and piece:
                                chunks.append(piece)
                                emitted_any_token = True
                                if on_token is not None:
                                    with suppress(Exception):
                                        on_token(piece)
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled = True
                    if not cancelled and not stream_done and finish_reason is None:
                        if not emitted_any_token and attempt < self._max_retries:
                            self._sleep_before_retry(attempt, response)
                            attempt += 1
                            continue
                        raise DashScopeError(
                            "DashScope stream ended unexpectedly before completion"
                        )
                    break
            except httpx.TransportError as exc:
                if (
                    not emitted_any_token
                    and attempt < self._max_retries
                    and not (cancel_event is not None and cancel_event.is_set())
                ):
                    self._sleep_before_retry(attempt, None)
                    attempt += 1
                    continue
                raise DashScopeError(
                    f"DashScope stream request failed ({type(exc).__name__})"
                ) from None
            except httpx.HTTPError as exc:
                raise DashScopeError(
                    f"DashScope stream request failed ({type(exc).__name__})"
                ) from None

        content = "".join(chunks)
        parsed = _parse_json_text(content)
        if (
            not cancelled
            and (stream_done or finish_reason is not None)
            and bool(content.strip())
            and finish_reason not in {"length", "content_filter"}
        ):
            stored = self._store(
                _EXTRACTION_NS,
                _record(
                    cache_key=cache_key,
                    model_id=model_id,
                    prompt_version=prompt_version,
                    schema_version=schema_version,
                    payload={"content": content, "parsed_json": parsed},
                    usage=usage,
                ),
            )
            return _extraction_from_record(stored, from_cache=False)
        return ExtractionResponse(
            cache_key=cache_key,
            model_id=model_id,
            prompt_version=prompt_version,
            schema_version=schema_version,
            content=content,
            parsed_json=parsed,
            usage=usage,
            from_cache=False,
        )

    def _raise_payload_error(self, error_obj: Any) -> None:
        if isinstance(error_obj, Mapping):
            raw_detail = error_obj.get("message") or error_obj.get("code") or str(error_obj)
        else:
            raw_detail = str(error_obj)
        detail = _redact_text(str(raw_detail), self._api_key).strip()
        if len(detail) > 500:
            detail = detail[:500]
        message = f"DashScope error: {detail}" if detail else "DashScope error"
        if self._api_key and self._api_key in message:
            message = "DashScope error"
        raise DashScopeError(message)

    def clear_embed_lru(self) -> None:
        """Clear the bounded in-RAM embedding LRU cache."""

        with self._embed_lru_lock:
            self._embed_lru.clear()

    def embed_texts(
        self,
        texts: Sequence[str],
        model_id: str = DEFAULT_EMBEDDING_MODEL,
        dimensions: int = DEFAULT_EMBEDDING_DIMENSIONS,
    ) -> EmbeddingResponse:
        """Embed ``texts``, checking RAM LRU then disk before calling HTTP.

        Every returned vector has length ``dimensions`` (PRD default 1024)
        and occupies the same position as its input text.
        """

        if isinstance(dimensions, bool) or not isinstance(dimensions, int) or dimensions < 1:
            raise ValueError("dimensions must be a positive integer")
        text_list = _as_text_list(texts, "texts")
        ordered: list[list[float] | None] = [None] * len(text_list)
        miss_texts: list[str] = []
        miss_slots: list[list[int]] = []
        slot_of: dict[str, int] = {}
        hits = 0
        for position, text in enumerate(text_list):
            cached_vector = self._lru_get_embedding(model_id, dimensions, text)
            if cached_vector is not None:
                ordered[position] = cached_vector
                hits += 1
                continue
            cached_vector = self._read_embedding(text, model_id, dimensions)
            if cached_vector is not None:
                self._lru_put_embedding(model_id, dimensions, text, cached_vector)
                ordered[position] = list(cached_vector)
                hits += 1
                continue
            slot = slot_of.get(text)
            if slot is None:
                slot_of[text] = len(miss_texts)
                miss_texts.append(text)
                miss_slots.append([position])
            else:
                miss_slots[slot].append(position)
        misses = len(text_list) - hits
        if misses == 0:
            return EmbeddingResponse(
                vectors=[vector for vector in ordered if vector is not None],
                model_id=model_id,
                dimensions=dimensions,
                cache_hits=hits,
                cache_misses=0,
            )
        self._ensure_live("embedding")
        fetched, usage = self._fetch_embeddings(miss_texts, model_id, dimensions)
        for vector in fetched:
            _require_dimensions(vector, dimensions)
        for text, vector in zip(miss_texts, fetched, strict=True):
            stored = self._store(
                _EMBEDDING_NS,
                _record(
                    cache_key=compute_embedding_cache_key(text, model_id, dimensions),
                    model_id=model_id,
                    prompt_version="",
                    schema_version="",
                    payload={"vector": vector, "dimensions": dimensions},
                    usage=usage,
                ),
            )
            cleaned = _vector_from_payload(stored["payload"], dimensions)
            self._lru_put_embedding(model_id, dimensions, text, cleaned)
            for position in miss_slots[slot_of[text]]:
                ordered[position] = list(cleaned)
        vectors = [vector for vector in ordered if vector is not None]
        if len(vectors) != len(text_list):
            raise DashScopeError("embedding result does not cover every input")
        return EmbeddingResponse(
            vectors=vectors,
            model_id=model_id,
            dimensions=dimensions,
            cache_hits=hits,
            cache_misses=misses,
        )

    def rerank(
        self,
        query: str,
        documents: Sequence[str],
        model_id: str = DEFAULT_RERANK_MODEL,
        top_n: int | None = None,
        instruct: str | None = None,
    ) -> RerankResponse:
        """Rerank ``documents`` and sort by descending relevance score.

        The request goes to ``rerank_url``. Both ``output.results``, a
        top-level ``results`` array, and a top-level ``data`` array are
        accepted. A second call with the same query, documents, model,
        ``top_n``, and ``instruct`` is served from disk.
        """

        if top_n is not None and (
            isinstance(top_n, bool) or not isinstance(top_n, int) or top_n < 1
        ):
            raise ValueError("top_n must be a positive integer or None")
        docs = _as_text_list(documents, "documents")
        if not docs:
            return RerankResponse(results=[], model_id=model_id, from_cache=False)
        cache_key = compute_rerank_cache_key(
            query,
            docs,
            model_id,
            top_n,
            instruct=instruct,
            rerank_api_format=self._rerank_api_format,
        )
        cached = self._load(_RERANK_NS, cache_key)
        if cached is not None:
            if cached.get("model_id") != model_id:
                raise DashScopeError(f"corrupt cache file {cache_key}.json")
            return _rerank_from_record(cached, from_cache=True)
        self._ensure_live("rerank")
        if self._rerank_api_format == "openai_compat":
            body: dict[str, Any] = {
                "model": model_id,
                "query": query,
                "documents": docs,
            }
            if top_n is not None:
                body["top_n"] = top_n
            if instruct is not None:
                body["instruct"] = instruct
        else:
            parameters: dict[str, Any] = {"return_documents": True}
            if top_n is not None:
                parameters["top_n"] = top_n
            if instruct is not None:
                parameters["instruct"] = instruct
            body = {
                "model": model_id,
                "input": {"query": query, "documents": docs},
                "parameters": parameters,
            }
        payload = self._post_json(self._rerank_url, body)
        items = _parse_rerank(payload, docs)
        if top_n is not None:
            items = items[:top_n]
        stored = self._store(
            _RERANK_NS,
            _record(
                cache_key=cache_key,
                model_id=model_id,
                prompt_version="",
                schema_version="",
                payload={"results": [_item_dict(item) for item in items]},
                usage=_usage(payload),
            ),
        )
        return _rerank_from_record(stored, from_cache=False)

    def _url(self, path: str) -> str:
        return self._base_url.rstrip("/") + "/" + path.lstrip("/")

    def _cache_path(self, namespace: str, cache_key: str) -> Path:
        if namespace not in {_EXTRACTION_NS, _EMBEDDING_NS, _RERANK_NS}:
            raise DashScopeError("unknown cache namespace")
        if not _CACHE_KEY_RE.fullmatch(cache_key):
            raise DashScopeError("invalid cache key")
        return self._cache_dir / namespace / f"{cache_key}.json"

    def _load(self, namespace: str, cache_key: str) -> dict[str, Any] | None:
        path = self._cache_path(namespace, cache_key)
        raw: str | None = None
        for attempt in range(_CACHE_IO_MAX_ATTEMPTS):
            try:
                with _CACHE_IO_LOCK:
                    if not path.is_file():
                        return None
                    raw = path.read_text(encoding="utf-8")
                break
            except PermissionError:
                if attempt >= _CACHE_IO_MAX_ATTEMPTS - 1:
                    raise DashScopeError(f"corrupt cache file {path.name}") from None
                time.sleep(_cache_io_delay(attempt))
            except OSError:
                raise DashScopeError(f"corrupt cache file {path.name}") from None
        if raw is None:
            raise DashScopeError(f"corrupt cache file {path.name}")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            raise DashScopeError(f"corrupt cache file {path.name}") from None
        if not isinstance(data, dict):
            raise DashScopeError(f"corrupt cache file {path.name}")
        _require_record(data, cache_key)
        return data

    def _store(self, namespace: str, record: dict[str, Any]) -> dict[str, Any]:
        cleaned = _scrub(record, self._api_key)
        if not isinstance(cleaned, dict):
            raise DashScopeError("cache record must be an object")
        try:
            text = json.dumps(
                cleaned,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        except (TypeError, ValueError):
            raise DashScopeError("cache record is not JSON serializable") from None
        text += "\n"
        if self._api_key and self._api_key in text:
            raise DashScopeError(
                "refusing to persist a cache record that contains the API key"
            )
        cache_key = str(cleaned["cache_key"])
        _atomic_write_text(self._cache_path(namespace, cache_key), text)
        return cleaned

    def _ensure_live(self, kind: str) -> None:
        if self._offline_replay_only:
            raise CacheMissInOfflineModeError(
                f"offline replay has no cached {kind} response for this request"
            )
        if not self._api_key and not self._allow_empty_api_key:
            raise DashScopeConfigError(
                "dashscope_api_key is required when the response is not already cached"
            )

    def _post_json(
        self,
        url: str,
        body: Mapping[str, Any],
        *,
        timeout: float | None = None,
        max_retries: int | None = None,
    ) -> dict[str, Any]:
        if self._offline_replay_only:
            raise CacheMissInOfflineModeError(
                "offline replay has no cached response for this request"
            )
        if not self._api_key and not self._allow_empty_api_key:
            raise DashScopeConfigError(
                "dashscope_api_key is required when the response is not already cached"
            )
        try:
            encoded = json.dumps(dict(body), ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raise DashScopeError("DashScope request body is not JSON serializable") from None
        payload_bytes = encoded.encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        retry_limit = (
            self._max_retries
            if max_retries is None
            else max(0, int(max_retries))
        )
        post_kwargs: dict[str, Any] = {"content": payload_bytes, "headers": headers}
        if timeout is not None:
            if isinstance(timeout, bool) or not math.isfinite(float(timeout)) or float(timeout) <= 0:
                raise ValueError("timeout must be a positive finite number")
            post_kwargs["timeout"] = httpx.Timeout(float(timeout))
        attempt = 0
        while True:
            try:
                response = self._client.post(url, **post_kwargs)
            except _TRANSIENT_HTTPX as exc:
                if attempt >= retry_limit:
                    raise DashScopeError(
                        f"DashScope request failed ({type(exc).__name__})"
                    ) from None
                self._sleep_before_retry(attempt, None)
                attempt += 1
                continue
            except httpx.HTTPError as exc:
                raise DashScopeError(
                    f"DashScope request failed ({type(exc).__name__})"
                ) from None
            if 200 <= response.status_code < 300:
                try:
                    payload = response.json()
                except json.JSONDecodeError:
                    raise DashScopeError("DashScope response was not JSON") from None
                if not isinstance(payload, dict):
                    raise DashScopeError("DashScope response was not a JSON object")
                return payload
            if response.status_code in _RETRYABLE_STATUS and attempt < retry_limit:
                self._sleep_before_retry(attempt, response)
                attempt += 1
                continue
            self._raise_http(response)

    def _sleep_before_retry(self, attempt: int, response: httpx.Response | None) -> None:
        delay = self._retry_backoff_s * (2 ** attempt)
        if response is not None and response.status_code in _RETRY_AFTER_STATUS:
            retry_after = _retry_after_delay(response)
            if retry_after is not None:
                delay = retry_after
        if delay > 0:
            self._sleep_fn(delay)

    def _raise_http(self, response: httpx.Response) -> None:
        detail = _redact_text(
            response.content.decode("utf-8", errors="replace"),
            self._api_key,
        ).strip()
        if len(detail) > 500:
            detail = detail[:500]
        message = (
            f"DashScope HTTP {response.status_code}: {detail}"
            if detail
            else f"DashScope HTTP {response.status_code}"
        )
        if self._api_key and self._api_key in message:
            message = f"DashScope HTTP {response.status_code}"
        raise DashScopeHTTPError(response.status_code, message)

    def _require_extraction_meta(
        self,
        record: Mapping[str, Any],
        *,
        model_id: str,
        prompt_version: str,
        schema_version: str,
    ) -> None:
        if (
            record.get("model_id") != model_id
            or record.get("prompt_version") != prompt_version
            or record.get("schema_version") != schema_version
        ):
            raise DashScopeError(f"corrupt cache file {record.get('cache_key')}.json")

    def _lru_get_embedding(
        self,
        model_id: str,
        dimensions: int,
        text: str,
    ) -> list[float] | None:
        if self._embed_lru_max_size == 0:
            return None
        key = (model_id, dimensions, text)
        with self._embed_lru_lock:
            vec = self._embed_lru.get(key)
            if vec is None:
                return None
            self._embed_lru.move_to_end(key)
            return list(vec)

    def _lru_put_embedding(
        self,
        model_id: str,
        dimensions: int,
        text: str,
        vector: Sequence[float],
    ) -> None:
        if self._embed_lru_max_size == 0:
            return
        key = (model_id, dimensions, text)
        frozen = tuple(float(x) for x in vector)
        with self._embed_lru_lock:
            if key in self._embed_lru:
                self._embed_lru.move_to_end(key)
                self._embed_lru[key] = frozen
                return
            self._embed_lru[key] = frozen
            while len(self._embed_lru) > self._embed_lru_max_size:
                self._embed_lru.popitem(last=False)

    def _read_embedding(
        self,
        text: str,
        model_id: str,
        dimensions: int,
    ) -> list[float] | None:
        cache_key = compute_embedding_cache_key(text, model_id, dimensions)
        cached = self._load(_EMBEDDING_NS, cache_key)
        if cached is None:
            return None
        if cached.get("model_id") != model_id:
            raise DashScopeError(f"corrupt cache file {cache_key}.json")
        payload = cached.get("payload")
        if not isinstance(payload, dict):
            raise DashScopeError(f"corrupt cache file {cache_key}.json")
        return _vector_from_payload(payload, dimensions)

    def _fetch_embeddings(
        self,
        texts: Sequence[str],
        model_id: str,
        dimensions: int,
    ) -> tuple[list[list[float]], dict[str, Any] | None]:
        payload = self._post_json(
            self._url("embeddings"),
            {"model": model_id, "input": list(texts), "dimensions": dimensions},
        )
        vectors = _align_embeddings(_embedding_rows(payload), len(texts))
        return vectors, _usage(payload)
