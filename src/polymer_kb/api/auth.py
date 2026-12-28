"""Authentication, scope authorization, and bind-policy guardrails for the gateway.

This module performs no disk or network IO at import time. Settings and API-key
files are loaded only when :meth:`AuthPolicy.from_settings` is called.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import math
import os
import posixpath
import re
import secrets
import threading
import time
import weakref
from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal
from urllib.parse import unquote, unquote_plus, urlsplit

from polymer_kb.config import get_settings

RoleName = Literal["reader", "reviewer", "admin"]
AuthMode = Literal["none", "api_key"]
AuthMethod = Literal["none", "api_key", "oidc"]
ApiKeyHashAlgorithm = Literal["pbkdf2_sha256", "sha256"]

VALID_ROLES: frozenset[str] = frozenset({"reader", "reviewer", "admin"})
_ROLE_RANK: dict[str, int] = {"reader": 1, "reviewer": 2, "admin": 3}
_VALID_AUTH_MODES: frozenset[str] = frozenset({"none", "api_key"})
_KEY_FIELDS: tuple[str, ...] = ("key", "api_key", "token")
_KEY_HASH_FIELDS: tuple[str, ...] = ("key_hash", "api_key_hash")
_CALLER_ID_FIELDS: tuple[str, ...] = ("caller_id", "name")
_SCOPE_FIELDS: tuple[str, ...] = ("allowed_scopes", "scopes", "scope")
_WRAPPER_FIELDS: frozenset[str] = frozenset({"keys", "api_keys"})

_MIN_PBKDF2_ITERATIONS = 100_000
_MAX_PBKDF2_ITERATIONS = 2_000_000
_DEFAULT_PBKDF2_ITERATIONS = 200_000
_MIN_SALT_BYTES = 16
_SHA256_DIGEST_LEN = 32
_SHA256_HEX_LEN = 64

_VERIFICATION_CACHE_MAX_SIZE = 512
_VERIFICATION_CACHE_TTL_S = 30.0
_NEG_VERIFICATION_CACHE_MAX_SIZE = 2048
_NEG_VERIFICATION_CACHE_TTL_S = 15.0
_CACHE_PEPPER_BYTES = 32

_MAX_API_KEY_LENGTH = 16_384
_MAX_JWT_LENGTH = 16_384
_MIN_HS256_SECRET_BYTES = 32
_MIN_RSA_KEY_BITS = 2048
_ALLOWED_JWT_ALGS: frozenset[str] = frozenset({"HS256", "RS256"})
_FORBIDDEN_SIG_KEY_OPS: frozenset[str] = frozenset(
    {"encrypt", "decrypt", "wrapKey", "unwrapKey", "deriveKey", "deriveBits"}
)
_SHA256_DIGEST_INFO_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")
_JWKS_FETCH_TIMEOUT_S = 5.0
_JWKS_REFRESH_COOLDOWN_S = 10.0
_JWKS_FAILURE_COOLDOWN_S = 10.0
_MAX_JWKS_RESPONSE_BYTES = 1 * 1024 * 1024

_B64URL_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_SCOPE_SPLIT_RE = re.compile(r"[\s,]+")
_CONNINFO_PASSWORD_RE = re.compile(r"(?:^|\s)password\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|(\S*))")

_WEAK_DB_PASSWORDS: frozenset[str] = frozenset(
    {
        "",
        "polymer_local_dev",
        "postgres",
        "password",
        "admin",
        "minioadmin",
        "123456",
        "changeme",
    }
)
_INTERNAL_REDIS_HOSTS: frozenset[str] = frozenset(
    {"localhost", "127.0.0.1", "::1", "redis", "polymer-kb-redis"}
)

_AUTH_EXEMPT_GET_PATHS: frozenset[str] = frozenset(
    {
        "/",
        "/healthz",
        "/favicon.ico",
        "/explorer",
        "/catalog",
        "/integrations",
        "/workbench",
        "/api/v1/auth/oidc-config",
    }
)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    if not isinstance(segment, str) or not segment or not _B64URL_RE.fullmatch(segment):
        raise ValueError("Invalid base64url encoding.")
    if len(segment) % 4 == 1:
        raise ValueError("Invalid base64url length.")
    padded = segment + ("=" * ((4 - len(segment) % 4) % 4))
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    if _b64url_encode(raw) != segment:
        raise ValueError("Non-canonical base64url encoding.")
    return raw


def hash_api_key(
    plaintext: str,
    *,
    algorithm: ApiKeyHashAlgorithm = "pbkdf2_sha256",
    iterations: int = _DEFAULT_PBKDF2_ITERATIONS,
    salt: bytes | None = None,
) -> str:
    """Hash a plaintext API key for storage in ``GATEWAY_API_KEYS_*`` configs."""

    if not isinstance(plaintext, str) or not plaintext.strip() or "\x00" in plaintext:
        raise ValueError("API key plaintext must be a non-empty string without NUL bytes.")
    raw = plaintext.encode("utf-8")
    if algorithm == "pbkdf2_sha256":
        if (
            not isinstance(iterations, int)
            or isinstance(iterations, bool)
            or iterations < _MIN_PBKDF2_ITERATIONS
            or iterations > _MAX_PBKDF2_ITERATIONS
        ):
            raise ValueError(
                f"PBKDF2 iterations must be an integer between "
                f"{_MIN_PBKDF2_ITERATIONS} and {_MAX_PBKDF2_ITERATIONS}."
            )
        if salt is None:
            salt_bytes = secrets.token_bytes(_MIN_SALT_BYTES)
        elif isinstance(salt, (bytes, bytearray)) and len(salt) >= _MIN_SALT_BYTES:
            salt_bytes = bytes(salt)
        else:
            raise ValueError(f"Salt must be bytes of at least {_MIN_SALT_BYTES} bytes.")
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            raw,
            salt_bytes,
            iterations,
            dklen=_SHA256_DIGEST_LEN,
        )
        return f"pbkdf2_sha256${iterations}${_b64url_encode(salt_bytes)}${_b64url_encode(dk)}"
    if algorithm == "sha256":
        return f"sha256${hashlib.sha256(raw).hexdigest()}"
    raise ValueError(
        f"Unsupported API key hash algorithm {algorithm!r}; expected 'pbkdf2_sha256' or 'sha256'."
    )


def _validate_encoded_hash(encoded_hash: str, *, source: str) -> str:
    if not isinstance(encoded_hash, str) or not encoded_hash.strip():
        raise ValueError(f"Empty or invalid API key hash in {source}.")
    cleaned = encoded_hash.strip()
    if cleaned.startswith("pbkdf2_sha256$"):
        parts = cleaned.split("$")
        if len(parts) != 4 or not parts[1].isascii() or not parts[1].isdigit():
            raise ValueError(f"Malformed pbkdf2_sha256 API key hash in {source}.")
        iterations = int(parts[1])
        if iterations < _MIN_PBKDF2_ITERATIONS or iterations > _MAX_PBKDF2_ITERATIONS:
            raise ValueError(f"Invalid PBKDF2 iteration count in {source}.")
        try:
            salt_bytes = _b64url_decode(parts[2])
            dk_bytes = _b64url_decode(parts[3])
        except ValueError as exc:
            raise ValueError(f"Malformed base64url field in API key hash in {source}.") from exc
        if len(salt_bytes) < _MIN_SALT_BYTES or len(dk_bytes) != _SHA256_DIGEST_LEN:
            raise ValueError(f"Invalid salt or digest length in API key hash in {source}.")
        return cleaned
    if cleaned.startswith("sha256$"):
        parts = cleaned.split("$")
        if (
            len(parts) != 2
            or len(parts[1]) != _SHA256_HEX_LEN
            or not _HEX_RE.fullmatch(parts[1])
        ):
            raise ValueError(f"Malformed sha256 API key hash in {source}.")
        return f"sha256${parts[1].lower()}"
    raise ValueError(f"Unsupported API key hash algorithm in {source}.")


def verify_api_key_hash(plaintext: str, encoded_hash: str) -> bool:
    """Verify ``plaintext`` against an encoded API key hash in constant time.

    Malformed hashes, unknown algorithms, or unexpected input types always
    return ``False`` without raising.
    """

    try:
        if not isinstance(plaintext, str) or not isinstance(encoded_hash, str):
            return False
        if not plaintext or not encoded_hash or "\x00" in plaintext:
            return False
        raw = plaintext.encode("utf-8")
        if encoded_hash.startswith("pbkdf2_sha256$"):
            parts = encoded_hash.split("$")
            if len(parts) != 4 or not parts[1].isascii() or not parts[1].isdigit():
                return False
            iterations = int(parts[1])
            if iterations < _MIN_PBKDF2_ITERATIONS or iterations > _MAX_PBKDF2_ITERATIONS:
                return False
            salt_bytes = _b64url_decode(parts[2])
            expected_dk = _b64url_decode(parts[3])
            if len(salt_bytes) < _MIN_SALT_BYTES or len(expected_dk) != _SHA256_DIGEST_LEN:
                return False
            derived = hashlib.pbkdf2_hmac(
                "sha256",
                raw,
                salt_bytes,
                iterations,
                dklen=_SHA256_DIGEST_LEN,
            )
            return hmac.compare_digest(derived, expected_dk)
        if encoded_hash.startswith("sha256$"):
            parts = encoded_hash.split("$")
            if (
                len(parts) != 2
                or len(parts[1]) != _SHA256_HEX_LEN
                or not _HEX_RE.fullmatch(parts[1])
            ):
                return False
            expected_hex = hashlib.sha256(raw).hexdigest()
            return hmac.compare_digest(expected_hex, parts[1].lower())
        return False
    except Exception:  # noqa: BLE001 - verification must fail closed without raising
        return False


@dataclass(frozen=True, slots=True)
class AuthPrincipal:
    """Resolved caller identity and scope permissions."""

    caller_id: str
    role: RoleName = "reader"
    allowed_scopes: frozenset[str] = frozenset({"public"})
    authenticated: bool = False
    key_id: str | None = None
    auth_method: AuthMethod = "api_key"

    def allows_scope(self, scope: str) -> bool:
        """Return True if this principal may access ``scope``."""

        if not isinstance(scope, str) or "\x00" in scope:
            return False
        cleaned = scope.strip()
        if not cleaned:
            return False
        if "*" in self.allowed_scopes:
            return True
        if cleaned in self.allowed_scopes:
            return True
        for pattern in self.allowed_scopes:
            if pattern.endswith("*") and len(pattern) > 1:
                prefix = pattern[:-1]
                if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
                    return True
        return False

    def has_project_scope_access(self) -> bool:
        """Return True if this principal is granted ``*`` or any ``project:<name>`` scope."""

        return "*" in self.allowed_scopes or any(
            scope.startswith("project:") and len(scope) > len("project:")
            for scope in self.allowed_scopes
        )

    def filter_authorized_scopes(self, scopes: Iterable[str]) -> list[str]:
        """Return unique authorized scopes from ``scopes``, preserving order."""

        result: list[str] = []
        seen: set[str] = set()
        for raw in scopes:
            if not isinstance(raw, str) or "\x00" in raw:
                continue
            cleaned = raw.strip()
            if not cleaned or cleaned in seen:
                continue
            if self.allows_scope(cleaned):
                seen.add(cleaned)
                result.append(cleaned)
        return result


ANONYMOUS_PRINCIPAL = AuthPrincipal(
    caller_id="anonymous",
    role="admin",
    allowed_scopes=frozenset({"*"}),
    authenticated=False,
    auth_method="none",
)


@dataclass(frozen=True, slots=True)
class _ApiKeyRecord:
    """Internal API key record supporting plaintext, hashed keys, rotation, and lifecycle."""

    principal: AuthPrincipal
    key_plaintext: str | None = None
    key_hash: str | None = None
    expires_at: datetime | None = None
    revoked: bool = False


@dataclass(frozen=True, slots=True)
class OIDCConfig:
    """Configuration for zero-dependency OIDC / JWT Bearer verification."""

    issuer: str
    audience: str | None = None
    hs256_secret: str = field(default="", repr=False)
    jwks_json: str = field(default="", repr=False)
    jwks_file: Path | None = None
    jwks_url: str = ""
    jwks_cache_ttl_s: float = 300.0
    role_claim: str = "role"
    scopes_claim: str = "scopes"
    default_role: RoleName = "reader"
    leeway_s: int = 60
    allow_http_jwks: bool = False
    allow_any_audience: bool = False
    allow_wildcard_scopes: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.issuer, str) or not self.issuer.strip():
            raise ValueError("OIDC issuer must be a non-empty string.")
        if not self.allow_any_audience and (
            not isinstance(self.audience, str) or not self.audience.strip()
        ):
            raise ValueError("OIDC audience must be configured unless allow_any_audience=True.")
        if self.hs256_secret != "" and (
            not isinstance(self.hs256_secret, str)
            or not self.hs256_secret.strip()
            or len(self.hs256_secret.encode("utf-8")) < _MIN_HS256_SECRET_BYTES
        ):
            raise ValueError(
                f"OIDC hs256_secret must be non-blank and at least "
                f"{_MIN_HS256_SECRET_BYTES} bytes."
            )
        if self.default_role not in VALID_ROLES:
            raise ValueError(
                f"Invalid OIDC default_role {self.default_role!r}; "
                f"expected one of {sorted(VALID_ROLES)}."
            )
        if not isinstance(self.leeway_s, int) or isinstance(self.leeway_s, bool) or self.leeway_s < 0:
            raise ValueError("OIDC leeway_s must be a non-negative integer.")
        if (
            not isinstance(self.jwks_cache_ttl_s, (int, float))
            or isinstance(self.jwks_cache_ttl_s, bool)
            or not math.isfinite(self.jwks_cache_ttl_s)
            or self.jwks_cache_ttl_s < 0
        ):
            raise ValueError("OIDC jwks_cache_ttl_s must be a non-negative finite number.")
        if not isinstance(self.role_claim, str) or not self.role_claim.strip():
            raise ValueError("OIDC role_claim must be a non-empty string.")
        if not isinstance(self.scopes_claim, str) or not self.scopes_claim.strip():
            raise ValueError("OIDC scopes_claim must be a non-empty string.")


@dataclass(slots=True)
class _JWKSCacheEntry:
    keys: list[dict[str, Any]]
    fetched_at: float
    expires_at: float
    failed: bool = False


_JWKS_CACHE_LOCK = threading.RLock()
_JWKS_CACHE: dict[str, _JWKSCacheEntry] = {}
_JWKS_LOCKS: dict[str, threading.Lock] = {}
_JWKS_FETCHER_CACHES: weakref.WeakKeyDictionary[Any, dict[str, _JWKSCacheEntry]] = (
    weakref.WeakKeyDictionary()
)
_JWKS_FETCHER_LOCKS: weakref.WeakKeyDictionary[Any, dict[str, threading.Lock]] = (
    weakref.WeakKeyDictionary()
)

CURRENT_PRINCIPAL: ContextVar[AuthPrincipal | None] = ContextVar(
    "polymer_kb_current_principal",
    default=None,
)
CURRENT_REQUEST_ID: ContextVar[str | None] = ContextVar(
    "polymer_kb_current_request_id",
    default=None,
)


class GatewayAuthError(Exception):
    """Structured authentication or scope-authorization failure."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        super().__init__(message)


