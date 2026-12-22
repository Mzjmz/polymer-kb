"""Authentication, scope authorization, and bind-policy guardrails for the gateway.

This module performs no disk or network IO at import time. Settings and API-key
files are loaded only when :meth:`AuthPolicy.from_settings` is called.
"""

from __future__ import annotations

import hmac
import ipaddress
import json
import posixpath
import threading
from collections.abc import Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from polymer_kb.config import get_settings

RoleName = Literal["reader", "reviewer", "admin"]
AuthMode = Literal["none", "api_key"]

VALID_ROLES: frozenset[str] = frozenset({"reader", "reviewer", "admin"})
_VALID_AUTH_MODES: frozenset[str] = frozenset({"none", "api_key"})
_KEY_FIELDS: tuple[str, ...] = ("key", "api_key", "token")
_CALLER_ID_FIELDS: tuple[str, ...] = ("caller_id", "name")
_SCOPE_FIELDS: tuple[str, ...] = ("allowed_scopes", "scopes", "scope")
_WRAPPER_FIELDS: frozenset[str] = frozenset({"keys", "api_keys"})

_AUTH_EXEMPT_GET_PATHS: frozenset[str] = frozenset(
    {
        "/",
        "/healthz",
        "/docs",
        "/docs/oauth2-redirect",
        "/redoc",
        "/openapi.json",
        "/favicon.ico",
        "/explorer",
        "/catalog",
        "/integrations",
    }
)


@dataclass(frozen=True, slots=True)
class AuthPrincipal:
    """Resolved caller identity and scope permissions."""

    caller_id: str
    role: RoleName = "reader"
    allowed_scopes: frozenset[str] = frozenset({"public"})
    authenticated: bool = False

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


def _parse_key_entry(
    entry: Any,
    *,
    source: str,
    default_key: str | None = None,
    default_caller_id: str | None = None,
) -> tuple[str, AuthPrincipal]:
    if not isinstance(entry, Mapping):
        raise ValueError(  # noqa: TRY004 - public contract expects ValueError for malformed config
            f"Invalid API key entry in {source}: expected mapping."
        )

    has_key, raw_key = _first_present(entry, _KEY_FIELDS)
    if has_key:
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ValueError(f"Empty or invalid API key in {source}.")
        key = raw_key.strip()
    elif default_key is not None and default_key.strip():
        key = default_key.strip()
    else:
        raise ValueError(f"Missing API key field in {source}.")

    has_caller, raw_caller = _first_present(entry, _CALLER_ID_FIELDS)
    if has_caller and raw_caller is not None:
        if not isinstance(raw_caller, str) or not raw_caller.strip():
            raise ValueError(f"Empty or invalid caller_id in {source}.")
        caller_id = raw_caller.strip()
    elif default_caller_id is not None and default_caller_id.strip():
        caller_id = default_caller_id.strip()
    else:
        raise ValueError(f"Missing caller_id in {source}.")

    role = _parse_role(entry.get("role"), source=source)
    allowed_scopes = _parse_allowed_scopes(entry, source=source)
    return key, AuthPrincipal(
        caller_id=caller_id,
        role=role,
        allowed_scopes=allowed_scopes,
        authenticated=True,
    )


def _parse_key_list(items: Any, *, source: str) -> list[tuple[str, AuthPrincipal]]:
    if not isinstance(items, (list, tuple)):
        raise ValueError(  # noqa: TRY004 - public contract expects ValueError for malformed config
            f"Invalid API key collection in {source}: expected list."
        )
    parsed: list[tuple[str, AuthPrincipal]] = []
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


def _parse_key_document(payload: Any, *, source: str) -> list[tuple[str, AuthPrincipal]]:
    if isinstance(payload, (list, tuple)):
        return _parse_key_list(payload, source=source)

    if not isinstance(payload, Mapping):
        raise ValueError(  # noqa: TRY004 - public contract expects ValueError for malformed config
            f"Malformed API keys payload in {source}: expected list or object."
        )

    keys_present = {k for k in payload if isinstance(k, str)}
    if keys_present and keys_present <= _WRAPPER_FIELDS:
        parsed: list[tuple[str, AuthPrincipal]] = []
        for field in ("keys", "api_keys"):
            if field in payload:
                parsed.extend(_parse_key_list(payload[field], source=f"{source}.{field}"))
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
        if has_inner_key:
            # Named dict: {"alice": {"key": "pk-1", "allowed_scopes": ["public"]}}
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


def _extract_auth_token(headers: Mapping[str, str]) -> str | None:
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

    return bearer_token if bearer_token is not None else x_api_key


class AuthPolicy:
    """Immutable authentication and scope policy for gateway requests."""

    __slots__ = ("mode", "principals_by_key")

    def __init__(
        self,
        *,
        mode: AuthMode,
        principals_by_key: Mapping[str, AuthPrincipal] | None = None,
    ) -> None:
        if mode not in _VALID_AUTH_MODES:
            raise ValueError(
                f"Invalid gateway auth mode {mode!r}; expected one of {sorted(_VALID_AUTH_MODES)}."
            )
        self.mode: AuthMode = mode
        self.principals_by_key: Mapping[str, AuthPrincipal] = MappingProxyType(
            dict(principals_by_key or {})
        )

    @classmethod
    def from_settings(
        cls,
        settings: Any | None = None,
        *,
        auth_mode: AuthMode | None = None,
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

        def _register(entries: list[tuple[str, AuthPrincipal]], source: str) -> None:
            for key, principal in entries:
                if key in principals_by_key:
                    raise ValueError(f"Duplicate API key configured in {source}.")
                principals_by_key[key] = principal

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

        return cls(mode="api_key", principals_by_key=principals_by_key)

    def authenticate_headers(self, headers: Mapping[str, str]) -> AuthPrincipal:
        """Authenticate request headers and return the resolved principal."""

        if self.mode == "none":
            return ANONYMOUS_PRINCIPAL

        token = _extract_auth_token(headers)
        if not token:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing or invalid API key.")

        token_bytes = token.encode("utf-8")
        matched: AuthPrincipal | None = None
        for configured_key, principal in self.principals_by_key.items():
            if hmac.compare_digest(token_bytes, configured_key.encode("utf-8")):
                matched = principal

        if matched is None:
            raise GatewayAuthError(401, "UNAUTHORIZED", "Missing or invalid API key.")
        return matched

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


def validate_public_bind_policy(
    *,
    host: str,
    auth_mode: str,
    allow_insecure_public_bind: bool = False,
) -> None:
    """Reject non-loopback binds with auth disabled unless explicitly overridden."""

    if not is_loopback_host(host) and auth_mode == "none" and not allow_insecure_public_bind:
        raise ValueError(
            f"Refusing non-loopback bind to {host!r} with GATEWAY_AUTH_MODE=none. "
            "Configure GATEWAY_AUTH_MODE=api_key or pass --allow-insecure-public to override."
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
    "AuthPolicy",
    "AuthPrincipal",
    "GatewayAuthError",
    "LazyAuthPolicy",
    "RoleName",
    "enforce_current_scope",
    "enforce_project_code_scope",
    "get_current_principal",
    "get_current_request_id",
    "is_auth_exempt_path",
    "is_loopback_host",
    "validate_public_bind_policy",
]
