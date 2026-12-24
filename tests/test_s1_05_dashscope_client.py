"""S1-05 offline checks for the DashScope client and its disk cache."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from polymer_kb import clients as clients_pkg
from polymer_kb.clients import (
    DEFAULT_EMBEDDING_DIMENSIONS,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_RERANK_MODEL,
    DEFAULT_RERANK_URL,
    CacheMissInOfflineModeError,
    DashScopeClient,
    DashScopeConfigError,
    DashScopeError,
    DashScopeHTTPError,
    EmbeddingDimensionError,
    NonZeroTemperatureError,
    compute_embedding_cache_key,
    compute_extraction_cache_key,
    compute_rerank_cache_key,
)

SECRET = "sk-secret-test-key-999"
BASE_URL = "https://dashscope.test/compatible-mode/v1"
USER_MESSAGE = "MSG_NOT_IN_CACHE_77"
CHAT_CONTENT = '{"property_name_std":"tensile_strength","value_si":185}'
EXTRACT: dict[str, Any] = {
    "content_hash": "hash-1",
    "messages": [{"role": "user", "content": USER_MESSAGE}],
    "model_id": "qwen-plus",
    "prompt_version": "prompt-v1",
    "schema_version": "schema-v1",
}
_RECORD_FIELDS = {
    "cache_key",
    "cached_at",
    "model_id",
    "payload",
    "prompt_version",
    "schema_version",
    "temperature",
    "usage",
}


def _vector(text: str, dimensions: int = DEFAULT_EMBEDDING_DIMENSIONS) -> list[float]:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return [((digest[i % len(digest)] + i) % 251) / 250 for i in range(dimensions)]


def _chat_response(content: str, *, usage: dict[str, int] | None = None) -> httpx.Response:
    body: dict[str, Any] = {
        "choices": [{"message": {"role": "assistant", "content": content}}],
    }
    if usage is not None:
        body["usage"] = usage
    return httpx.Response(200, json=body)


def _client(cache_dir: Path, handler: Any, **kwargs: Any) -> DashScopeClient:
    return DashScopeClient(
        cache_dir,
        api_key=kwargs.pop("api_key", SECRET),
        base_url=kwargs.pop("base_url", BASE_URL),
        transport=httpx.MockTransport(handler),
        **kwargs,
    )


def _load_cache(cache_dir: Path, namespace: str, cache_key: str) -> dict[str, Any]:
    sharded = cache_dir / namespace / cache_key[:2] / cache_key[2:4] / f"{cache_key}.json"
    path = sharded if sharded.is_file() else (cache_dir / namespace / f"{cache_key}.json")
    return json.loads(path.read_text(encoding="utf-8"))


def _assert_no_secret(cache_dir: Path) -> None:
    files = [path for path in cache_dir.rglob("*") if path.is_file()]
    assert files
    assert list(cache_dir.rglob("*.tmp")) == []
    for path in files:
        blob = path.read_bytes()
        assert SECRET.encode() not in blob
        assert b"Authorization" not in blob
        assert b"Bearer" not in blob


def test_public_surface_exports_client_contract() -> None:
    expected = {
        "DashScopeClient",
        "DashScopeError",
        "DashScopeConfigError",
        "NonZeroTemperatureError",
        "CacheMissInOfflineModeError",
        "EmbeddingDimensionError",
        "DashScopeHTTPError",
        "ExtractionResponse",
        "EmbeddingResponse",
        "RerankItem",
        "RerankResponse",
        "compute_extraction_cache_key",
        "compute_embedding_cache_key",
        "compute_rerank_cache_key",
    }
    assert expected <= set(clients_pkg.__all__)
    assert not issubclass(NonZeroTemperatureError, DashScopeError)
    assert issubclass(NonZeroTemperatureError, ValueError)
    assert issubclass(CacheMissInOfflineModeError, DashScopeError)
    assert issubclass(DashScopeHTTPError, DashScopeError)


def test_cache_keys_are_canonical_sha256() -> None:
    extraction = compute_extraction_cache_key("h", "m", "p", "s")
    encoded = json.dumps(["h", "m", "p", "s"], ensure_ascii=False, separators=(",", ":"))
    assert extraction == hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    assert len(extraction) == 64
    assert extraction == extraction.lower()
    assert compute_extraction_cache_key("h", "m", "p", "s") == extraction
    for mutated in (
        compute_extraction_cache_key("h2", "m", "p", "s"),
        compute_extraction_cache_key("h", "m2", "p", "s"),
        compute_extraction_cache_key("h", "m", "p2", "s"),
        compute_extraction_cache_key("h", "m", "p", "s2"),
        compute_extraction_cache_key("a|b", "c", "d", "e"),
    ):
        assert mutated != extraction
    assert compute_extraction_cache_key("a|b", "c", "d", "e") != (
        compute_extraction_cache_key("a", "b|c", "d", "e")
    )

    embedding = compute_embedding_cache_key("text", DEFAULT_EMBEDDING_MODEL, 1024)
    embed_raw = json.dumps(
        ["text", DEFAULT_EMBEDDING_MODEL, 1024],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    assert embedding == hashlib.sha256(embed_raw.encode("utf-8")).hexdigest()
    assert embedding != compute_embedding_cache_key("text", DEFAULT_EMBEDDING_MODEL, 768)
    assert embedding != compute_embedding_cache_key("other", DEFAULT_EMBEDDING_MODEL, 1024)

    rerank = compute_rerank_cache_key("q", ["a", "b"], DEFAULT_RERANK_MODEL, None)
    rerank_raw = json.dumps(
        ["q", ["a", "b"], DEFAULT_RERANK_MODEL, None],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    assert rerank == hashlib.sha256(rerank_raw.encode("utf-8")).hexdigest()
    assert rerank != compute_rerank_cache_key("q", ["b", "a"], DEFAULT_RERANK_MODEL, None)
    assert rerank != compute_rerank_cache_key("q", ["a", "b"], DEFAULT_RERANK_MODEL, 1)


@pytest.mark.parametrize("temperature", [0.1, 1, -0.2, False, True])
def test_nonzero_temperature_is_rejected(tmp_path: Path, temperature: object) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise AssertionError("temperature rejection must not call HTTP")

    with _client(tmp_path, handler) as client:
        with pytest.raises(NonZeroTemperatureError):
            client.extract_structured(**EXTRACT, temperature=temperature)
        with pytest.raises(NonZeroTemperatureError):
            client.extract_structured(**EXTRACT, extra_body={"temperature": 0.2})
    assert calls["n"] == 0
    assert list(tmp_path.rglob("*.json")) == []


def test_extraction_cache_hit_miss_matrix_and_new_client(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _chat_response(
            CHAT_CONTENT,
            usage={"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10},
        )

    with _client(tmp_path, handler) as client:
        assert SECRET not in repr(client)
        first = client.extract_structured(
            **EXTRACT,
            temperature=0,
            response_format={"type": "json_object"},
            extra_body={"enable_thinking": False},
        )
        assert first.from_cache is False
        assert first.parsed_json == {
            "property_name_std": "tensile_strength",
            "value_si": 185,
        }
        assert first.usage == {
            "prompt_tokens": 4,
            "completion_tokens": 6,
            "total_tokens": 10,
        }
        raw = calls[0].content.decode("utf-8")
        body = json.loads(raw)
        assert calls[0].method == "POST"
        assert str(calls[0].url) == f"{BASE_URL}/chat/completions"
        assert calls[0].headers["Authorization"] == f"Bearer {SECRET}"
        assert body["temperature"] == 0
        assert isinstance(body["temperature"], int)
        assert '"temperature": 0' in raw
        assert body["model"] == "qwen-plus"
        assert body["messages"] == EXTRACT["messages"]
        assert body["response_format"] == {"type": "json_object"}
        assert body["enable_thinking"] is False

        second = client.extract_structured(
            **{
                **EXTRACT,
                "messages": [{"role": "user", "content": "different message"}],
            },
            response_format={"type": "json_object"},
        )
        assert second.from_cache is True
        assert second.cache_key == first.cache_key
        assert second.content == first.content
        assert len(calls) == 1

        seen = {first.cache_key}
        variants = {
            "content_hash": "hash-2",
            "model_id": "qwen-max",
            "prompt_version": "prompt-v2",
            "schema_version": "schema-v2",
        }
        for field, value in variants.items():
            kwargs = dict(EXTRACT)
            kwargs[field] = value
            missed = client.extract_structured(**kwargs)
            assert missed.from_cache is False
            assert missed.cache_key not in seen
            assert missed.cache_key == compute_extraction_cache_key(
                kwargs["content_hash"],
                kwargs["model_id"],
                kwargs["prompt_version"],
                kwargs["schema_version"],
            )
            seen.add(missed.cache_key)
        assert len(calls) == 1 + len(variants)

    stored = _load_cache(tmp_path, "extraction", first.cache_key)
    assert set(stored) == _RECORD_FIELDS
    assert stored["temperature"] == 0
    assert stored["model_id"] == "qwen-plus"
    assert stored["prompt_version"] == "prompt-v1"
    assert stored["schema_version"] == "schema-v1"
    assert stored["payload"] == {
        "content": CHAT_CONTENT,
        "parsed_json": {"property_name_std": "tensile_strength", "value_si": 185},
    }
    assert USER_MESSAGE not in json.dumps(stored)
    assert SECRET not in json.dumps(stored)

    replay_calls = {"n": 0}

    def replay_handler(request: httpx.Request) -> httpx.Response:
        replay_calls["n"] += 1
        raise AssertionError("a new client must replay the disk cache")

    with _client(tmp_path, replay_handler, api_key="") as replay:
        cached = replay.extract_structured(**EXTRACT)
    assert cached.from_cache is True
    assert cached.cache_key == first.cache_key
    assert cached.parsed_json == first.parsed_json
    assert replay_calls["n"] == 0


def test_plain_text_content_leaves_parsed_json_empty(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _chat_response("not json")

    with _client(tmp_path, handler) as client:
        result = client.extract_structured(**{**EXTRACT, "content_hash": "plain"})
    assert result.content == "not json"
    assert result.parsed_json is None
    assert result.usage is None


def test_offline_replay_blocks_cold_cache_and_serves_warm_cache(tmp_path: Path) -> None:
    cold_calls = {"n": 0}

    def cold_handler(request: httpx.Request) -> httpx.Response:
        cold_calls["n"] += 1
        raise AssertionError("offline mode must not call HTTP")

    with _client(
        tmp_path,
        cold_handler,
        offline_replay_only=True,
        api_key="",
    ) as cold:
        with pytest.raises(CacheMissInOfflineModeError):
            cold.extract_structured(**EXTRACT)
        with pytest.raises(CacheMissInOfflineModeError):
            cold.embed_texts(["alpha"])
        with pytest.raises(CacheMissInOfflineModeError):
            cold.rerank("q", ["doc"])
    assert cold_calls["n"] == 0

    def warm_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content)
        if path.endswith("/chat/completions"):
            return _chat_response(CHAT_CONTENT, usage={"total_tokens": 2})
        if path.endswith("/embeddings"):
            data = [
                {"index": index, "embedding": _vector(text)}
                for index, text in enumerate(body["input"])
            ]
            return httpx.Response(
                200,
                json={"data": data, "usage": {"total_tokens": len(data)}},
            )
        results = [
            {
                "index": index,
                "relevance_score": 0.4,
                "document": {"text": doc},
            }
            for index, doc in enumerate(body["input"]["documents"])
        ]
        return httpx.Response(
            200,
            json={"output": {"results": results}, "usage": {"total_tokens": 1}},
        )

    with _client(tmp_path, warm_handler) as warm:
        warm.extract_structured(**EXTRACT)
        warm.embed_texts(["alpha"])
        warm.rerank("q", ["doc"])

    replay_calls = {"n": 0}

    def replay_handler(request: httpx.Request) -> httpx.Response:
        replay_calls["n"] += 1
        raise AssertionError("warm offline replay must not call HTTP")

    with _client(
        tmp_path,
        replay_handler,
        offline_replay_only=True,
        api_key="",
    ) as replay:
        extracted = replay.extract_structured(**EXTRACT)
        embedded = replay.embed_texts(["alpha"])
        ranked = replay.rerank("q", ["doc"])
    assert replay_calls["n"] == 0
    assert extracted.from_cache is True
    assert embedded.cache_hits == 1
    assert embedded.cache_misses == 0
    assert embedded.vectors == [_vector("alpha")]
    assert ranked.from_cache is True
    assert ranked.results[0].document == "doc"


def test_missing_api_key_does_not_call(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise AssertionError("missing key must not call HTTP")

    with _client(tmp_path, handler, api_key="   ") as client:
        with pytest.raises(DashScopeConfigError) as caught:
            client.extract_structured(**EXTRACT)
        with pytest.raises(DashScopeConfigError):
            client.embed_texts(["alpha"])
        with pytest.raises(DashScopeConfigError):
            client.rerank("q", ["doc"])
    assert calls["n"] == 0
    assert SECRET not in str(caught.value)
    assert "Bearer" not in str(caught.value)


@pytest.mark.parametrize("status_code", [401, 500])
def test_http_errors_redact_the_api_key(tmp_path: Path, status_code: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == f"Bearer {SECRET}"
        return httpx.Response(
            status_code,
            text=f"denied {SECRET} Authorization: Bearer {SECRET}",
            headers={"X-Debug": SECRET},
        )

    with (
        _client(tmp_path, handler) as client,
        pytest.raises(DashScopeHTTPError) as caught,
    ):
        client.extract_structured(**EXTRACT)
    error = caught.value
    assert error.status_code == status_code
    assert isinstance(error, DashScopeError)
    assert SECRET not in str(error)
    assert SECRET not in repr(error)
    assert all(SECRET not in str(arg) for arg in error.args)
    assert error.__cause__ is None
    assert list(tmp_path.rglob("*.json")) == []


def test_cache_files_never_store_the_api_key(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content)
        if path.endswith("/chat/completions"):
            content_hash = body["messages"][0]["content"]
            if content_hash == "echo":
                content = f'{{"note":"{SECRET}"}}'
            else:
                content = CHAT_CONTENT
            return _chat_response(content, usage={"total_tokens": 1})
        if path.endswith("/embeddings"):
            data = [
                {"index": index, "embedding": _vector(text)}
                for index, text in enumerate(body["input"])
            ]
            return httpx.Response(200, json={"data": data, "usage": {"total_tokens": 1}})
        return httpx.Response(
            200,
            json={
                "output": {
                    "results": [
                        {
                            "index": 0,
                            "relevance_score": 0.5,
                            "document": {"text": "doc"},
                        }
                    ]
                },
                "usage": {"total_tokens": 1},
            },
        )

    with _client(tmp_path, handler) as client:
        client.extract_structured(**EXTRACT)
        echoed = client.extract_structured(
            **{
                **EXTRACT,
                "content_hash": "echo-hash",
                "messages": [{"role": "user", "content": "echo"}],
            }
        )
        client.embed_texts(["alpha"])
        client.rerank("q", ["doc"])
    assert SECRET not in echoed.content
    assert echoed.parsed_json == {"note": "[REDACTED]"}
    _assert_no_secret(tmp_path)


def test_embed_texts_reuses_disk_cache_in_input_order(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = json.loads(request.content)
        assert body["model"] == DEFAULT_EMBEDDING_MODEL
        assert body["dimensions"] == DEFAULT_EMBEDDING_DIMENSIONS
        assert str(request.url) == f"{BASE_URL}/embeddings"
        data = [
            {"index": index, "embedding": _vector(text), "object": "embedding"}
            for index, text in enumerate(body["input"])
        ]
        data.reverse()
        return httpx.Response(
            200,
            json={"data": data, "usage": {"prompt_tokens": len(data), "total_tokens": len(data)}},
        )

    with _client(tmp_path, handler) as first_client:
        first = first_client.embed_texts(["alpha", "beta"])
    assert len(calls) == 1
    assert json.loads(calls[0].content)["input"] == ["alpha", "beta"]
    assert first.model_id == DEFAULT_EMBEDDING_MODEL
    assert first.dimensions == 1024
    assert first.cache_hits == 0
    assert first.cache_misses == 2
    assert first.vectors == [_vector("alpha"), _vector("beta")]
    assert len(first.vectors[0]) == 1024

    with _client(tmp_path, handler) as second_client:
        second = second_client.embed_texts(["beta", "gamma", "alpha"])
    assert len(calls) == 2
    assert json.loads(calls[1].content)["input"] == ["gamma"]
    assert second.cache_hits == 2
    assert second.cache_misses == 1
    assert second.vectors == [_vector("beta"), _vector("gamma"), _vector("alpha")]
    alpha_key = compute_embedding_cache_key("alpha", DEFAULT_EMBEDDING_MODEL, 1024)
    stored = _load_cache(tmp_path, "embedding", alpha_key)
    assert set(stored) == _RECORD_FIELDS
    assert stored["temperature"] == 0
    assert stored["payload"]["dimensions"] == 1024
    assert len(stored["payload"]["vector"]) == 1024
    assert SECRET not in json.dumps(stored)


def test_embed_texts_rejects_wrong_dimension(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = json.loads(request.content)
        assert body["dimensions"] == 1024
        return httpx.Response(
            200,
            json={"data": [{"index": 0, "embedding": [0.1] * 512}], "usage": {"total_tokens": 1}},
        )

    with (
        _client(tmp_path, handler) as client,
        pytest.raises(EmbeddingDimensionError) as caught,
    ):
        client.embed_texts(["alpha"])
    assert calls["n"] == 1
    assert SECRET not in str(caught.value)
    assert list(tmp_path.rglob("*.json")) == []


@pytest.mark.parametrize("shape", ["output", "results"])
def test_rerank_sorts_by_score_and_reuses_disk_cache(tmp_path: Path, shape: str) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        body = json.loads(request.content)
        assert body["model"] == DEFAULT_RERANK_MODEL
        assert body["input"] == {"query": "query", "documents": ["low-doc", "high-doc"]}
        assert body["parameters"]["top_n"] == 2
        assert body["parameters"]["return_documents"] is True
        assert str(request.url) == DEFAULT_RERANK_URL
        rows = [
            {"index": 0, "relevance_score": 0.15, "document": {"text": "low-doc"}},
            {"index": 1, "relevance_score": 0.91, "document": "high-doc"},
        ]
        if shape == "output":
            payload: dict[str, Any] = {"output": {"results": rows}, "usage": {"total_tokens": 4}}
        else:
            payload = {
                "results": [
                    {"index": 0, "relevance_score": 0.15, "document": "low-doc"},
                    {"index": 1, "relevance_score": 0.91, "document": "high-doc"},
                ],
                "usage": {"total_tokens": 4},
            }
        return httpx.Response(200, json=payload)

    with _client(tmp_path, handler) as client:
        ranked = client.rerank("query", ["low-doc", "high-doc"], top_n=2)
    assert len(calls) == 1
    assert ranked.from_cache is False
    assert ranked.model_id == DEFAULT_RERANK_MODEL
    assert [item.index for item in ranked.results] == [1, 0]
    assert [item.document for item in ranked.results] == ["high-doc", "low-doc"]
    assert ranked.results[0].relevance_score > ranked.results[1].relevance_score
    scores = [item.relevance_score for item in ranked.results]
    assert scores == sorted(scores, reverse=True)

    replay_calls = {"n": 0}

    def replay_handler(request: httpx.Request) -> httpx.Response:
        replay_calls["n"] += 1
        raise AssertionError("rerank replay must not call HTTP")

    with _client(tmp_path, replay_handler, api_key="") as replay:
        cached = replay.rerank("query", ["low-doc", "high-doc"], top_n=2)
    assert replay_calls["n"] == 0
    assert cached.from_cache is True
    assert [(item.index, item.relevance_score, item.document) for item in cached.results] == [
        (item.index, item.relevance_score, item.document) for item in ranked.results
    ]
    stored = _load_cache(tmp_path, "rerank", cached_key(ranked))
    assert set(stored) == _RECORD_FIELDS
    assert stored["temperature"] == 0
    assert SECRET not in json.dumps(stored)
    assert "Authorization" not in json.dumps(stored)


def cached_key(ranked: Any) -> str:
    return compute_rerank_cache_key(
        "query",
        ["low-doc", "high-doc"],
        ranked.model_id,
        2,
    )


def test_rerank_url_is_configurable(tmp_path: Path) -> None:
    custom = "https://dashscope.test/custom-rerank"
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "results": [{"index": 0, "relevance_score": 0.7, "document": "only"}],
            },
        )

    with _client(tmp_path, handler, rerank_url=custom) as client:
        ranked = client.rerank("q", ["only"])
    assert seen == [custom]
    assert ranked.results[0].document == "only"
    assert ranked.from_cache is False


def test_injected_http_client_stays_open(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return _chat_response(CHAT_CONTENT, usage={"total_tokens": 1})

    inner = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        with DashScopeClient(
            tmp_path,
            api_key=SECRET,
            base_url=BASE_URL,
            http_client=inner,
        ) as client:
            result = client.extract_structured(**EXTRACT)
        assert result.from_cache is False
        assert calls["n"] == 1
        assert inner.is_closed is False
        transport = httpx.MockTransport(handler)
        with pytest.raises(DashScopeConfigError):
            DashScopeClient(
                tmp_path,
                api_key=SECRET,
                transport=transport,
                http_client=inner,
            )
    finally:
        inner.close()


def test_temperature_wire_value_has_no_fraction(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raw = request.content.decode("utf-8")
        assert re.search(r'"temperature"\s*:\s*0(?![0-9.])', raw)
        return _chat_response(CHAT_CONTENT)

    with _client(tmp_path, handler) as client:
        result = client.extract_structured(**EXTRACT, temperature=0.0)
    assert result.from_cache is False