def _first_present(mapping: Mapping[str, Any], names: tuple[str, ...]) -> tuple[bool, Any]:
    for name in names:
        if name in mapping:
            return True, mapping[name]
    return False, None


def _parse_role(value: Any, *, source: str) -> RoleName:
    if value is None:
        return "reader"
    if not isinstance(value, str):
        raise ValueError(  # noqa: TRY004 - public contract expects ValueError for malformed config
            f"Invalid role in {source}: expected string, got {type(value).__name__}."
        )
    cleaned = value.strip()
    if cleaned not in VALID_ROLES:
        raise ValueError(
            f"Invalid role {cleaned!r} in {source}; expected one of {sorted(VALID_ROLES)}."
        )
    return cleaned  # type: ignore[return-value]


def _parse_allowed_scopes(entry: Mapping[str, Any], *, source: str) -> frozenset[str]:
    present, raw = _first_present(entry, _SCOPE_FIELDS)
    if not present or raw is None:
        return frozenset({"public"})
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            raise ValueError(f"Empty allowed_scopes value in {source}.")
        return frozenset({cleaned})
    if isinstance(raw, (list, tuple, set, frozenset)):
        scopes: set[str] = set()
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f"Invalid scope item in {source}: scopes must be non-empty strings.")
            scopes.add(item.strip())
        if not scopes:
            raise ValueError(f"Empty allowed_scopes list in {source}.")
        return frozenset(scopes)
    raise ValueError(
        f"Invalid allowed_scopes in {source}: expected string or list of strings."
    )


def _parse_expires_at(value: Any, *, source: str) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError(f"Empty expires_at in {source}.")
        normalized = f"{cleaned[:-1]}+00:00" if cleaned.endswith(("Z", "z")) else cleaned
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ValueError(f"Invalid ISO-8601 expires_at in {source}.") from exc
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    raise ValueError(
        f"Invalid expires_at in {source}: expected ISO-8601 string or datetime."
    )


def _parse_key_entry(
    entry: Any,
    *,
    source: str,
    default_key: str | None = None,
    default_caller_id: str | None = None,
) -> _ApiKeyRecord:
    if not isinstance(entry, Mapping):
        raise ValueError(  # noqa: TRY004 - public contract expects ValueError for malformed config
            f"Invalid API key entry in {source}: expected mapping."
        )

    has_key, raw_key = _first_present(entry, _KEY_FIELDS)
    has_hash, raw_hash = _first_present(entry, _KEY_HASH_FIELDS)

    if has_key and has_hash:
        raise ValueError(
            f"API key entry in {source} must specify either key or key_hash, not both."
        )

    key_plaintext: str | None = None
    key_hash: str | None = None
    if has_hash:
        key_hash = _validate_encoded_hash(raw_hash, source=source)
    elif has_key:
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ValueError(f"Empty or invalid API key in {source}.")
        key_plaintext = raw_key.strip()
    elif default_key is not None and default_key.strip():
        key_plaintext = default_key.strip()
    else:
        raise ValueError(f"Missing API key or key_hash field in {source}.")

    has_caller, raw_caller = _first_present(entry, _CALLER_ID_FIELDS)
    if has_caller and raw_caller is not None:
        if not isinstance(raw_caller, str) or not raw_caller.strip():
            raise ValueError(f"Empty or invalid caller_id in {source}.")
        caller_id = raw_caller.strip()
    elif default_caller_id is not None and default_caller_id.strip():
        caller_id = default_caller_id.strip()
    else:
        raise ValueError(f"Missing caller_id in {source}.")

    key_id: str | None = None
    if "key_id" in entry and entry["key_id"] is not None:
        raw_key_id = entry["key_id"]
        if not isinstance(raw_key_id, str) or not raw_key_id.strip():
            raise ValueError(f"Empty or invalid key_id in {source}.")
        key_id = raw_key_id.strip()

    revoked_raw = entry.get("revoked", False)
    if not isinstance(revoked_raw, bool):
        raise ValueError(  # noqa: TRY004 - public contract expects ValueError for malformed config
            f"Invalid revoked flag in {source}: expected boolean."
        )
    expires_at = _parse_expires_at(entry.get("expires_at"), source=source)

    role = _parse_role(entry.get("role"), source=source)
    allowed_scopes = _parse_allowed_scopes(entry, source=source)
    return _ApiKeyRecord(
        principal=AuthPrincipal(
            caller_id=caller_id,
            role=role,
            allowed_scopes=allowed_scopes,
            authenticated=True,
            key_id=key_id,
            auth_method="api_key",
        ),
        key_plaintext=key_plaintext,
        key_hash=key_hash,
        expires_at=expires_at,
        revoked=revoked_raw,
    )


