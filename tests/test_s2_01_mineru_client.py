"""Offline MinerU v4 contract: batch upload, frozen cache, and schema lock."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest

from polymer_kb import clients as clients_pkg
from polymer_kb.clients import (
    MINERU_DEFAULT_BASE_URL,
    FrozenCorpusReparseError,
    MinerUClient,
    MinerUConfigError,
    MinerUExtractionError,
    MinerUHTTPError,
    fingerprint_cache_dirname,
)
from polymer_kb.domain.identity import ParserSchemaContractError

SECRET = "mineru-secret-KEY-9f3a"
BASE_URL = "https://mineru.test/api/v4"
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
PDF_SHA = hashlib.sha256(PDF).hexdigest()
CONTENT_LIST: list[dict[str, Any]] = [
    {
        "type": "text",
        "page_idx": 0,
        "text": "Zytel 70G33L tensile",
        "bbox": [10, 20, 30, 40],
    }
]


def _sha(seed: int) -> str:
    return f"{seed:064x}"


def _zip_bytes(files: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, blob in files.items():
            archive.writestr(name, blob)
    return buffer.getvalue()


def _result_zip(payload: Any | None = None) -> bytes:
    body = CONTENT_LIST if payload is None else payload
    return _zip_bytes({"content_list.json": json.dumps(body).encode("utf-8")})


def _client(cache_dir: Path, handler: Any, **kwargs: Any) -> MinerUClient:
    return MinerUClient(
        cache_dir,
        api_key=kwargs.pop("api_key", SECRET),
        base_url=kwargs.pop("base_url", BASE_URL),
        transport=httpx.MockTransport(handler),
        sleep_fn=kwargs.pop("sleep_fn", lambda _seconds: None),
        allowed_download_hosts=kwargs.pop(
            "allowed_download_hosts", ("cdn.test", "oss.test", "mineru.test", "upload.test")
        ),
        **kwargs,
    )


def _assert_no_secret(root: Path) -> None:
    for path in root.rglob("*"):
        if path.is_file():
            blob = path.read_bytes()
            assert SECRET.encode() not in blob
            assert b"Authorization" not in blob
            assert b"Bearer" not in blob


def _header_names(request: httpx.Request) -> set[str]:
    return {key.lower() for key in request.headers}


def test_public_surface_exports_mineru_contract() -> None:
    expected = {
        "MINERU_DEFAULT_BASE_URL",
        "FrozenCorpusReparseError",
        "MinerUClient",
        "MinerUConfigError",
        "MinerUContentBlock",
        "MinerUError",
        "MinerUExtractionError",
        "MinerUHTTPError",
        "MinerUMiddlePayload",
        "MinerUParseResult",
        "MinerUTimeoutError",
        "fingerprint_cache_dirname",
    }
    assert expected <= set(clients_pkg.__all__)
    assert MINERU_DEFAULT_BASE_URL == "https://mineru.net/api/v4"


def test_v4_flow_put_is_raw_and_second_call_hits_no_http(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []
    archive = _result_zip()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "POST" and request.url.path.endswith("/file-urls/batch"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "batch_id": "batch-1",
                        "file_urls": ["https://upload.test/object"],
                    },
                },
            )
        if request.method == "PUT":
            return httpx.Response(200)
        if request.method == "GET" and "extract-results/batch/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "data_id": PDF_SHA,
                                "file_name": "document.pdf",
                                "full_zip_url": "https://cdn.test/result.zip",
                                "state": "done",
                            }
                        ]
                    },
                },
            )
        if request.method == "GET" and request.url.host == "cdn.test":
            return httpx.Response(200, content=archive)
        raise AssertionError(f"unexpected {request.method} {request.url}")

    with _client(tmp_path, handler, max_polls=2) as client:
        assert SECRET not in repr(client)
        first = client.parse_pdf(PDF, model_version="vlm")
        sent = len(calls)
        second = client.parse_pdf(PDF, model_version="vlm")

    assert sent == 4
    assert len(calls) == sent
    assert [request.method for request in calls] == ["POST", "PUT", "GET", "GET"]
    assert calls[0].url.path.endswith("/file-urls/batch")
    assert calls[0].headers["authorization"] == f"Bearer {SECRET}"
    posted = json.loads(calls[0].content.decode("utf-8"))
    assert posted["files"] == [{"name": "document.pdf", "data_id": PDF_SHA}]
    assert "extract-results/batch/batch-1" in calls[2].url.path
    assert calls[1].url.host == "upload.test"
    assert calls[1].content == PDF
    assert "content-type" not in _header_names(calls[1])
    assert "authorization" not in _header_names(calls[1])
    assert "authorization" not in _header_names(calls[3])
    assert first.from_cache is False
    assert second.from_cache is True
    assert second.cache_dir == first.cache_dir
    assert ":" in first.parser_fingerprint
    assert ":" not in first.cache_dir.name
    assert first.cache_dir.name == fingerprint_cache_dirname(first.parser_fingerprint)
    assert first.cache_dir.name == first.parser_fingerprint.replace(":", "__")
    meta = json.loads((first.cache_dir / "cache_meta.json").read_text(encoding="utf-8"))
    assert meta["parser_fingerprint"] == first.parser_fingerprint
    assert meta["pdf_sha256"] == PDF_SHA
    assert first.payload[0]["text"] == "Zytel 70G33L tensile"
    _assert_no_secret(tmp_path)


def test_file_urls_must_be_an_array(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={"code": 0, "data": {"batch_id": "batch-1", "file_urls": "https://upload.test/x"}},
        )

    with (
        _client(tmp_path, handler) as client,
        pytest.raises(MinerUExtractionError, match="file_urls"),
    ):
        client.parse_pdf(PDF)
    assert len(calls) == 1
    assert calls[0].method == "POST"


def test_frozen_lock_blocks_cloud_before_any_http(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise AssertionError("frozen corpus must not call MinerU")

    lock = tmp_path / "corpus_manifest.lock.json"
    lock.write_text(json.dumps({"frozen": True, "documents": []}), encoding="utf-8")
    with (
        _client(tmp_path / "cache-a", handler, freeze_lock_path=lock) as client,
        pytest.raises(FrozenCorpusReparseError),
    ):
        client.parse_pdf(PDF)
    listed = tmp_path / "listed.lock.json"
    listed.write_text(
        json.dumps({"frozen": False, "documents": [{"sha256": PDF_SHA}]}),
        encoding="utf-8",
    )
    with (
        _client(tmp_path / "cache-b", handler, freeze_lock_path=listed) as client,
        pytest.raises(FrozenCorpusReparseError),
    ):
        client.parse_pdf(PDF)
    assert calls == []


def test_frozen_lock_matches_uppercase_sha256(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise AssertionError("uppercase sha in the lock must not call MinerU")

    listed = tmp_path / "listed.lock.json"
    listed.write_text(
        json.dumps({"frozen": False, "documents": [{"sha256": PDF_SHA.upper()}]}),
        encoding="utf-8",
    )
    assert PDF_SHA.upper() in listed.read_text(encoding="utf-8")
    assert PDF_SHA not in listed.read_text(encoding="utf-8")
    with (
        _client(tmp_path / "cache", handler, freeze_lock_path=listed) as client,
        pytest.raises(FrozenCorpusReparseError) as raised,
    ):
        client.parse_pdf(PDF)
    assert calls == []
    assert SECRET not in str(raised.value)


def test_download_zip_follows_redirect_without_authorization(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []
    archive = _result_zip()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "POST" and request.url.path.endswith("/file-urls/batch"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "batch_id": "batch-1",
                        "file_urls": ["https://upload.test/object"],
                    },
                },
            )
        if request.method == "PUT":
            return httpx.Response(200)
        if request.method == "GET" and "extract-results/batch/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "data_id": PDF_SHA,
                                "file_name": "document.pdf",
                                "full_zip_url": "https://cdn.test/result.zip",
                                "state": "done",
                            }
                        ]
                    },
                },
            )
        if request.method == "GET" and request.url.host == "cdn.test":
            assert "authorization" not in _header_names(request)
            return httpx.Response(302, headers={"Location": "https://oss.test/object.zip"})
        if request.method == "GET" and request.url.host == "oss.test":
            assert "authorization" not in _header_names(request)
            return httpx.Response(200, content=archive)
        raise AssertionError(f"unexpected {request.method} {request.url}")

    with _client(tmp_path, handler, max_polls=2) as client:
        result = client.parse_pdf(PDF, model_version="vlm")

    assert [request.method for request in calls] == ["POST", "PUT", "GET", "GET", "GET"]
    assert calls[3].url.host == "cdn.test"
    assert calls[4].url.host == "oss.test"
    assert "authorization" not in _header_names(calls[3])
    assert "authorization" not in _header_names(calls[4])
    assert calls[0].headers["authorization"] == f"Bearer {SECRET}"
    assert calls[2].headers["authorization"] == f"Bearer {SECRET}"
    assert result.payload[0]["text"] == "Zytel 70G33L tensile"
    _assert_no_secret(tmp_path)


def test_warm_cache_still_reads_when_the_corpus_is_frozen(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []
    archive = _result_zip()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "POST":
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"batch_id": "batch-1", "file_urls": ["https://upload.test/object"]},
                },
            )
        if request.method == "PUT":
            return httpx.Response(200)
        if "extract-results" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "state": "done",
                                "full_zip_url": "https://cdn.test/result.zip",
                                "data_id": PDF_SHA,
                                "file_name": "document.pdf",
                            }
                        ]
                    },
                },
            )
        return httpx.Response(200, content=archive)

    cache = tmp_path / "cache"
    with _client(cache, handler) as client:
        client.parse_pdf(PDF)
    sent = len(calls)
    lock = tmp_path / "corpus_manifest.lock.json"
    lock.write_text(json.dumps({"frozen": True}), encoding="utf-8")
    with _client(cache, handler, freeze_lock_path=lock) as client:
        cached = client.parse_pdf(PDF)
    assert cached.from_cache is True
    assert len(calls) == sent


def test_offline_packages_load_without_http(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise AssertionError("offline load must not call HTTP")

    json_path = tmp_path / "content_list.json"
    json_path.write_text(json.dumps(CONTENT_LIST), encoding="utf-8")
    folder = tmp_path / "pkg"
    folder.mkdir()
    (folder / "content_list.json").write_text(
        json.dumps([{"type": "text", "page_idx": 0, "text": "directory package"}]),
        encoding="utf-8",
    )
    (folder / "figure.png").write_bytes(b"\x89PNG\r\n")
    archive = tmp_path / "result.zip"
    archive.write_bytes(
        _zip_bytes(
            {
                "content_list.json": json.dumps(
                    [{"type": "text", "page_idx": 0, "text": "zip package"}]
                ).encode("utf-8")
            }
        )
    )
    with _client(tmp_path / "cache", handler, api_key=SECRET) as client:
        from_json = client.load_offline_package(
            json_path,
            pdf_sha256=_sha(1),
            model_version="mineru-v4-offline",
        )
        from_dir = client.load_offline_package(
            folder,
            pdf_sha256=_sha(2),
            model_version="mineru-v4-offline",
        )
        from_zip = client.load_offline_package(
            archive,
            pdf_sha256=_sha(3),
            model_version="mineru-v4-offline",
        )
    assert calls == []
    assert from_json.source == "offline"
    assert from_json.payload[0]["text"] == "Zytel 70G33L tensile"
    assert from_dir.payload[0]["text"] == "directory package"
    assert from_zip.payload[0]["text"] == "zip package"
    assert ":" not in from_json.cache_dir.name
    assert ":" in from_json.parser_fingerprint
    _assert_no_secret(tmp_path)


def test_schema_key_mutation_raises_contract_error(tmp_path: Path) -> None:
    mutated = tmp_path / "content_list.json"
    mutated.write_text(
        json.dumps([{"kind": "text", "page_idx": 0, "text": "renamed type key"}]),
        encoding="utf-8",
    )

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("schema rejection must not call HTTP")

    with (
        _client(tmp_path / "cache", handler, api_key=SECRET) as client,
        pytest.raises(ParserSchemaContractError, match="type"),
    ):
        client.load_offline_package(
            mutated,
            pdf_sha256=_sha(4),
            model_version="mineru-v4-offline",
        )
    _assert_no_secret(tmp_path)


def test_secret_is_redacted_from_http_errors(tmp_path: Path) -> None:
    def code_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 40001, "msg": f"rejected {SECRET}"})

    def status_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"Bearer {SECRET} is not valid")

    with _client(tmp_path / "code", code_handler) as client:
        assert SECRET not in repr(client)
        with pytest.raises(MinerUHTTPError) as raised:
            client.parse_pdf(PDF)
    assert SECRET not in str(raised.value)
    assert "Bearer" not in str(raised.value) or "[REDACTED]" in str(raised.value)

    with (
        _client(tmp_path / "status", status_handler) as client,
        pytest.raises(MinerUHTTPError) as raised,
    ):
        client.parse_pdf(PDF)
    message = str(raised.value)
    assert SECRET not in message
    assert "Bearer [REDACTED]" in message or SECRET not in message
    _assert_no_secret(tmp_path)


def test_offline_only_miss_does_not_open_a_socket(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("offline_only must not call HTTP")

    with (
        _client(tmp_path, handler, offline_only=True) as client,
        pytest.raises(MinerUConfigError),
    ):
        client.parse_pdf(PDF)
