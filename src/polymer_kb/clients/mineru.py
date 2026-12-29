"""MinerU v4 client: cloud contract, offline packages, and frozen cache.

PRD §4.1. A cache hit under ``parsed_cache_dir/{sha256}/`` returns without
HTTP. A miss consults ``corpus_manifest.lock.json`` before any socket: a
global ``frozen: true`` or a lock that contains that PDF sha256, ignoring hex
case, raises ``FrozenCorpusReparseError``. The upload PUT carries the raw PDF
bytes and no ``Content-Type`` or ``Authorization`` header.

``parser_fingerprint`` stays ``{model_version}:{schema_sig[:8]}``. Windows
directory names cannot contain ``:``, so the cache folder replaces that
colon with ``__``. ``cache_meta.json`` stores the original fingerprint.
The API key is never written to disk and is stripped from exception text.
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import os
import re
import shutil
import socket
import tempfile
import time
import zipfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Self
from urllib.parse import quote, urljoin, urlsplit
from uuid import uuid4

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from polymer_kb.contracts.egress import (
    ACTIVE_EGRESS_SCOPE,
    enforce_private_egress_policy,
    parse_allowlist_hosts,
)
from polymer_kb.domain.identity import (
    ParserSchemaContractError,
    assert_parser_schema_contract,
    compute_parser_fingerprint,
    compute_schema_signature,
)

MINERU_DEFAULT_BASE_URL = "https://mineru.net/api/v4"
MAX_ZIP_DOWNLOAD_BYTES = 200 * 1024 * 1024
_MAX_ZIP_FILES = 4000
_MAX_ZIP_BYTES = MAX_ZIP_DOWNLOAD_BYTES
_MAX_DOWNLOAD_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_DEFAULT_ALLOWED_DOWNLOAD_HOSTS: tuple[str, ...] = (
    "mineru.net",
    "aliyuncs.com",
    "openxlab.org.cn",
)
_BEARER_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SENSITIVE_KEYS = frozenset(
    {
        "api_key",
        "api-key",
        "apikey",
        "authorization",
        "mineru_api_key",
        "token",
        "x-api-key",
    }
)
_CONTENT_LIST_PATHS = ("type", "page_idx")
_MIDDLE_PATHS = (
    "pdf_info",
    "pdf_info.para_blocks",
    "pdf_info.para_blocks.type",
    "pdf_info.para_blocks.bbox",
)
_RETRYABLE_HTTP = frozenset({429, 500, 502, 503, 504})
_RETRY_AFTER_CAP_S = 10.0
_TRANSIENT_HTTPX = (
    httpx.TimeoutException,
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)


class MinerUError(RuntimeError):
    """Base failure for the MinerU client."""


class MinerUConfigError(MinerUError):
    """The client is missing configuration required for the requested call."""


class MinerUHTTPError(MinerUError):
    """MinerU or the upload host returned a non-success status.

    ``status_code`` is the HTTP status, or the API ``code`` when HTTP is 200
    and the business code is non-zero. The message never contains the API key.
    """

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        super().__init__(message)


class MinerUExtractionError(MinerUError):
    """The package or extract result could not be turned into a frozen cache."""


class MinerUTimeoutError(MinerUError):
    """Polling ``extract-results`` exceeded ``max_polls``."""


class FrozenCorpusReparseError(MinerUError):
    """The corpus lock forbids a cloud reparse of this PDF.

    Raised before any HTTP call when ``corpus_manifest.lock.json`` is
    ``frozen`` or contains the PDF sha256. Reading an existing local cache
    is still allowed.
    """


class MinerUContentBlock(BaseModel):
    """One ``content_list`` item. Extra MinerU keys are preserved on the model."""

    model_config = ConfigDict(extra="allow")

    type: str
    page_idx: int
    bbox: list[float] | None = None
    text: str | None = None
    text_level: int | None = None
    table_body: str | None = None
    table_caption: list[str] | str | None = None
    table_footnote: list[str] | str | None = None


class _MinerUSpan(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: str | None = None
    content: str | None = None
    bbox: list[float] | None = None
    html: str | None = None


class _MinerULine(BaseModel):
    model_config = ConfigDict(extra="allow")

    bbox: list[float] | None = None
    spans: list[_MinerUSpan] = Field(default_factory=list)


class _MinerUInnerBlock(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: str | None = None
    bbox: list[float] | None = None
    html: str | None = None
    lines: list[_MinerULine] = Field(default_factory=list)


class _MinerUParaBlock(BaseModel):
    model_config = ConfigDict(extra="allow")

    type: str
    bbox: list[float]
    lines: list[_MinerULine] = Field(default_factory=list)
    blocks: list[_MinerUInnerBlock] = Field(default_factory=list)


class _MinerUPageInfo(BaseModel):
    model_config = ConfigDict(extra="allow")

    para_blocks: list[_MinerUParaBlock]
    page_idx: int | None = None
    page_size: list[float] | None = None


class MinerUMiddlePayload(BaseModel):
    """``middle.json`` document. Leaf values may vary; required keys may not."""

    model_config = ConfigDict(extra="allow")

    pdf_info: list[_MinerUPageInfo]


@dataclass(frozen=True, slots=True)
class MinerUParseResult:
    """One frozen MinerU payload, either just written or read from disk."""

    pdf_sha256: str
    parser_fingerprint: str
    model_version: str
    schema_signature: str
    payload_kind: str
    payload: Any
    cache_dir: Path
    from_cache: bool
    source: str


def fingerprint_cache_dirname(parser_fingerprint: str) -> str:
    """Return the Windows-safe cache directory for a canonical fingerprint.

    The canonical form is ``{model_version}:{schema_sig[:8]}``. NTFS rejects
    ``:`` in a directory name, so each colon becomes ``__``. The original
    string is stored in ``cache_meta.json``.
    """

    if (
        not parser_fingerprint
        or ":" not in parser_fingerprint
        or "/" in parser_fingerprint
        or "\\" in parser_fingerprint
    ):
        raise MinerUExtractionError("parser fingerprint cannot name a cache directory")
    safe = parser_fingerprint.replace(":", "__")
    if ":" in safe or safe in {"", ".", ".."}:
        raise MinerUExtractionError("parser fingerprint cannot name a cache directory")
    return safe


def _response_excerpt(response: httpx.Response) -> str:
    """Return at most 300 characters of a response body without raising."""

    try:
        raw = response.content
    except httpx.ResponseNotRead:
        return ""
    charset = response.charset_encoding or "utf-8"
    try:
        return raw[:300].decode(charset, errors="replace")
    except (LookupError, UnicodeError):
        return raw[:300].decode("utf-8", errors="replace")


def _redact(text: str, secret: str) -> str:
    redacted = text
    if secret:
        redacted = redacted.replace(secret, "[REDACTED]")
        encoded = quote(secret, safe="")
        if encoded and encoded != secret:
            redacted = redacted.replace(encoded, "[REDACTED]")
    return _BEARER_RE.sub("Bearer [REDACTED]", redacted)


def _atomic_write_text(path: Path, text: str) -> None:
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
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _require_sha256(value: str) -> str:
    if not isinstance(value, str) or _SHA256_RE.fullmatch(value) is None:
        raise MinerUConfigError("pdf_sha256 must be 64 hexadecimal characters")
    return value.lower()


def _require_model_version(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise MinerUConfigError("model_version is required")
    text = value.strip()
    if "/" in text or "\\" in text or text in {".", ".."}:
        raise MinerUConfigError("model_version cannot contain a path separator")
    return text


def _manifest_blocks(path: Path | None, pdf_sha256: str) -> bool:
    if path is None or not path.is_file():
        return False
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        raise MinerUConfigError("corpus manifest lock could not be read") from None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        raise MinerUConfigError("corpus manifest lock is not valid JSON") from None
    if isinstance(data, dict) and data.get("frozen") is True:
        return True
    return pdf_sha256.lower() in text.lower()


def _safe_relative(name: str) -> Path:
    normalized = name.replace("\\", "/")
    pure = PurePosixPath(normalized)
    if (
        pure.is_absolute()
        or not pure.parts
        or any(part in {"", ".", ".."} or ":" in part for part in pure.parts)
    ):
        raise MinerUExtractionError("MinerU package entry escapes the cache directory")
    return Path(*pure.parts)


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    return (info.external_attr >> 16) & 0o170000 == 0o120000


def _zip_entries(blob: bytes) -> list[tuple[str, bytes]]:
    try:
        archive = zipfile.ZipFile(io.BytesIO(blob))
    except zipfile.BadZipFile:
        raise MinerUExtractionError("MinerU result is not a zip archive") from None
    entries: list[tuple[str, bytes]] = []
    total = 0
    with archive:
        infos = archive.infolist()
        if len(infos) > _MAX_ZIP_FILES:
            raise MinerUExtractionError("MinerU zip has too many entries")
        for info in infos:
            if _is_zip_symlink(info):
                raise MinerUExtractionError("MinerU zip entry is a symlink")
            if info.is_dir() or info.filename.endswith("/"):
                _safe_relative(info.filename.rstrip("/") or info.filename)
                continue
            _safe_relative(info.filename)
            total += info.file_size
            if total > _MAX_ZIP_BYTES:
                raise MinerUExtractionError("MinerU zip exceeds the size limit")
            entries.append((info.filename, archive.read(info)))
    if not entries:
        raise MinerUExtractionError("MinerU zip is empty")
    return entries


def _directory_entries(root: Path) -> list[tuple[str, bytes]]:
    entries: list[tuple[str, bytes]] = []
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise MinerUExtractionError("offline package contains a symlink")
        if not path.is_file():
            continue
        relative = path.relative_to(root)
        if any(part.startswith(".") or part in {"", ".."} for part in relative.parts):
            continue
        entries.append((relative.as_posix(), path.read_bytes()))
    if not entries:
        raise MinerUExtractionError("offline MinerU directory has no files")
    return entries


def _select_payload_name(names: list[str]) -> str:
    usable: list[str] = []
    for name in names:
        lowered = name.lower()
        base = PurePosixPath(lowered).name
        if "__macosx" in lowered or base.startswith("."):
            continue
        usable.append(name)

    def _rank(name: str) -> tuple[int, int, str]:
        base = PurePosixPath(name).name.lower()
        exact = 0 if base == "content_list.json" else 1
        return (exact, len(name), name)

    content = [
        name
        for name in usable
        if PurePosixPath(name).name.lower().endswith("content_list.json")
    ]
    if content:
        content.sort(key=_rank)
        return content[0]
    middle = [
        name for name in usable if PurePosixPath(name).name.lower() == "middle.json"
    ]
    if middle:
        middle.sort(key=lambda name: (len(name), name))
        return middle[0]
    raise MinerUExtractionError("MinerU package has no content_list.json or middle.json")


def _load_json_bytes(blob: bytes) -> Any:
    try:
        return json.loads(blob.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise MinerUExtractionError("MinerU payload is not UTF-8 JSON") from None


def _detect_kind(payload: Any) -> str:
    if isinstance(payload, list):
        return "content_list"
    if isinstance(payload, dict) and isinstance(payload.get("content_list"), list):
        return "content_list"
    if isinstance(payload, dict) and "pdf_info" in payload:
        return "middle"
    raise MinerUExtractionError("MinerU payload is not content_list or middle.json")


def _content_items(payload: Any) -> list[Any]:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict) and isinstance(payload.get("content_list"), list):
        return payload["content_list"]
    return []


def _assert_content_list(payload: Any) -> None:
    items = _content_items(payload)
    if isinstance(payload, dict):
        assert_parser_schema_contract(payload, ["content_list"])
    if not items:
        return
    paths = (
        ["content_list.type", "content_list.page_idx"]
        if isinstance(payload, dict)
        else list(_CONTENT_LIST_PATHS)
    )
    assert_parser_schema_contract(payload, paths)
    missing: list[str] = []
    for index, item in enumerate(items):
        prefix = f"[{index}]"
        if not isinstance(item, dict):
            missing.append(f"{prefix}.type")
            continue
        if "type" not in item:
            missing.append(f"{prefix}.type")
        if "page_idx" not in item:
            missing.append(f"{prefix}.page_idx")
    if missing:
        joined = ", ".join(missing)
        raise ParserSchemaContractError(
            f"parser schema contract failed; missing keys: {joined}"
        )


def _assert_middle(payload: dict[str, Any]) -> None:
    assert_parser_schema_contract(payload, ["pdf_info", "pdf_info.para_blocks"])
    pages = payload.get("pdf_info")
    missing: list[str] = []
    if not isinstance(pages, list):
        raise ParserSchemaContractError(
            "parser schema contract failed; missing keys: pdf_info"
        )
    has_block = False
    for page_index, page in enumerate(pages):
        if not isinstance(page, dict) or not isinstance(page.get("para_blocks"), list):
            missing.append(f"pdf_info[{page_index}].para_blocks")
            continue
        for block_index, block in enumerate(page["para_blocks"]):
            has_block = True
            prefix = f"pdf_info[{page_index}].para_blocks[{block_index}]"
            if not isinstance(block, dict) or "type" not in block:
                missing.append(f"{prefix}.type")
            if not isinstance(block, dict) or "bbox" not in block:
                missing.append(f"{prefix}.bbox")
    if has_block:
        assert_parser_schema_contract(payload, list(_MIDDLE_PATHS))
    if missing:
        joined = ", ".join(missing)
        raise ParserSchemaContractError(
            f"parser schema contract failed; missing keys: {joined}"
        )


def _validate_payload(payload: Any) -> str:
    """Run the schema-key contract, then Pydantic. Key renames fail the contract."""

    kind = _detect_kind(payload)
    if kind == "content_list":
        _assert_content_list(payload)
        try:
            for item in _content_items(payload):
                MinerUContentBlock.model_validate(item)
        except ValidationError:
            raise MinerUExtractionError(
                "MinerU content_list failed schema validation"
            ) from None
        return kind
    if not isinstance(payload, dict):
        raise MinerUExtractionError("MinerU middle payload must be an object")
    _assert_middle(payload)
    try:
        MinerUMiddlePayload.model_validate(payload)
    except ValidationError:
        raise MinerUExtractionError("MinerU middle.json failed schema validation") from None
    return kind


def _result_items(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = data.get("extract_result")
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        for key in ("files", "results"):
            alt = data.get(key)
            if isinstance(alt, list):
                raw = alt
                break
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _select_item(
    items: list[dict[str, Any]],
    *,
    data_id: str,
    file_name: str,
) -> dict[str, Any]:
    for item in items:
        if item.get("data_id") == data_id:
            return item
    for item in items:
        if item.get("file_name") == file_name:
            return item
    if len(items) == 1:
        return items[0]
    raise MinerUExtractionError("MinerU batch result has no matching file")


_HEX_LABEL_RE = re.compile(r"^0x[0-9a-f]+$")
_DIGIT_LABEL_RE = re.compile(r"^[0-9]+$")
_FAKE_IP_BENCHMARK_NET = ipaddress.ip_network("198.18.0.0/15")


def _is_obfuscated_ipv4_literal(host: str) -> bool:
    labels = host.split(".")
    if not labels:
        return False
    last = labels[-1]
    if _DIGIT_LABEL_RE.fullmatch(last) or _HEX_LABEL_RE.fullmatch(last):
        return True
    return not any("a" <= ch <= "z" for ch in last)
_DISALLOWED_IPV4_NETS: tuple[ipaddress.IPv4Network, ...] = (
    ipaddress.IPv4Network("100.64.0.0/10"),  # RFC 6598 shared address space (CGNAT)
)
_DISALLOWED_IPV6_NETS: tuple[ipaddress.IPv6Network, ...] = (
    ipaddress.IPv6Network("::/96"),          # IPv4-compatible (deprecated)
    ipaddress.IPv6Network("64:ff9b::/96"),   # NAT64 well-known prefix
    ipaddress.IPv6Network("64:ff9b:1::/48"), # NAT64 local-use prefix
    ipaddress.IPv6Network("2002::/16"),      # 6to4
    ipaddress.IPv6Network("2001::/32"),      # Teredo
)


def _is_disallowed_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return _is_disallowed_ip(addr.ipv4_mapped)
        if addr.sixtofour is not None and _is_disallowed_ip(addr.sixtofour):
            return True
        if addr.teredo is not None:
            server_ip, client_ip = addr.teredo
            if _is_disallowed_ip(server_ip) or _is_disallowed_ip(client_ip):
                return True
        if any(addr in net for net in _DISALLOWED_IPV6_NETS):
            return True
    elif any(addr in net for net in _DISALLOWED_IPV4_NETS):
        return True
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _normalize_allowed_hosts(hosts: Sequence[str]) -> tuple[str, ...]:
    normalized: list[str] = []
    seen: set[str] = set()
    for entry in hosts:
        cleaned = str(entry).strip().lower().lstrip(".").rstrip(".")
        if not cleaned or any(ch.isspace() or ch in {"/", "\\", "@"} or ord(ch) < 32 for ch in cleaned):
            raise MinerUConfigError(f"invalid allowed download host: {entry!r}")
        if cleaned not in seen:
            seen.add(cleaned)
            normalized.append(cleaned)
    return tuple(normalized)


def _host_matches_allowlist(host: str, allowlist: tuple[str, ...]) -> bool:
    normalized = host.strip().lower().rstrip(".")
    if not normalized:
        return False
    for suffix in allowlist:
        if normalized == suffix or normalized.endswith(f".{suffix}"):
            return True
    return False


def _read_payload_file(cache_dir: Path, meta: Mapping[str, Any]) -> Any:
    relative = meta.get("payload_file")
    if not isinstance(relative, str) or not relative:
        raise MinerUExtractionError("frozen cache is missing payload_file")
    path = (cache_dir / _safe_relative(relative)).resolve()
    root = cache_dir.resolve()
    if root != path and root not in path.parents:
        raise MinerUExtractionError("frozen cache payload path escapes the cache")
    if not path.is_file():
        raise MinerUExtractionError("frozen cache payload file is missing")
    return _load_json_bytes(path.read_bytes())


class MinerUClient:
    """Synchronous MinerU v4 client with a frozen on-disk parse cache.

    Pass ``transport`` or ``http_client`` in tests. The owned client is closed
    by :meth:`close` and by the context manager. ``offline_only`` serves a
    warm cache and raises :class:`MinerUConfigError` on a miss without HTTP.
    ``sleep_fn`` replaces ``time.sleep`` between extract polls.
    """

    def __init__(
        self,
        parsed_cache_dir: str | os.PathLike[str],
        *,
        api_key: str | None = None,
        base_url: str = MINERU_DEFAULT_BASE_URL,
        freeze_lock_path: str | os.PathLike[str] | None = None,
        offline_only: bool = False,
        transport: httpx.BaseTransport | None = None,
        http_client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        timeout: float = 120.0,
        max_polls: int = 90,
        poll_interval_s: float = 3.0,
        max_retries: int = 3,
        retry_backoff_s: float = 1.0,
        trust_env: bool = True,
        allowed_download_hosts: Sequence[str] | None = None,
        dns_resolver: Callable[[str, int], Sequence[tuple[Any, ...]]] | None = None,
        allow_insecure_download_urls: bool = False,
        allow_fake_ip_proxy: bool = False,
        private_egress_policy: str | None = None,
        private_egress_allowlist_hosts: Sequence[str] | str = (),
        deployment_profile: str | None = None,
        scope_tag: str | None = None,
    ) -> None:
        if http_client is not None and transport is not None:
            raise MinerUConfigError("pass only one of http_client or transport")
        if not str(base_url).strip():
            raise MinerUConfigError("mineru base_url is required")
        if max_polls < 1:
            raise MinerUConfigError("max_polls must be at least 1")
        if poll_interval_s < 0:
            raise MinerUConfigError("poll_interval_s cannot be negative")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise MinerUConfigError("max_retries must be an integer >= 0")
        if (
            isinstance(retry_backoff_s, bool)
            or not isinstance(retry_backoff_s, (int, float))
            or retry_backoff_s < 0
        ):
            raise MinerUConfigError("retry_backoff_s must be a number >= 0")
        if not isinstance(allow_fake_ip_proxy, bool):
            raise MinerUConfigError("allow_fake_ip_proxy must be a boolean")
        if scope_tag is not None and not isinstance(scope_tag, str):
            raise TypeError("scope_tag must be a string or None")
        self._cache_dir = Path(parsed_cache_dir)
        self._scope_tag = (
            scope_tag.strip() if isinstance(scope_tag, str) and scope_tag.strip() else None
        )
        self._private_egress_policy = private_egress_policy
        self._private_egress_allowlist_hosts = parse_allowlist_hosts(
            private_egress_allowlist_hosts
        )
        self._deployment_profile = deployment_profile
        self._api_key = (api_key or "").strip()
        self._base_url = str(base_url).rstrip("/")
        self._freeze_lock_path = (
            None if freeze_lock_path is None else Path(freeze_lock_path)
        )
        self._offline_only = offline_only
        self._sleep = sleep_fn or time.sleep
        self._max_polls = max_polls
        self._poll_interval_s = poll_interval_s
        self._max_retries = max_retries
        self._retry_backoff_s = float(retry_backoff_s)
        self._trust_env = trust_env
        self._owns_client = http_client is None
        if http_client is None:
            self._client = httpx.Client(
                transport=transport,
                timeout=timeout,
                trust_env=trust_env,
            )
            self._uses_mock_transport = isinstance(transport, httpx.MockTransport)
        else:
            self._client = http_client
            self._uses_mock_transport = isinstance(
                getattr(http_client, "_transport", None), httpx.MockTransport
            )
        if allowed_download_hosts is None:
            base_host = urlsplit(self._base_url).hostname or ""
            defaults = list(_DEFAULT_ALLOWED_DOWNLOAD_HOSTS)
            if base_host:
                defaults.append(base_host)
            self._allowed_download_hosts = _normalize_allowed_hosts(defaults)
        else:
            self._allowed_download_hosts = _normalize_allowed_hosts(allowed_download_hosts)
        self._dns_resolver = dns_resolver
        self._allow_insecure_download_urls = bool(allow_insecure_download_urls)
        self._allow_fake_ip_proxy = allow_fake_ip_proxy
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
            "MinerUClient("
            f"base_url={self._base_url!r}, "
            f"parsed_cache_dir={str(self._cache_dir)!r}, "
            f"offline_only={self._offline_only!r})"
        )

    @property
    def scope_tag(self) -> str | None:
        """Read-only optional egress scope tag."""

        return self._scope_tag

    def _resolve_scope_tag(self, scope_tag: str | None) -> str | None:
        if scope_tag is not None and not isinstance(scope_tag, str):
            raise TypeError("scope_tag must be a string or None")
        explicit = scope_tag.strip() if isinstance(scope_tag, str) and scope_tag.strip() else None
        if explicit is not None:
            return explicit
        active_raw = ACTIVE_EGRESS_SCOPE.get()
        active = (
            active_raw.strip()
            if isinstance(active_raw, str) and active_raw.strip()
            else active_raw
        )
        if self._scope_tag is not None:
            # Never allow a static "public" client to downgrade a non-public active context.
            if self._scope_tag == "public" and active is not None and active != "public":
                return active
            return self._scope_tag
        return active

    def _enforce_egress(self, url: str, *, scope_tag: str | None = None) -> None:
        effective_scope = self._resolve_scope_tag(scope_tag)
        policy = self._private_egress_policy
        allowlist = self._private_egress_allowlist_hosts
        profile = self._deployment_profile
        if policy is None or profile is None:
            try:
                from polymer_kb.config import get_settings

                settings = get_settings()
                if profile is None:
                    profile = str(
                        getattr(settings, "gateway_deployment_profile", "local_dev")
                        or "local_dev"
                    )
                if policy is None:
                    policy = getattr(settings, "gateway_private_egress_policy", None)
                    if not allowlist:
                        allowlist = parse_allowlist_hosts(
                            getattr(settings, "private_egress_allowlist_hosts_tuple", ())
                        )
            except Exception:  # noqa: BLE001 - fail closed when settings unavailable
                if policy is None:
                    policy = "block"
                    allowlist = ()
                if profile is None:
                    profile = "production"
        enforce_private_egress_policy(
            url,
            scope_tag=effective_scope,
            policy=policy,
            allowlist_hosts=allowlist,
            provider_name="mineru",
            deployment_profile=profile or "production",
        )

    def parse_pdf(
        self,
        pdf_bytes: bytes,
        *,
        file_name: str = "document.pdf",
        data_id: str | None = None,
        model_version: str = "vlm",
        extra_body: Mapping[str, Any] | None = None,
        scope_tag: str | None = None,
    ) -> MinerUParseResult:
        """Parse PDF bytes via the frozen cache or the MinerU v4 cloud API.

        Cache lookup happens first and performs no HTTP. A miss then checks
        the corpus lock and ``offline_only`` before ``POST /file-urls/batch``.
        """

        self._ensure_open()
        payload = _as_pdf_bytes(pdf_bytes)
        sha = hashlib.sha256(payload).hexdigest()
        version = _require_model_version(model_version)
        cached = self._load_cached(sha, version)
        if cached is not None:
            return cached
        self._ensure_cloud_allowed(sha)
        effective_scope = self._resolve_scope_tag(scope_tag)
        self._enforce_egress(self._url("file-urls/batch"), scope_tag=effective_scope)
        return self._parse_cloud(
            payload,
            sha=sha,
            file_name=_pdf_name(file_name),
            data_id=sha if data_id is None else str(data_id),
            model_version=version,
            extra_body=extra_body,
            scope_tag=effective_scope,
        )

    def load_offline_package(
        self,
        source_path: str | os.PathLike[str],
        *,
        pdf_sha256: str,
        model_version: str = "mineru-v4-offline",
    ) -> MinerUParseResult:
        """Freeze a local MinerU zip, directory, or ``content_list``/``middle`` JSON.

        This path never opens a socket. An existing cache directory for the
        same fingerprint is returned as-is.
        """

        self._ensure_open()
        sha = _require_sha256(pdf_sha256)
        version = _require_model_version(model_version)
        path = Path(source_path)
        if path.is_file() and path.suffix.lower() == ".zip":
            entries = _zip_entries(path.read_bytes())
        elif path.is_file() and path.suffix.lower() == ".json":
            entries = [(path.name, path.read_bytes())]
        elif path.is_dir():
            entries = _directory_entries(path)
        else:
            raise MinerUExtractionError(
                "offline MinerU package must be a zip, JSON file, or directory"
            )
        return self._ingest_entries(entries, sha, version, "offline")

    def _ensure_open(self) -> None:
        if self._closed:
            raise MinerUError("MinerU client is closed")

    def _ensure_cloud_allowed(self, pdf_sha256: str) -> None:
        if _manifest_blocks(self._freeze_lock_path, pdf_sha256):
            raise FrozenCorpusReparseError(
                f"corpus manifest lock forbids a MinerU cloud parse for {pdf_sha256}"
            )
        if self._offline_only:
            raise MinerUConfigError(
                "offline_only is set and this PDF has no frozen MinerU cache"
            )
        if not self._api_key:
            raise MinerUConfigError("mineru_api_key is required for a cloud parse")

    def _parse_cloud(
        self,
        pdf_bytes: bytes,
        *,
        sha: str,
        file_name: str,
        data_id: str,
        model_version: str,
        extra_body: Mapping[str, Any] | None,
        scope_tag: str | None = None,
    ) -> MinerUParseResult:
        batch_id, upload_url = self._request_upload_url(
            file_name=file_name,
            data_id=data_id,
            model_version=model_version,
            extra_body=extra_body,
            scope_tag=scope_tag,
        )
        self._upload_pdf(upload_url, pdf_bytes, scope_tag=scope_tag)
        zip_url = self._poll_zip_url(
            batch_id,
            data_id=data_id,
            file_name=file_name,
            scope_tag=scope_tag,
        )
        return self._ingest_entries(
            _zip_entries(self._download_zip(zip_url, scope_tag=scope_tag)),
            sha,
            model_version,
            "cloud",
        )

    def _request_upload_url(
        self,
        *,
        file_name: str,
        data_id: str,
        model_version: str,
        extra_body: Mapping[str, Any] | None,
        scope_tag: str | None = None,
    ) -> tuple[str, str]:
        body: dict[str, Any] = {}
        if extra_body:
            for key, value in extra_body.items():
                if str(key).lower() in _SENSITIVE_KEYS:
                    continue
                body[str(key)] = value
        body.setdefault("enable_table", True)
        body.setdefault("enable_formula", True)
        body["files"] = [{"name": file_name, "data_id": data_id}]
        body["model_version"] = model_version
        response = self._api(
            "POST",
            self._url("file-urls/batch"),
            scope_tag=scope_tag,
            json=body,
        )
        payload = self._json_object(response)
        data = payload.get("data")
        if not isinstance(data, dict):
            raise MinerUExtractionError("MinerU file-urls response is missing data")
        batch_id = data.get("batch_id")
        file_urls = data.get("file_urls")
        if not isinstance(batch_id, str) or not batch_id:
            raise MinerUExtractionError("MinerU file-urls response is missing batch_id")
        if (
            not isinstance(file_urls, list)
            or not file_urls
            or not isinstance(file_urls[0], str)
            or not file_urls[0]
        ):
            raise MinerUExtractionError("MinerU file_urls must be a non-empty array of URLs")
        return batch_id, file_urls[0]

    def _upload_pdf(
        self,
        upload_url: str,
        pdf_bytes: bytes,
        *,
        scope_tag: str | None = None,
    ) -> None:
        """PUT the PDF bytes with SSRF validation, no Content-Type, and no Authorization."""

        self._enforce_egress(upload_url, scope_tag=scope_tag)
        safe_url = self._validate_download_url(upload_url)
        self._enforce_egress(safe_url, scope_tag=scope_tag)

        def build() -> httpx.Request:
            request = self._client.build_request("PUT", safe_url, content=pdf_bytes)
            for banned in ("content-type", "authorization"):
                if banned in request.headers:
                    del request.headers[banned]
            return request

        response = self._send_with_retry(build, follow_redirects=False)
        if response.status_code >= 400:
            raise MinerUHTTPError(
                response.status_code,
                f"MinerU upload failed with HTTP {response.status_code}",
            )

    def _poll_zip_url(
        self,
        batch_id: str,
        *,
        data_id: str,
        file_name: str,
        scope_tag: str | None = None,
    ) -> str:
        url = self._url(f"extract-results/batch/{quote(batch_id, safe='')}")
        for attempt in range(self._max_polls):
            if attempt:
                self._sleep(self._poll_interval_s)
            payload = self._json_object(self._api("GET", url, scope_tag=scope_tag))
            data = payload.get("data")
            if not isinstance(data, dict):
                raise MinerUExtractionError("MinerU batch result is missing data")
            items = _result_items(data)
            if not items:
                continue
            item = _select_item(items, data_id=data_id, file_name=file_name)
            state = str(item.get("state") or "")
            if state == "done":
                zip_url = item.get("full_zip_url")
                if not isinstance(zip_url, str) or not zip_url:
                    raise MinerUExtractionError("MinerU result is missing full_zip_url")
                return zip_url
            if state == "failed":
                err = item.get("err_msg") or "MinerU extraction failed"
                raise MinerUExtractionError(_redact(str(err), self._api_key))
        raise MinerUTimeoutError(
            f"MinerU batch {batch_id} was not done after {self._max_polls} polls"
        )

    def _validate_download_url(self, url: str) -> str:
        """Validate a MinerU result download URL against SSRF and host-allowlist rules.

        Note: because synchronous ``httpx`` performs its own socket resolution
        after this check, a tiny DNS-rebinding window remains against a hostile
        authoritative DNS server for an allowlisted host.
        """

        if not isinstance(url, str) or not url:
            raise MinerUExtractionError("MinerU download URL must be a non-empty string")
        if "\\" in url or any(ord(ch) < 32 or ord(ch) == 127 or ch.isspace() for ch in url):
            raise MinerUExtractionError("MinerU download URL contains invalid characters")
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        allowed_schemes = {"https", "http"} if self._allow_insecure_download_urls else {"https"}
        if scheme not in allowed_schemes:
            raise MinerUExtractionError(f"MinerU download URL scheme is not allowed: {scheme!r}")
        if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
            raise MinerUExtractionError("MinerU download URL must not contain userinfo")
        raw_host = parsed.hostname
        if not raw_host:
            raise MinerUExtractionError("MinerU download URL is missing a hostname")
        host = raw_host.strip().lower().rstrip(".")
        if not host:
            raise MinerUExtractionError("MinerU download URL is missing a hostname")

        ip_literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
        try:
            ip_literal = ipaddress.ip_address(host)
        except ValueError:
            ip_literal = None
        if ip_literal is not None and _is_disallowed_ip(ip_literal):
            raise MinerUExtractionError("MinerU download URL points to a disallowed IP address")
        if ip_literal is None and _is_obfuscated_ipv4_literal(host):
            raise MinerUExtractionError("MinerU download URL points to a disallowed IP address")

        if not _host_matches_allowlist(host, self._allowed_download_hosts):
            raise MinerUExtractionError(f"MinerU download host is not allowed: {host}")

        should_resolve = self._dns_resolver is not None or not self._uses_mock_transport
        if should_resolve and ip_literal is None:
            resolver = self._dns_resolver or socket.getaddrinfo
            port = parsed.port or (443 if scheme == "https" else 80)
            try:
                infos = resolver(host, port)
            except OSError:
                raise MinerUExtractionError(
                    f"MinerU download host could not be resolved: {host}"
                ) from None
            if not infos:
                raise MinerUExtractionError(
                    f"MinerU download host resolved to no addresses: {host}"
                )
            for info in infos:
                sockaddr = info[4]
                if not sockaddr:
                    continue
                ip_str = str(sockaddr[0]).split("%", 1)[0]
                try:
                    resolved_ip = ipaddress.ip_address(ip_str)
                except ValueError:
                    raise MinerUExtractionError(
                        f"MinerU download host returned invalid IP: {ip_str!r}"
                    ) from None
                if _is_disallowed_ip(resolved_ip):
                    allow_fake_ip = (
                        self._allow_fake_ip_proxy is True
                        and scheme == "https"
                        and ip_literal is None
                        and isinstance(resolved_ip, ipaddress.IPv4Address)
                        and resolved_ip in _FAKE_IP_BENCHMARK_NET
                    )
                    if not allow_fake_ip:
                        raise MinerUExtractionError(
                            "MinerU download URL resolves to a disallowed IP address"
                        )
        return url

    def _download_zip(self, zip_url: str, *, scope_tag: str | None = None) -> bytes:
        """Stream-download the result zip with SSRF validation on every redirect hop."""

        if self._offline_only:
            raise MinerUConfigError(
                "offline_only is set and this PDF has no frozen MinerU cache"
            )
        self._enforce_egress(zip_url, scope_tag=scope_tag)
        current_url = self._validate_download_url(zip_url)
        for hop in range(_MAX_DOWNLOAD_REDIRECTS + 1):
            self._enforce_egress(current_url, scope_tag=scope_tag)
            attempt = 0
            while True:
                request = self._client.build_request("GET", current_url)
                if "authorization" in request.headers:
                    del request.headers["authorization"]
                try:
                    response = self._client.send(
                        request,
                        stream=True,
                        follow_redirects=False,
                    )
                    try:
                        if (
                            response.status_code in _RETRYABLE_HTTP
                            and attempt < self._max_retries
                        ):
                            delay = self._retry_delay(attempt, response)
                            self._sleep(delay)
                            attempt += 1
                            continue
                        if response.status_code in _REDIRECT_STATUSES:
                            location = response.headers.get("Location")
                            if not location:
                                raise MinerUExtractionError(
                                    "MinerU download redirect is missing Location header"
                                )
                            if hop >= _MAX_DOWNLOAD_REDIRECTS:
                                raise MinerUExtractionError(
                                    "MinerU download exceeded maximum redirects"
                                )
                            next_url = urljoin(current_url, location.strip())
                            current_url = self._validate_download_url(next_url)
                            break
                        if response.status_code >= 400:
                            raise MinerUHTTPError(
                                response.status_code,
                                f"MinerU result download failed with HTTP {response.status_code}",
                            )
                        raw_len = response.headers.get("Content-Length")
                        if raw_len is not None:
                            try:
                                declared_len = int(raw_len.strip())
                            except ValueError:
                                declared_len = -1
                            if declared_len > MAX_ZIP_DOWNLOAD_BYTES:
                                raise MinerUExtractionError(
                                    "MinerU result zip exceeds the 200 MiB size limit"
                                )
                        buf = bytearray()
                        for chunk in response.iter_bytes():
                            if len(buf) + len(chunk) > MAX_ZIP_DOWNLOAD_BYTES:
                                raise MinerUExtractionError(
                                    "MinerU result zip exceeds the 200 MiB size limit"
                                )
                            buf.extend(chunk)
                        blob = bytes(buf)
                        if not blob.startswith(b"PK"):
                            raise MinerUExtractionError("MinerU result is not a zip archive")
                        return blob
                    finally:
                        response.close()
                except _TRANSIENT_HTTPX:
                    if attempt >= self._max_retries:
                        raise
                    self._sleep(self._retry_backoff_s * (2 ** attempt))
                    attempt += 1
                    continue
        raise MinerUExtractionError("MinerU download exceeded maximum redirects")

    def _api(
        self,
        method: str,
        url: str,
        *,
        scope_tag: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        self._enforce_egress(url, scope_tag=scope_tag)
        headers = dict(kwargs.pop("headers", {}) or {})
        headers["Authorization"] = f"Bearer {self._api_key}"
        payload = kwargs

        def build() -> httpx.Request:
            return self._client.build_request(method, url, headers=dict(headers), **payload)

        return self._send_with_retry(build, follow_redirects=False)

    def _send_with_retry(
        self,
        build_request: Callable[[], httpx.Request],
        *,
        follow_redirects: bool,
    ) -> httpx.Response:
        """Retry 429/5xx and transient transport errors. Other 4xx are final."""

        if self._offline_only:
            raise MinerUConfigError(
                "offline_only is set and this PDF has no frozen MinerU cache"
            )
        attempt = 0
        while True:
            request = build_request()
            try:
                response = self._client.send(request, follow_redirects=follow_redirects)
            except _TRANSIENT_HTTPX:
                if attempt >= self._max_retries:
                    raise
                self._sleep(self._retry_backoff_s * (2 ** attempt))
                attempt += 1
                continue
            if response.status_code in _RETRYABLE_HTTP and attempt < self._max_retries:
                self._sleep(self._retry_delay(attempt, response))
                attempt += 1
                continue
            return response

    def _retry_delay(self, attempt: int, response: httpx.Response) -> float:
        raw = response.headers.get("Retry-After")
        if raw is not None:
            try:
                parsed = float(str(raw).strip())
            except ValueError:
                parsed = -1.0
            if parsed >= 0:
                return min(parsed, _RETRY_AFTER_CAP_S)
        return self._retry_backoff_s * (2 ** attempt)

    def _json_object(self, response: httpx.Response) -> dict[str, Any]:
        if response.status_code >= 400:
            raise self._http_error(response)
        try:
            body = response.json()
        except json.JSONDecodeError:
            raise MinerUExtractionError("MinerU response is not JSON") from None
        if isinstance(body, dict) and "code" in body and body["code"] not in (0, "0"):
            code = body["code"]
            status = (
                code
                if isinstance(code, int) and not isinstance(code, bool)
                else response.status_code
            )
            message = _redact(str(body.get("msg") or "MinerU request failed"), self._api_key)
            raise MinerUHTTPError(int(status), message)
        if not isinstance(body, dict):
            raise MinerUExtractionError("MinerU response is not a JSON object")
        return body

    def _http_error(self, response: httpx.Response) -> MinerUHTTPError:
        detail = _redact(_response_excerpt(response), self._api_key)
        message = f"MinerU HTTP {response.status_code}"
        if detail:
            message = f"{message}: {detail}"
        return MinerUHTTPError(response.status_code, message)

    def _url(self, path: str) -> str:
        return f"{self._base_url}/{path.lstrip('/')}"

    def _load_cached(self, sha: str, model_version: str) -> MinerUParseResult | None:
        root = self._cache_dir / sha
        if not root.is_dir():
            return None
        found: list[MinerUParseResult] = []
        for child in sorted(path for path in root.iterdir() if path.is_dir()):
            if child.name.startswith("."):
                continue
            meta_path = child / "cache_meta.json"
            if not meta_path.is_file():
                continue
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                raise MinerUExtractionError("frozen cache_meta.json is not valid JSON") from None
            if not isinstance(meta, dict):
                continue
            if meta.get("model_version") != model_version or meta.get("pdf_sha256") != sha:
                continue
            loaded = self._read_cached_dir(child, sha, model_version)
            if loaded is not None:
                found.append(loaded)
        if not found:
            return None
        return found[-1]

    def _read_cached_dir(
        self,
        directory: Path,
        sha: str,
        model_version: str,
    ) -> MinerUParseResult | None:
        meta_path = directory / "cache_meta.json"
        if not meta_path.is_file():
            return None
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            raise MinerUExtractionError("frozen cache_meta.json is not valid JSON") from None
        if not isinstance(meta, dict):
            raise MinerUExtractionError("frozen cache_meta.json is not an object")
        if meta.get("pdf_sha256") != sha or meta.get("model_version") != model_version:
            return None
        fingerprint = meta.get("parser_fingerprint")
        if not isinstance(fingerprint, str) or ":" not in fingerprint:
            raise MinerUExtractionError("frozen cache is missing parser_fingerprint")
        if fingerprint_cache_dirname(fingerprint) != directory.name or ":" in directory.name:
            raise MinerUExtractionError(
                "frozen cache directory does not match parser_fingerprint"
            )
        payload = _read_payload_file(directory, meta)
        kind = _validate_payload(payload)
        recomputed = compute_parser_fingerprint(model_version, payload)
        if recomputed != fingerprint:
            raise MinerUExtractionError("frozen cache fingerprint does not match the payload")
        return MinerUParseResult(
            pdf_sha256=sha,
            parser_fingerprint=fingerprint,
            model_version=model_version,
            schema_signature=compute_schema_signature(payload),
            payload_kind=kind,
            payload=payload,
            cache_dir=directory,
            from_cache=True,
            source=str(meta.get("source") or "cloud"),
        )

    def _ingest_entries(
        self,
        entries: list[tuple[str, bytes]],
        sha: str,
        model_version: str,
        source: str,
    ) -> MinerUParseResult:
        payload_name = _select_payload_name([name for name, _blob in entries])
        payload_bytes = next(blob for name, blob in entries if name == payload_name)
        payload = _load_json_bytes(payload_bytes)
        kind = _validate_payload(payload)
        fingerprint = compute_parser_fingerprint(model_version, payload)
        safe = fingerprint_cache_dirname(fingerprint)
        final = self._cache_dir / sha / safe
        existing = self._read_cached_dir(final, sha, model_version) if final.is_dir() else None
        if existing is not None and existing.parser_fingerprint == fingerprint:
            return existing
        tmp = self._cache_dir / sha / f".{safe}.{uuid4().hex}"
        tmp.mkdir(parents=True, exist_ok=False)
        try:
            for name, blob in entries:
                target = tmp / _safe_relative(name)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(blob)
            meta = {
                "cached_at": datetime.now(UTC).isoformat(),
                "model_version": model_version,
                "parser_fingerprint": fingerprint,
                "payload_file": _safe_relative(payload_name).as_posix(),
                "payload_kind": kind,
                "pdf_sha256": sha,
                "schema_signature": compute_schema_signature(payload),
                "source": source,
            }
            _atomic_write_text(
                tmp / "cache_meta.json",
                json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            )
            if final.exists():
                shutil.rmtree(final)
            os.replace(tmp, final)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return MinerUParseResult(
            pdf_sha256=sha,
            parser_fingerprint=fingerprint,
            model_version=model_version,
            schema_signature=compute_schema_signature(payload),
            payload_kind=kind,
            payload=payload,
            cache_dir=final,
            from_cache=False,
            source=source,
        )


def _as_pdf_bytes(value: bytes) -> bytes:
    if isinstance(value, bytearray):
        return bytes(value)
    if not isinstance(value, bytes):
        raise TypeError("pdf_bytes must be bytes")
    return value


def _pdf_name(file_name: str) -> str:
    name = Path(str(file_name)).name.strip()
    if not name or name in {".", ".."}:
        return "document.pdf"
    return name