def _parse_key_list(items: Any, *, source: str) -> list[_ApiKeyRecord]:
    if not isinstance(items, (list, tuple)):
        raise ValueError(  # noqa: TRY004 - public contract expects ValueError for malformed config
            f"Invalid API key collection in {source}: expected list."
        )
    parsed: list[_ApiKeyRecord] = []
    for index, item in enumerate(items):
        entry_source = f"{source}[{index}]"
        parsed.append(
            _parse_key_entry(
                item,
                source=entry_source,
                default_caller_id=f"caller_{index + 1}",
            )
        )
    return parsed


def _parse_key_document(payload: Any, *, source: str) -> list[_ApiKeyRecord]:
    if isinstance(payload, (list, tuple)):
        return _parse_key_list(payload, source=source)

    if not isinstance(payload, Mapping):
        raise ValueError(  # noqa: TRY004 - public contract expects ValueError for malformed config
            f"Malformed API keys payload in {source}: expected list or object."
        )

    keys_present = {k for k in payload if isinstance(k, str)}
    if keys_present and keys_present <= _WRAPPER_FIELDS:
        parsed: list[_ApiKeyRecord] = []
        for field_name in ("keys", "api_keys"):
            if field_name in payload:
                parsed.extend(_parse_key_list(payload[field_name], source=f"{source}.{field_name}"))
        return parsed

    parsed = []
    for index, (outer_key, value) in enumerate(payload.items()):
        if not isinstance(outer_key, str) or not outer_key.strip():
            raise ValueError(f"Empty or invalid key name in {source}.")
        if not isinstance(value, Mapping):
            raise ValueError(  # noqa: TRY004 - public contract expects ValueError for malformed config
                f"Invalid API key entry at index {index} in {source}: expected mapping."
            )
        has_inner_key, _ = _first_present(value, _KEY_FIELDS)
        has_inner_hash, _ = _first_present(value, _KEY_HASH_FIELDS)
        if has_inner_key or has_inner_hash:
            # Named dict: {"alice": {"key": "pk-1" | "key_hash": "...", "allowed_scopes": [...]}}
            parsed.append(
                _parse_key_entry(
                    value,
                    source=f"{source}[{index}]",
                    default_caller_id=outer_key,
                )
            )
        else:
            # Keyed dict: {"pk-1": {"caller_id": "alice", "role": "reader"}}
            parsed.append(
                _parse_key_entry(
                    value,
                    source=f"{source}[{index}]",
                    default_key=outer_key,
                    default_caller_id=f"caller_{index + 1}",
                )
            )
    return parsed


def _load_key_file(path_value: Path | str) -> Any:
    path = Path(path_value)
    if not path.is_file():
        raise ValueError(f"Gateway API keys file does not exist or is not a file: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Failed to read gateway API keys file {path}: {exc}") from exc

    suffix = path.suffix.lower()
    if suffix in {".yaml", ".yml"}:
        import yaml

        try:
            return yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"Malformed YAML in gateway API keys file {path}: {exc}") from exc

    try:
        return json.loads(text)
    except json.JSONDecodeError as json_exc:
        if suffix == ".json":
            raise ValueError(
                f"Malformed JSON in gateway API keys file {path}: {json_exc}"
            ) from json_exc
        import yaml

        try:
            return yaml.safe_load(text)
        except yaml.YAMLError as yaml_exc:
            raise ValueError(
                f"Malformed gateway API keys file {path}: {yaml_exc}"
            ) from yaml_exc


def _extract_auth_token_with_source(headers: Mapping[str, str]) -> tuple[str | None, bool]:
    bearer_values: list[str] = []
    api_key_values: list[str] = []
    for raw_name, raw_value in headers.items():
        lowered = raw_name.lower()
        if lowered == "authorization":
            bearer_values.append(raw_value)
        elif lowered == "x-api-key":
            api_key_values.append(raw_value)

    bearer_token: str | None = None
    for raw_auth in bearer_values:
        stripped = raw_auth.strip()
        parts = stripped.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid Authorization header.")
        candidate = parts[1].strip()
        if bearer_token is not None and not hmac.compare_digest(
            bearer_token.encode("utf-8"), candidate.encode("utf-8")
        ):
            raise GatewayAuthError(401, "UNAUTHORIZED", "Conflicting API key headers.")
        bearer_token = candidate

    x_api_key: str | None = None
    for raw_key in api_key_values:
        candidate = raw_key.strip()
        if not candidate:
            continue
        if x_api_key is not None and not hmac.compare_digest(
            x_api_key.encode("utf-8"), candidate.encode("utf-8")
        ):
            raise GatewayAuthError(401, "UNAUTHORIZED", "Conflicting API key headers.")
        x_api_key = candidate

    if (
        bearer_token is not None
        and x_api_key is not None
        and not hmac.compare_digest(bearer_token.encode("utf-8"), x_api_key.encode("utf-8"))
    ):
        raise GatewayAuthError(401, "UNAUTHORIZED", "Conflicting API key headers.")

    if bearer_token is not None:
        return bearer_token, True
    return x_api_key, False


def _extract_auth_token(headers: Mapping[str, str]) -> str | None:
    token, _ = _extract_auth_token_with_source(headers)
    return token


def _looks_like_jwt(token: str) -> bool:
    if len(token) > _MAX_JWT_LENGTH:
        return False
    parts = token.split(".")
    return len(parts) == 3 and all(bool(part) for part in parts)


def _validate_jwks_url(url: str, *, allow_http_jwks: bool) -> str:
    cleaned = url.strip()
    if not cleaned:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
    parsed = urlsplit(cleaned)
    hostname = parsed.hostname or ""
    if not hostname or parsed.username is not None or parsed.password is not None:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
    scheme = parsed.scheme.lower()
    if scheme == "https":
        return cleaned
    if scheme == "http" and (allow_http_jwks or is_loopback_host(hostname)):
        return cleaned
    raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")


def _no_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("Duplicate key in JSON object.")
        obj[key] = value
    return obj


def _strict_json_loads(raw: str) -> Any:
    return json.loads(raw, object_pairs_hook=_no_duplicate_json_keys)


def _default_jwks_fetcher(url: str) -> dict[str, Any]:
    import httpx

    with httpx.stream(
        "GET",
        url,
        timeout=_JWKS_FETCH_TIMEOUT_S,
        follow_redirects=False,
    ) as response:
        if response.status_code != 200:
            raise ValueError(f"Unexpected JWKS HTTP status: {response.status_code}")
        raw_cl = response.headers.get("content-length")
        if raw_cl is not None:
            stripped_cl = raw_cl.strip()
            if (
                stripped_cl.isascii()
                and stripped_cl.isdigit()
                and int(stripped_cl) > _MAX_JWKS_RESPONSE_BYTES
            ):
                raise ValueError("JWKS response exceeds maximum allowed size.")
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_bytes():
            total += len(chunk)
            if total > _MAX_JWKS_RESPONSE_BYTES:
                raise ValueError("JWKS response exceeds maximum allowed size.")
            chunks.append(chunk)
    payload = _strict_json_loads(b"".join(chunks).decode("utf-8"))
    if not isinstance(payload, dict):
        raise TypeError("JWKS response must be a JSON object.")
    return payload


def _extract_jwks_keys(payload: Any) -> list[dict[str, Any]]:
    if not isinstance(payload, Mapping):
        raise TypeError("JWKS payload must be a JSON object.")
    keys = payload.get("keys")
    if not isinstance(keys, list):
        raise TypeError("JWKS payload must contain a 'keys' list.")
    return [item for item in keys if isinstance(item, dict)]


def _jwks_bucket_and_lock(
    url: str,
    jwks_fetcher: Callable[[str], dict[str, Any]] | None,
) -> tuple[dict[str, _JWKSCacheEntry], threading.Lock]:
    if jwks_fetcher is not None:
        bucket = _JWKS_FETCHER_CACHES.get(jwks_fetcher)
        if bucket is None:
            bucket = {}
            _JWKS_FETCHER_CACHES[jwks_fetcher] = bucket
        locks = _JWKS_FETCHER_LOCKS.get(jwks_fetcher)
        if locks is None:
            locks = {}
            _JWKS_FETCHER_LOCKS[jwks_fetcher] = locks
    else:
        bucket = _JWKS_CACHE
        locks = _JWKS_LOCKS
    url_lock = locks.get(url)
    if url_lock is None:
        url_lock = threading.Lock()
        locks[url] = url_lock
    return bucket, url_lock


def _check_jwks_cache_hit(
    cached: _JWKSCacheEntry | None,
    *,
    current_time: float,
    force_refresh_on_miss: bool,
) -> tuple[bool, list[dict[str, Any]]]:
    if cached is None:
        return False, []
    if cached.failed:
        if current_time < cached.expires_at:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
        return False, []
    if not force_refresh_on_miss and current_time < cached.expires_at:
        return True, list(cached.keys)
    if force_refresh_on_miss and (current_time - cached.fetched_at) < _JWKS_REFRESH_COOLDOWN_S:
        return True, list(cached.keys)
    return False, []


def _get_jwks_keys_from_url(
    url: str,
    config: OIDCConfig,
    *,
    current_time: float,
    jwks_fetcher: Callable[[str], dict[str, Any]] | None,
    force_refresh_on_miss: bool = False,
) -> list[dict[str, Any]]:
    validated_url = _validate_jwks_url(url, allow_http_jwks=config.allow_http_jwks)
    fetcher = jwks_fetcher if jwks_fetcher is not None else _default_jwks_fetcher

    with _JWKS_CACHE_LOCK:
        bucket, url_lock = _jwks_bucket_and_lock(validated_url, jwks_fetcher)
        hit, hit_keys = _check_jwks_cache_hit(
            bucket.get(validated_url),
            current_time=current_time,
            force_refresh_on_miss=force_refresh_on_miss,
        )
        if hit:
            return hit_keys

    # Singleflight per URL so concurrent requests share one upstream refresh.
    with url_lock:
        with _JWKS_CACHE_LOCK:
            bucket, _ = _jwks_bucket_and_lock(validated_url, jwks_fetcher)
            cached = bucket.get(validated_url)
            hit, hit_keys = _check_jwks_cache_hit(
                cached,
                current_time=current_time,
                force_refresh_on_miss=force_refresh_on_miss,
            )
            if hit:
                return hit_keys

        try:
            payload = fetcher(validated_url)
            keys = _extract_jwks_keys(payload)
        except Exception as exc:
            with _JWKS_CACHE_LOCK:
                bucket, _ = _jwks_bucket_and_lock(validated_url, jwks_fetcher)
                prev = bucket.get(validated_url)
                if prev is not None and not prev.failed and force_refresh_on_miss:
                    # Preserve still-valid cached keys while cooling down retries.
                    prev.fetched_at = current_time
                else:
                    bucket[validated_url] = _JWKSCacheEntry(
                        keys=[],
                        fetched_at=current_time,
                        expires_at=current_time + _JWKS_FAILURE_COOLDOWN_S,
                        failed=True,
                    )
            raise GatewayAuthError(
                401, "UNAUTHORIZED", "Invalid or unverifiable bearer token."
            ) from exc

        entry = _JWKSCacheEntry(
            keys=keys,
            fetched_at=current_time,
            expires_at=current_time + config.jwks_cache_ttl_s,
            failed=False,
        )
        with _JWKS_CACHE_LOCK:
            bucket, _ = _jwks_bucket_and_lock(validated_url, jwks_fetcher)
            bucket[validated_url] = entry
        return list(keys)


def _load_static_jwks_keys(config: OIDCConfig) -> list[dict[str, Any]] | None:
    if config.jwks_json and config.jwks_json.strip():
        try:
            if len(config.jwks_json.encode("utf-8")) > _MAX_JWKS_RESPONSE_BYTES:
                raise ValueError("JWKS JSON exceeds maximum allowed size.")
            return _extract_jwks_keys(_strict_json_loads(config.jwks_json))
        except Exception as exc:
            raise GatewayAuthError(
                401, "UNAUTHORIZED", "Invalid or unverifiable bearer token."
            ) from exc
    if config.jwks_file is not None:
        try:
            raw_bytes = Path(config.jwks_file).read_bytes()
            if len(raw_bytes) > _MAX_JWKS_RESPONSE_BYTES:
                raise ValueError("JWKS file exceeds maximum allowed size.")
            return _extract_jwks_keys(_strict_json_loads(raw_bytes.decode("utf-8")))
        except Exception as exc:
            raise GatewayAuthError(
                401, "UNAUTHORIZED", "Invalid or unverifiable bearer token."
            ) from exc
    return None


def _parse_rsa_jwk(jwk: Mapping[str, Any]) -> tuple[int, int, int] | None:
    if jwk.get("kty") != "RSA":
        return None
    use = jwk.get("use")
    if use is not None and use != "sig":
        return None
    if "key_ops" in jwk:
        key_ops = jwk["key_ops"]
        if (
            not isinstance(key_ops, list)
            or not key_ops
            or not all(isinstance(op, str) for op in key_ops)
        ):
            return None
        if any(op in _FORBIDDEN_SIG_KEY_OPS for op in key_ops):
            return None
        if "verify" not in key_ops:
            return None
    alg = jwk.get("alg")
    if alg is not None and alg != "RS256":
        return None
    raw_n = jwk.get("n")
    raw_e = jwk.get("e")
    if not isinstance(raw_n, str) or not isinstance(raw_e, str):
        return None
    try:
        n = int.from_bytes(_b64url_decode(raw_n), "big")
        e = int.from_bytes(_b64url_decode(raw_e), "big")
    except ValueError:
        return None
    if n.bit_length() < _MIN_RSA_KEY_BITS or n % 2 == 0:
        return None
    if e < 3 or e % 2 == 0 or e >= n:
        return None
    modulus_len = (n.bit_length() + 7) // 8
    return n, e, modulus_len


def _verify_rs256_signature(
    signing_input: bytes,
    sig_bytes: bytes,
    jwk: Mapping[str, Any],
) -> bool:
    parsed = _parse_rsa_jwk(jwk)
    if parsed is None:
        return False
    n, e, modulus_len = parsed
    if len(sig_bytes) != modulus_len:
        return False
    sig_int = int.from_bytes(sig_bytes, "big")
    if sig_int < 0 or sig_int >= n:
        return False
    em = pow(sig_int, e, n).to_bytes(modulus_len, "big")
    digest_info = _SHA256_DIGEST_INFO_PREFIX + hashlib.sha256(signing_input).digest()
    ps_len = modulus_len - len(digest_info) - 3
    if ps_len < 8:
        return False
    expected_em = b"\x00\x01" + (b"\xff" * ps_len) + b"\x00" + digest_info
    return hmac.compare_digest(em, expected_em)


def _select_candidate_jwks(
    keys: list[dict[str, Any]],
    kid: str | None,
) -> list[dict[str, Any]]:
    if kid is not None:
        return [jwk for jwk in keys if jwk.get("kid") == kid and _parse_rsa_jwk(jwk) is not None]
    return [jwk for jwk in keys if _parse_rsa_jwk(jwk) is not None]


def _get_nested_claim(payload: Mapping[str, Any], path: str) -> tuple[bool, Any]:
    current: Any = payload
    for part in path.split("."):
        if not part or not isinstance(current, Mapping) or part not in current:
            return False, None
        current = current[part]
    return True, current


def _resolve_oidc_role(payload: Mapping[str, Any], config: OIDCConfig) -> RoleName:
    present, raw_role = _get_nested_claim(payload, config.role_claim)
    if not present or raw_role is None:
        return config.default_role
    if isinstance(raw_role, str):
        cleaned = raw_role.strip()
        if not cleaned or cleaned not in VALID_ROLES:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
        return cleaned  # type: ignore[return-value]
    if isinstance(raw_role, list):
        best_role: str | None = None
        best_rank = 0
        for item in raw_role:
            if not isinstance(item, str):
                continue
            cleaned = item.strip()
            rank = _ROLE_RANK.get(cleaned, 0)
            if rank > best_rank:
                best_rank = rank
                best_role = cleaned
        if best_role is None:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
        return best_role  # type: ignore[return-value]
    raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")


def _resolve_oidc_scopes(payload: Mapping[str, Any], config: OIDCConfig) -> frozenset[str]:
    present, raw_scopes = _get_nested_claim(payload, config.scopes_claim)
    if not present or raw_scopes is None:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
    scopes: set[str] = set()
    if isinstance(raw_scopes, str):
        if "\x00" in raw_scopes:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
        for item in _SCOPE_SPLIT_RE.split(raw_scopes.strip()):
            if item:
                scopes.add(item)
    elif isinstance(raw_scopes, (list, tuple)):
        for item in raw_scopes:
            if not isinstance(item, str) or "\x00" in item:
                raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
            cleaned = item.strip()
            if cleaned:
                scopes.add(cleaned)
    else:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
    if not scopes:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
    if not config.allow_wildcard_scopes and any("*" in s for s in scopes):
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
    return frozenset(scopes)


def _is_valid_numeric_claim(value: Any) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def verify_jwt_token(
    token: str,
    config: OIDCConfig,
    *,
    now: float | None = None,
    jwks_fetcher: Callable[[str], dict[str, Any]] | None = None,
) -> AuthPrincipal:
    """Verify an HS256 or RS256 JWT Bearer token using stdlib cryptography only."""

    if not isinstance(token, str) or not token or len(token) > _MAX_JWT_LENGTH:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    header_b64, payload_b64, sig_b64 = parts
    try:
        header_bytes = _b64url_decode(header_b64)
        payload_bytes = _b64url_decode(payload_b64)
        sig_bytes = _b64url_decode(sig_b64)
        header = _strict_json_loads(header_bytes.decode("utf-8"))
        payload = _strict_json_loads(payload_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GatewayAuthError(
            401, "UNAUTHORIZED", "Invalid or unverifiable bearer token."
        ) from exc

    if not isinstance(header, dict) or not isinstance(payload, dict):
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    if "crit" in header:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    alg = header.get("alg")
    if not isinstance(alg, str) or alg not in _ALLOWED_JWT_ALGS:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    typ = header.get("typ")
    if typ is not None and not isinstance(typ, str):
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    kid: str | None = None
    if "kid" in header and header["kid"] is not None:
        raw_kid = header["kid"]
        if not isinstance(raw_kid, str) or not raw_kid.strip():
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
        kid = raw_kid

    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    current_time = time.time() if now is None else float(now)

    if alg == "HS256":
        if (
            not config.hs256_secret
            or not config.hs256_secret.strip()
            or len(config.hs256_secret.encode("utf-8")) < _MIN_HS256_SECRET_BYTES
        ):
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
        expected_sig = hmac.new(
            config.hs256_secret.encode("utf-8"),
            signing_input,
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(expected_sig, sig_bytes):
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
    else:
        static_keys = _load_static_jwks_keys(config)
        keys: list[dict[str, Any]]
        used_url = False
        if static_keys is not None:
            keys = static_keys
        elif config.jwks_url and config.jwks_url.strip():
            used_url = True
            keys = _get_jwks_keys_from_url(
                config.jwks_url,
                config,
                current_time=current_time,
                jwks_fetcher=jwks_fetcher,
            )
        else:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

        candidates = _select_candidate_jwks(keys, kid)
        if not candidates and used_url and kid is not None:
            refreshed_keys = _get_jwks_keys_from_url(
                config.jwks_url,
                config,
                current_time=current_time,
                jwks_fetcher=jwks_fetcher,
                force_refresh_on_miss=True,
            )
            candidates = _select_candidate_jwks(refreshed_keys, kid)

        if not candidates:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

        verified = False
        for jwk in candidates:
            if _verify_rs256_signature(signing_input, sig_bytes, jwk):
                verified = True
                break
        if not verified:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    # Standard RFC 7519 claims validation
    exp = payload.get("exp")
    if not _is_valid_numeric_claim(exp) or (float(exp) + config.leeway_s) <= current_time:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    if "nbf" in payload:
        nbf = payload["nbf"]
        if not _is_valid_numeric_claim(nbf) or (current_time + config.leeway_s) < float(nbf):
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    if "iat" in payload and not _is_valid_numeric_claim(payload["iat"]):
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    iss = payload.get("iss")
    if not isinstance(iss, str) or not hmac.compare_digest(
        iss.encode("utf-8"), config.issuer.encode("utf-8")
    ):
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    if config.audience is not None and config.audience.strip():
        expected_aud = config.audience.strip()
        aud = payload.get("aud")
        if isinstance(aud, str):
            aud_ok = hmac.compare_digest(aud.encode("utf-8"), expected_aud.encode("utf-8"))
        elif isinstance(aud, list):
            aud_ok = any(
                isinstance(item, str)
                and hmac.compare_digest(item.encode("utf-8"), expected_aud.encode("utf-8"))
                for item in aud
            )
        else:
            aud_ok = False
        if not aud_ok:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")
    elif not config.allow_any_audience:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub.strip() or "\x00" in sub:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Invalid or unverifiable bearer token.")

    role = _resolve_oidc_role(payload, config)
    scopes = _resolve_oidc_scopes(payload, config)

    return AuthPrincipal(
        caller_id=sub.strip(),
        role=role,
        allowed_scopes=scopes,
        authenticated=True,
        key_id=kid,
        auth_method="oidc",
    )


def _oidc_config_from_settings(resolved: Any) -> OIDCConfig | None:
    raw_issuer = getattr(resolved, "gateway_oidc_issuer", "")
    if not isinstance(raw_issuer, str) or not raw_issuer.strip():
        return None
    raw_aud = getattr(resolved, "gateway_oidc_audience", "")
    audience = raw_aud.strip() if isinstance(raw_aud, str) and raw_aud.strip() else None
    raw_secret = getattr(resolved, "gateway_oidc_hs256_secret", "")
    hs256_secret = raw_secret if isinstance(raw_secret, str) else ""
    raw_jwks_json = getattr(resolved, "gateway_oidc_jwks_json", "")
    jwks_json = raw_jwks_json if isinstance(raw_jwks_json, str) else ""
    raw_jwks_file = getattr(resolved, "gateway_oidc_jwks_file", None)
    jwks_file = Path(raw_jwks_file) if raw_jwks_file is not None else None
    raw_jwks_url = getattr(resolved, "gateway_oidc_jwks_url", "")
    jwks_url = raw_jwks_url.strip() if isinstance(raw_jwks_url, str) else ""
    raw_role_claim = getattr(resolved, "gateway_oidc_role_claim", "role")
    role_claim = (
        raw_role_claim.strip()
        if isinstance(raw_role_claim, str) and raw_role_claim.strip()
        else "role"
    )
    raw_scopes_claim = getattr(resolved, "gateway_oidc_scopes_claim", "scopes")
    scopes_claim = (
        raw_scopes_claim.strip()
        if isinstance(raw_scopes_claim, str) and raw_scopes_claim.strip()
        else "scopes"
    )
    raw_default_role = getattr(resolved, "gateway_oidc_default_role", "reader")
    default_role = _parse_role(raw_default_role, source="gateway_oidc_default_role")
    raw_leeway = getattr(resolved, "gateway_oidc_leeway_s", 60)
    return OIDCConfig(
        issuer=raw_issuer.strip(),
        audience=audience,
        hs256_secret=hs256_secret,
        jwks_json=jwks_json,
        jwks_file=jwks_file,
        jwks_url=jwks_url,
        role_claim=role_claim,
        scopes_claim=scopes_claim,
        default_role=default_role,
        leeway_s=int(raw_leeway),
    )


class AuthPolicy:
    """Immutable authentication and scope policy for gateway requests."""

    __slots__ = (
        "_cache_lock",
        "_cache_max_size",
        "_cache_pepper",
        "_cache_ttl_s",
        "_has_pbkdf2_keys",
        "_has_remote_jwks",
        "_jwks_fetcher",
        "_key_records",
        "_neg_cache_max_size",
        "_neg_cache_ttl_s",
        "_neg_verification_cache",
        "_verification_cache",
        "mode",
        "oidc_config",
        "principals_by_key",
    )

    def __init__(
        self,
        *,
        mode: AuthMode,
        principals_by_key: Mapping[str, AuthPrincipal] | None = None,
        key_records: Iterable[_ApiKeyRecord] | None = None,
        oidc_config: OIDCConfig | None = None,
        jwks_fetcher: Callable[[str], dict[str, Any]] | None = None,
        verification_cache_ttl_s: float = _VERIFICATION_CACHE_TTL_S,
        verification_cache_max_size: int = _VERIFICATION_CACHE_MAX_SIZE,
        negative_cache_ttl_s: float = _NEG_VERIFICATION_CACHE_TTL_S,
        negative_cache_max_size: int = _NEG_VERIFICATION_CACHE_MAX_SIZE,
    ) -> None:
        if mode not in _VALID_AUTH_MODES:
            raise ValueError(
                f"Invalid gateway auth mode {mode!r}; expected one of {sorted(_VALID_AUTH_MODES)}."
            )
        if (
            not isinstance(verification_cache_ttl_s, (int, float))
            or isinstance(verification_cache_ttl_s, bool)
            or not math.isfinite(verification_cache_ttl_s)
            or verification_cache_ttl_s < 0
        ):
            raise ValueError("verification_cache_ttl_s must be a non-negative finite number.")
        if (
            not isinstance(verification_cache_max_size, int)
            or isinstance(verification_cache_max_size, bool)
            or verification_cache_max_size < 0
        ):
            raise ValueError("verification_cache_max_size must be a non-negative integer.")
        if (
            not isinstance(negative_cache_ttl_s, (int, float))
            or isinstance(negative_cache_ttl_s, bool)
            or not math.isfinite(negative_cache_ttl_s)
            or negative_cache_ttl_s < 0
        ):
            raise ValueError("negative_cache_ttl_s must be a non-negative finite number.")
        if (
            not isinstance(negative_cache_max_size, int)
            or isinstance(negative_cache_max_size, bool)
            or negative_cache_max_size < 0
        ):
            raise ValueError("negative_cache_max_size must be a non-negative integer.")
        self.mode: AuthMode = mode
        plaintext_map: dict[str, AuthPrincipal] = dict(principals_by_key or {})
        records: list[_ApiKeyRecord] = list(key_records) if key_records is not None else []
        if key_records is None and plaintext_map:
            for key, principal in plaintext_map.items():
                records.append(_ApiKeyRecord(principal=principal, key_plaintext=key))
        elif key_records is not None and not plaintext_map:
            for rec in records:
                if rec.key_plaintext is not None:
                    plaintext_map[rec.key_plaintext] = rec.principal
        self.principals_by_key: Mapping[str, AuthPrincipal] = MappingProxyType(plaintext_map)
        self._key_records: tuple[_ApiKeyRecord, ...] = tuple(records)
        self.oidc_config: OIDCConfig | None = oidc_config
        self._jwks_fetcher = jwks_fetcher
        self._has_pbkdf2_keys: bool = any(
            rec.key_hash is not None and rec.key_hash.startswith("pbkdf2_sha256$")
            for rec in self._key_records
        )
        self._has_remote_jwks: bool = oidc_config is not None and bool(
            oidc_config.jwks_url and oidc_config.jwks_url.strip()
        )
        self._cache_pepper: bytes = secrets.token_bytes(_CACHE_PEPPER_BYTES)
        self._cache_lock = threading.Lock()
        self._cache_ttl_s: float = float(verification_cache_ttl_s)
        self._cache_max_size: int = int(verification_cache_max_size)
        self._verification_cache: OrderedDict[bytes, tuple[tuple[int, ...], float]] = OrderedDict()
        self._neg_cache_ttl_s: float = float(negative_cache_ttl_s)
        self._neg_cache_max_size: int = int(negative_cache_max_size)
        self._neg_verification_cache: OrderedDict[bytes, float] = OrderedDict()

    @property
    def has_credentials(self) -> bool:
        """Return True when at least one non-revoked, unexpired API key or OIDC config is loaded."""

        now = datetime.now(UTC)
        has_active_key = any(
            (not rec.revoked) and (rec.expires_at is None or rec.expires_at > now)
            for rec in self._key_records
        )
        return has_active_key or (self.oidc_config is not None)

    def requires_async_offload(self, headers: Mapping[str, str] | None = None) -> bool:
        """Return True when authenticating ``headers`` may run PBKDF2 or remote JWKS IO."""

        if self.mode != "api_key":
            return False
        if not (self._has_pbkdf2_keys or self._has_remote_jwks):
            return False
        if headers is None:
            return True
        has_auth_header = False
        has_bearer_jwt = False
        for raw_name, raw_value in headers.items():
            lowered = raw_name.lower()
            if not isinstance(raw_value, str):
                continue
            stripped = raw_value.strip()
            if not stripped:
                continue
            if lowered == "authorization":
                has_auth_header = True
                parts = stripped.split(None, 1)
                if (
                    len(parts) == 2
                    and parts[0].lower() == "bearer"
                    and _looks_like_jwt(parts[1].strip())
                ):
                    has_bearer_jwt = True
            elif lowered == "x-api-key":
                has_auth_header = True
        if not has_auth_header:
            return False
        if self._has_pbkdf2_keys:
            return True
        return self._has_remote_jwks and has_bearer_jwt

    def clear_verification_cache(self) -> None:
        """Clear both positive and negative salted verification caches for hashed API keys."""

        with self._cache_lock:
            self._verification_cache.clear()
            self._neg_verification_cache.clear()

    def _verification_cache_key(self, token_bytes: bytes) -> bytes:
        return hmac.new(self._cache_pepper, token_bytes, hashlib.sha256).digest()

    def _lookup_verified_indices(self, cache_key: bytes) -> tuple[int, ...] | None:
        if self._cache_ttl_s <= 0.0 or self._cache_max_size <= 0:
            return None
        mono_now = time.monotonic()
        with self._cache_lock:
            entry = self._verification_cache.get(cache_key)
            if entry is None:
                return None
            indices, verified_mono = entry
            if (mono_now - verified_mono) >= self._cache_ttl_s:
                del self._verification_cache[cache_key]
                return None
            self._verification_cache.move_to_end(cache_key)
            return indices

    def _store_verified_indices(self, cache_key: bytes, indices: tuple[int, ...]) -> None:
        if self._cache_ttl_s <= 0.0 or self._cache_max_size <= 0:
            return
        mono_now = time.monotonic()
        with self._cache_lock:
            if cache_key in self._verification_cache:
                self._verification_cache.move_to_end(cache_key)
            else:
                if len(self._verification_cache) >= self._cache_max_size:
                    expired_keys = [
                        k
                        for k, (_idx, ts) in self._verification_cache.items()
                        if (mono_now - ts) >= self._cache_ttl_s
                    ]
                    for k in expired_keys:
                        del self._verification_cache[k]
                while len(self._verification_cache) >= self._cache_max_size:
                    self._verification_cache.popitem(last=False)
            self._verification_cache[cache_key] = (indices, mono_now)

    def _lookup_negative_cache(self, cache_key: bytes) -> bool:
        if self._neg_cache_ttl_s <= 0.0 or self._neg_cache_max_size <= 0:
            return False
        mono_now = time.monotonic()
        with self._cache_lock:
            cached_mono = self._neg_verification_cache.get(cache_key)
            if cached_mono is None:
                return False
            if (mono_now - cached_mono) >= self._neg_cache_ttl_s:
                del self._neg_verification_cache[cache_key]
                return False
            self._neg_verification_cache.move_to_end(cache_key)
            return True

    def _store_negative_cache(self, cache_key: bytes) -> None:
        if self._neg_cache_ttl_s <= 0.0 or self._neg_cache_max_size <= 0:
            return
        mono_now = time.monotonic()
        with self._cache_lock:
            if cache_key in self._neg_verification_cache:
                self._neg_verification_cache.move_to_end(cache_key)
            else:
                if len(self._neg_verification_cache) >= self._neg_cache_max_size:
                    expired_keys = [
                        k
                        for k, ts in self._neg_verification_cache.items()
                        if (mono_now - ts) >= self._neg_cache_ttl_s
                    ]
                    for k in expired_keys:
                        del self._neg_verification_cache[k]
                while len(self._neg_verification_cache) >= self._neg_cache_max_size:
                    self._neg_verification_cache.popitem(last=False)
            self._neg_verification_cache[cache_key] = mono_now

    def _evict_verification_cache_key(self, cache_key: bytes) -> None:
        with self._cache_lock:
            self._verification_cache.pop(cache_key, None)

    @classmethod
    def from_settings(
        cls,
        settings: Any | None = None,
        *,
        auth_mode: AuthMode | None = None,
        oidc_config: OIDCConfig | None = None,
        jwks_fetcher: Callable[[str], dict[str, Any]] | None = None,
    ) -> AuthPolicy:
        """Build an :class:`AuthPolicy` from settings or explicit auth mode."""

        resolved = settings if settings is not None else get_settings()
        raw_mode = (
            auth_mode
            if auth_mode is not None
            else getattr(resolved, "gateway_auth_mode", "none")
        )
        if raw_mode not in _VALID_AUTH_MODES:
            raise ValueError(
                f"Invalid gateway auth mode {raw_mode!r}; expected one of {sorted(_VALID_AUTH_MODES)}."
            )
        mode: AuthMode = raw_mode
        if mode == "none":
            return cls(mode="none", principals_by_key={})

        principals_by_key: dict[str, AuthPrincipal] = {}
        seen_hashes: set[str] = set()
        records: list[_ApiKeyRecord] = []

        def _register(entries: list[_ApiKeyRecord], source: str) -> None:
            for rec in entries:
                if rec.key_plaintext is not None:
                    if rec.key_plaintext in principals_by_key:
                        raise ValueError(f"Duplicate API key configured in {source}.")
                    principals_by_key[rec.key_plaintext] = rec.principal
                elif rec.key_hash is not None:
                    if rec.key_hash in seen_hashes:
                        raise ValueError(f"Duplicate API key hash configured in {source}.")
                    seen_hashes.add(rec.key_hash)
                records.append(rec)

        raw_json = getattr(resolved, "gateway_api_keys_json", "")
        if isinstance(raw_json, str) and raw_json.strip():
            try:
                parsed_json = json.loads(raw_json)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Malformed GATEWAY_API_KEYS_JSON: {exc}") from exc
            _register(
                _parse_key_document(parsed_json, source="gateway_api_keys_json"),
                source="gateway_api_keys_json",
            )

        keys_file = getattr(resolved, "gateway_api_keys_file", None)
        if keys_file is not None:
            parsed_file = _load_key_file(keys_file)
            _register(
                _parse_key_document(parsed_file, source="gateway_api_keys_file"),
                source="gateway_api_keys_file",
            )

        effective_oidc = (
            oidc_config if oidc_config is not None else _oidc_config_from_settings(resolved)
        )
        raw_neg_ttl = getattr(
            resolved, "gateway_auth_neg_cache_ttl_s", _NEG_VERIFICATION_CACHE_TTL_S
        )
        raw_neg_max = getattr(
            resolved, "gateway_auth_neg_cache_max_size", _NEG_VERIFICATION_CACHE_MAX_SIZE
        )
        neg_cache_ttl_s = (
            _NEG_VERIFICATION_CACHE_TTL_S if raw_neg_ttl is None else float(raw_neg_ttl)
        )
        neg_cache_max_size = (
            _NEG_VERIFICATION_CACHE_MAX_SIZE if raw_neg_max is None else int(raw_neg_max)
        )
        return cls(
            mode="api_key",
            principals_by_key=principals_by_key,
            key_records=records,
            oidc_config=effective_oidc,
            jwks_fetcher=jwks_fetcher,
            negative_cache_ttl_s=neg_cache_ttl_s,
            negative_cache_max_size=neg_cache_max_size,
        )

    def try_authenticate_fast_path(
        self,
        headers: Mapping[str, str],
        *,
        now: float | None = None,
    ) -> AuthPrincipal | None:
        """Pure O(1) authentication fast path without PBKDF2 hashing or remote JWKS IO.

        Returns ``None`` on any miss, ambiguity, revocation/expiration, OIDC JWT,
        conflicting header, or error so callers fall back to the full guarded
        ``try_reserve`` + :meth:`authenticate_headers` flow.
        """

        try:
            if self.mode != "api_key":
                return None
            token, from_bearer = _extract_auth_token_with_source(headers)
            if not token or len(token) > _MAX_API_KEY_LENGTH:
                return None
            if self.oidc_config is not None and from_bearer and _looks_like_jwt(token):
                return None

            token_bytes = token.encode("utf-8")
            matched_records: list[_ApiKeyRecord] = []
            cache_key: bytes | None = None
            from_cache = False

            if self._has_pbkdf2_keys:
                if self._cache_ttl_s <= 0.0 or self._cache_max_size <= 0:
                    return None
                cache_key = self._verification_cache_key(token_bytes)
                cached_indices = self._lookup_verified_indices(cache_key)
                if cached_indices is None:
                    return None
                matched_records = [self._key_records[idx] for idx in cached_indices]
                from_cache = True
            else:
                for record in self._key_records:
                    is_match = False
                    if record.key_plaintext is not None:
                        is_match = hmac.compare_digest(
                            token_bytes, record.key_plaintext.encode("utf-8")
                        )
                    elif record.key_hash is not None:
                        is_match = verify_api_key_hash(token, record.key_hash)
                    if is_match:
                        matched_records.append(record)

            if not matched_records:
                return None

            now_utc = (
                datetime.now(UTC)
                if now is None
                else datetime.fromtimestamp(float(now), tz=UTC)
            )
            if any(record.revoked for record in matched_records):
                if from_cache and cache_key is not None:
                    self._evict_verification_cache_key(cache_key)
                return None
            if any(
                record.expires_at is not None and record.expires_at <= now_utc
                for record in matched_records
            ):
                if from_cache and cache_key is not None:
                    self._evict_verification_cache_key(cache_key)
                return None
            return matched_records[-1].principal
        except Exception:  # noqa: BLE001 - fast path must fail closed to full auth path
            return None

    def authenticate_headers(
        self,
        headers: Mapping[str, str],
        *,
        now: float | None = None,
    ) -> AuthPrincipal:
        """Authenticate request headers and return the resolved principal."""

        if self.mode == "none":
            return ANONYMOUS_PRINCIPAL

        token, from_bearer = _extract_auth_token_with_source(headers)
        if not token or len(token) > _MAX_API_KEY_LENGTH:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing or invalid API key.")

        # Prefer OIDC verification for JWT-shaped Bearer tokens to avoid
        # running full-table PBKDF2 hashing on every authenticated OIDC request.
        if self.oidc_config is not None and from_bearer and _looks_like_jwt(token):
            return verify_jwt_token(
                token,
                self.oidc_config,
                now=now,
                jwks_fetcher=self._jwks_fetcher,
            )

        token_bytes = token.encode("utf-8")
        cache_key: bytes | None = None
        matched_indices: list[int] = []
        matched_records: list[_ApiKeyRecord] = []
        cache_hit = False

        pos_cache_enabled = (
            self._has_pbkdf2_keys and self._cache_ttl_s > 0.0 and self._cache_max_size > 0
        )
        neg_cache_enabled = (
            self._has_pbkdf2_keys and self._neg_cache_ttl_s > 0.0 and self._neg_cache_max_size > 0
        )
        if pos_cache_enabled or neg_cache_enabled:
            cache_key = self._verification_cache_key(token_bytes)
            if pos_cache_enabled:
                cached_indices = self._lookup_verified_indices(cache_key)
                if cached_indices is not None:
                    cache_hit = True
                    matched_records = [self._key_records[idx] for idx in cached_indices]
            if not cache_hit and neg_cache_enabled and self._lookup_negative_cache(cache_key):
                raise GatewayAuthError(401, "UNAUTHORIZED", "Missing or invalid API key.")

        if not cache_hit:
            for idx, record in enumerate(self._key_records):
                is_match = False
                if record.key_plaintext is not None:
                    is_match = hmac.compare_digest(
                        token_bytes, record.key_plaintext.encode("utf-8")
                    )
                elif record.key_hash is not None:
                    is_match = verify_api_key_hash(token, record.key_hash)
                if is_match:
                    matched_indices.append(idx)
                    matched_records.append(record)

        if not matched_records:
            if neg_cache_enabled and cache_key is not None:
                self._store_negative_cache(cache_key)
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing or invalid API key.")

        now_utc = (
            datetime.now(UTC)
            if now is None
            else datetime.fromtimestamp(float(now), tz=UTC)
        )
        # Revocation or expiration on any matching record wins (fail-closed).
        if any(record.revoked for record in matched_records):
            if cache_hit and cache_key is not None:
                self._evict_verification_cache_key(cache_key)
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing or invalid API key.")
        if any(
            record.expires_at is not None and record.expires_at <= now_utc
            for record in matched_records
        ):
            if cache_hit and cache_key is not None:
                self._evict_verification_cache_key(cache_key)
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing or invalid API key.")

        if not cache_hit and pos_cache_enabled and cache_key is not None:
            self._store_verified_indices(cache_key, tuple(matched_indices))
        return matched_records[-1].principal

    def enforce_scope(self, principal: AuthPrincipal, scope: str) -> str:
        """Validate that ``principal`` is allowed to query ``scope``."""

        if isinstance(scope, str) and "\x00" in scope:
            raise GatewayAuthError(
                403,
                "FORBIDDEN_SCOPE",
                "Scope filter must not contain NUL bytes.",
            )
        cleaned = scope.strip() if isinstance(scope, str) else ""
        if not cleaned:
            raise GatewayAuthError(403, "FORBIDDEN_SCOPE", "Scope filter must be non-empty.")
        if self.mode == "none":
            return cleaned
        if "*" in cleaned:
            raise GatewayAuthError(
                403,
                "FORBIDDEN_SCOPE",
                "Wildcard scope filters are not allowed in requests.",
            )
        if not principal.allows_scope(cleaned):
            raise GatewayAuthError(
                403,
                "FORBIDDEN_SCOPE",
                f"Caller is not authorized for scope {cleaned!r}.",
            )
        return cleaned


class LazyAuthPolicy:
    """Thread-safe lazily loaded, shareable :class:`AuthPolicy` holder."""

    def __init__(self, explicit: AuthPolicy | None = None) -> None:
        self._lock = threading.RLock()
        self._policy = explicit

    def get(self) -> AuthPolicy:
        """Return the cached policy, loading it from settings on first access."""

        cached = self._policy
        if cached is not None:
            return cached
        with self._lock:
            if self._policy is None:
                self._policy = AuthPolicy.from_settings()
            return self._policy

    def __call__(self) -> AuthPolicy:
        return self.get()


def get_current_principal() -> AuthPrincipal | None:
    """Return the active request principal from context, if set."""

    return CURRENT_PRINCIPAL.get()


def get_current_request_id() -> str | None:
    """Return the active request ID from context, if set."""

    return CURRENT_REQUEST_ID.get()


def enforce_current_scope(policy: AuthPolicy, scope: str) -> str:
    """Enforce ``scope`` against the active request principal."""

    if policy.mode == "none":
        return (scope or "public").strip() or "public"
    principal = CURRENT_PRINCIPAL.get()
    if principal is None or not principal.authenticated:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Missing authentication context.")
    return policy.enforce_scope(principal, scope)


def enforce_project_code_scope(
    policy: AuthPolicy,
    principal: AuthPrincipal | None,
    project_code: str,
) -> str:
    """Compute ``project:<code>`` from ``project_code`` and enforce caller scope.

    Re-raises :class:`ValueError` for invalid project codes so callers can
    return HTTP 404 cleanly.
    """

    from polymer_kb.experiments.models import project_scope_tag

    if policy.mode == "none":
        return project_scope_tag(project_code)
    if principal is None or not principal.authenticated:
        raise GatewayAuthError(401, "UNAUTHORIZED", "Missing authentication context.")
    expected_scope = project_scope_tag(project_code)
    return policy.enforce_scope(principal, expected_scope)


def is_loopback_host(host: str) -> bool:
    """Return True only for localhost and IP loopback addresses."""

    cleaned = host.strip()
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1].strip()
    if not cleaned:
        return False
    if cleaned.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(cleaned).is_loopback
    except ValueError:
        return False


def _extract_password_from_database_url(database_url: str) -> str:
    cleaned = database_url.strip()
    if not cleaned:
        return ""
    if "://" in cleaned:
        try:
            parsed = urlsplit(cleaned)
            _ = parsed.port
        except ValueError as exc:
            raise ValueError(
                "Invalid database URL format; refusing non-loopback bind."
            ) from exc
        if parsed.password is None:
            return ""
        return unquote_plus(parsed.password)
    match = _CONNINFO_PASSWORD_RE.search(cleaned)
    if match is None:
        return ""
    for group in match.groups():
        if group is not None:
            return group
    return ""


def _validate_trusted_proxies(
    trusted_proxies: str | None,
    *,
    require_non_empty: bool,
    scope_label: str,
) -> None:
    tokens = [
        item.strip()
        for item in re.split(r"[\s,]+", trusted_proxies or "")
        if item.strip()
    ]
    if not tokens:
        if require_non_empty:
            raise ValueError(
                f"Refusing {scope_label} without GATEWAY_TRUSTED_PROXIES configured "
                "(e.g. '127.0.0.1/32,::1/128') to prevent reverse-proxy client IP collapse."
            )
        return
    for token in tokens:
        if token == "*" or "*" in token:
            raise ValueError(
                f"Refusing {scope_label} with wildcard GATEWAY_TRUSTED_PROXIES entry {token!r}."
            )
        try:
            net = ipaddress.ip_network(token, strict=False)
        except ValueError as exc:
            raise ValueError(
                f"Refusing {scope_label} with invalid GATEWAY_TRUSTED_PROXIES entry {token!r}."
            ) from exc
        if net.prefixlen == 0:
            raise ValueError(
                f"Refusing {scope_label} with overly broad GATEWAY_TRUSTED_PROXIES entry {token!r}."
            )


def _resolve_redis_tls_policy(redis_require_tls: bool | str | None) -> str:
    """Resolve Redis TLS policy to ``'auto'``, ``'strict'``, or ``'off'``."""

    if redis_require_tls is not None:
        if isinstance(redis_require_tls, bool):
            return "auto" if redis_require_tls else "off"
        if isinstance(redis_require_tls, str):
            raw = redis_require_tls.strip().lower()
        else:
            raise ValueError(
                f"Invalid redis_require_tls value {redis_require_tls!r}; "
                "expected bool, 'strict', or None."
            )
    else:
        env_raw = os.environ.get("GATEWAY_REDIS_REQUIRE_TLS")
        if env_raw is None or not env_raw.strip():
            return "auto"
        raw = env_raw.strip().lower()

    if raw == "strict":
        return "strict"
    if raw in {"0", "false", "no", "off"}:
        return "off"
    if raw in {"", "1", "true", "yes", "on"}:
        return "auto"
    raise ValueError(
        f"Invalid GATEWAY_REDIS_REQUIRE_TLS value {raw!r}; "
        "expected 'true', 'false', or 'strict'."
    )


def validate_public_bind_policy(
    *,
    host: str,
    auth_mode: str,
    allow_insecure_public_bind: bool = False,
    database_url: str | None = None,
    pg_password: str | None = None,
    deployment_profile: str = "local_dev",
    has_auth_credentials: bool | None = None,
    trusted_proxies: str | None = None,
    minio_secret_key: str | None = None,
    redis_url: str | None = None,
    redis_require_tls: bool | str | None = None,
    workers: int | None = None,
) -> None:
    """Reject insecure binds, production loopback bypasses, and empty api_key auth."""

    profile = (deployment_profile or "local_dev").strip().lower()
    if profile not in {"local_dev", "production"}:
        raise ValueError(
            f"Invalid GATEWAY_DEPLOYMENT_PROFILE {deployment_profile!r}; "
            "expected 'local_dev' or 'production'."
        )
    # In production, allow_insecure_public_bind MUST NEVER bypass security gates.
    enforce_bind = (profile == "production") or (
        (not allow_insecure_public_bind) and (not is_loopback_host(host))
    )
    if enforce_bind:
        scope_label = (
            f"production bind to {host!r}"
            if profile == "production"
            else f"non-loopback bind to {host!r}"
        )
        if auth_mode == "none":
            raise ValueError(
                f"Refusing {scope_label} with GATEWAY_AUTH_MODE=none. "
                "Configure GATEWAY_AUTH_MODE=api_key or pass --allow-insecure-public to override."
            )
        candidates: list[str] = []
        if pg_password is not None:
            candidates.append(pg_password)
        if database_url is not None:
            extracted = _extract_password_from_database_url(database_url)
            if extracted is not None:
                candidates.append(extracted)
        if profile == "production" and not candidates:
            raise ValueError(
                f"Refusing {scope_label} with empty/default database password. "
                "Set a strong PG_PASSWORD."
            )
        for candidate in candidates:
            if candidate in _WEAK_DB_PASSWORDS or candidate.strip().lower() in _WEAK_DB_PASSWORDS:
                raise ValueError(
                    f"Refusing {scope_label} with default/weak database password. "
                    "Set a strong PG_PASSWORD or pass --allow-insecure-public to override."
                )
        if (
            minio_secret_key is not None
            and (profile == "production" or minio_secret_key.strip() != "")
            and (
                minio_secret_key in _WEAK_DB_PASSWORDS
                or minio_secret_key.strip().lower() in _WEAK_DB_PASSWORDS
            )
        ):
            raise ValueError(
                f"Refusing {scope_label} with default/weak MINIO_SECRET_KEY. "
                "Set a strong MINIO_SECRET_KEY or pass --allow-insecure-public to override."
            )
        if profile == "production":
            if redis_url is not None and redis_url.strip() != "":
                try:
                    parsed_redis = urlsplit(redis_url.strip())
                    _ = parsed_redis.port
                except ValueError as exc:
                    raise ValueError(
                        f"Refusing {scope_label} with invalid GATEWAY_REDIS_URL format."
                    ) from exc
                redis_scheme = (parsed_redis.scheme or "").lower()
                if redis_scheme not in {"redis", "rediss", "unix"}:
                    raise ValueError(
                        f"Refusing {scope_label} with unsupported Redis URL scheme {redis_scheme!r}."
                    )
                if redis_scheme != "unix" and not (parsed_redis.hostname or "").strip():
                    raise ValueError(
                        f"Refusing {scope_label} with missing hostname in GATEWAY_REDIS_URL."
                    )
                raw_redis_password = parsed_redis.password or ""
                redis_password = unquote(raw_redis_password)
                weak_redis_passwords = _WEAK_DB_PASSWORDS | {
                    "redis",
                    "secret",
                    "12345678",
                    "123456789",
                    "1234567890",
                    "password123",
                    "admin123",
                    "qwerty123",
                    "redis1234",
                    "changeme",
                    "changeme123",
                    "polymer_local_dev",
                    "letmein123",
                    "welcome123",
                }
                if (
                    not redis_password.strip()
                    or len(redis_password) < 8
                    or len(set(redis_password)) < 2
                    or len(set(redis_password.strip())) < 2
                    or raw_redis_password in weak_redis_passwords
                    or raw_redis_password.strip().lower() in weak_redis_passwords
                    or redis_password in weak_redis_passwords
                    or redis_password.strip().lower() in weak_redis_passwords
                ):
                    raise ValueError(
                        f"Refusing {scope_label} with unauthenticated or weak Redis URL password. "
                        "Configure a strong REDIS_PASSWORD in GATEWAY_REDIS_URL."
                    )
                if redis_scheme == "redis":
                    tls_policy = _resolve_redis_tls_policy(redis_require_tls)
                    redis_host = (parsed_redis.hostname or "").strip().lower()
                    if tls_policy == "strict":
                        raise ValueError(
                            f"Refusing {scope_label} with plaintext redis:// URL under "
                            "GATEWAY_REDIS_REQUIRE_TLS=strict. Use rediss:// (or unix://)."
                        )
                    if tls_policy == "auto" and redis_host not in _INTERNAL_REDIS_HOSTS:
                        raise ValueError(
                            f"Refusing {scope_label} with plaintext redis:// URL to non-local "
                            f"host {redis_host!r}. Use rediss:// for TLS or set "
                            "GATEWAY_REDIS_REQUIRE_TLS=false to explicitly allow plaintext."
                        )
            if (
                workers is not None
                and not isinstance(workers, bool)
                and workers > 1
                and not (redis_url is not None and redis_url.strip() != "")
            ):
                raise ValueError(
                    f"Refusing {scope_label} with workers={workers} and no GATEWAY_REDIS_URL "
                    "configured. Configure GATEWAY_REDIS_URL to enable shared rate limiting "
                    "across workers, set GATEWAY_WORKERS=1, or use "
                    "GATEWAY_DEPLOYMENT_PROFILE=local_dev for local development."
                )
            _validate_trusted_proxies(
                trusted_proxies,
                require_non_empty=is_loopback_host(host),
                scope_label=scope_label,
            )
    if auth_mode == "api_key" and has_auth_credentials is False:
        raise ValueError(
            "Refusing to start with GATEWAY_AUTH_MODE=api_key because no API keys "
            "or OIDC credentials are configured."
        )


def is_auth_exempt_path(path: str, method: str = "GET") -> bool:
    """Return True for safe GET/HEAD endpoints that bypass API-key authentication."""

    method_upper = method.upper()
    if method_upper not in {"GET", "HEAD"}:
        return False
    lowered = path.lower()
    if any(token in lowered for token in ("..", "\\", "%2e", "%2f", "%5c")):
        return False
    if path in _AUTH_EXEMPT_GET_PATHS:
        return True
    if path.startswith("/assets/"):
        return posixpath.normpath(path).startswith("/assets/")
    return False


__all__ = [
    "ANONYMOUS_PRINCIPAL",
    "CURRENT_PRINCIPAL",
    "CURRENT_REQUEST_ID",
    "VALID_ROLES",
    "ApiKeyHashAlgorithm",
    "AuthMethod",
    "AuthPolicy",
    "AuthPrincipal",
    "GatewayAuthError",
    "LazyAuthPolicy",
    "OIDCConfig",
    "RoleName",
    "enforce_current_scope",
    "enforce_project_code_scope",
    "get_current_principal",
    "get_current_request_id",
    "hash_api_key",
    "is_auth_exempt_path",
    "is_loopback_host",
    "validate_public_bind_policy",
    "verify_api_key_hash",
    "verify_jwt_token",
]
