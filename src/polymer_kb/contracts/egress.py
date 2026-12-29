"""Private-scope outbound egress policy contracts (zero internal deps)."""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

PrivateEgressPolicy = Literal["block", "allowlist", "dev_allow"]
_VALID_POLICIES = frozenset({"block", "allowlist", "dev_allow"})
_SPLIT_RE = re.compile(r"[,\s]+")

ACTIVE_EGRESS_SCOPE: ContextVar[str | None] = ContextVar(
    "polymer_kb_egress_scope",
    default=None,
)

_WARNED_LOCK = threading.Lock()
_WARNED_DEV_ALLOW_KEYS: set[tuple[str, str]] = set()


class PrivateEgressBlockedError(PermissionError):
    """Raised when a non-public outbound request is denied by egress policy."""

    def __init__(
        self,
        message: str = "",
        *,
        provider: str = "external_api",
        scope_tag: str | None = None,
        target_host: str = "",
        policy: str = "block",
    ) -> None:
        self.provider = provider
        self.scope_tag = scope_tag
        self.target_host = target_host
        self.policy = policy
        if not message:
            message = (
                f"Private egress blocked for provider={provider!r}, "
                f"scope_tag={scope_tag!r}, target_host={target_host!r}, "
                f"policy={policy!r}."
            )
        super().__init__(message)


@contextmanager
def egress_scope_context(scope_tag: str | None) -> Iterator[str | None]:
    """Bind ``scope_tag`` as the active egress scope for the current context."""

    token = ACTIVE_EGRESS_SCOPE.set(scope_tag)
    try:
        yield scope_tag
    finally:
        ACTIVE_EGRESS_SCOPE.reset(token)


def parse_allowlist_hosts(raw: str | Sequence[str] | None) -> tuple[str, ...]:
    """Parse allowlisted hostnames from a comma/whitespace string or sequence."""

    if raw is None:
        return ()
    tokens: list[str]
    if isinstance(raw, str):
        tokens = _SPLIT_RE.split(raw)
    else:
        tokens = []
        for item in raw:
            if item is None:
                continue
            tokens.extend(_SPLIT_RE.split(str(item)))

    cleaned: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        host = token.strip().lower()
        if not host or host in seen:
            continue
        seen.add(host)
        cleaned.append(host)
    return tuple(cleaned)


def resolve_private_egress_policy(
    configured: str | None,
    deployment_profile: str = "local_dev",
) -> PrivateEgressPolicy:
    """Resolve effective egress policy from explicit config and deployment profile."""

    if configured is not None:
        cleaned = configured.strip().lower()
        if cleaned:
            if cleaned not in _VALID_POLICIES:
                raise ValueError(
                    f"invalid private egress policy {configured!r}: "
                    "expected 'block', 'allowlist', or 'dev_allow'"
                )
            return cleaned  # type: ignore[return-value]

    profile = (deployment_profile or "local_dev").strip().lower()
    if profile == "production":
        return "allowlist"
    return "dev_allow"


def _warn_once_dev_allow(provider_name: str, scope_tag: str) -> None:
    key = (provider_name, scope_tag)
    with _WARNED_LOCK:
        if key in _WARNED_DEV_ALLOW_KEYS:
            return
        _WARNED_DEV_ALLOW_KEYS.add(key)
    logger.warning(
        "Private egress allowed under dev_allow policy: provider=%s scope_tag=%s",
        provider_name,
        scope_tag,
    )


def enforce_private_egress_policy(
    url: str,
    *,
    scope_tag: str | None,
    policy: str | None,
    allowlist_hosts: Sequence[str] | str = (),
    provider_name: str = "external_api",
    deployment_profile: str = "local_dev",
) -> None:
    """Enforce three-state private egress policy (fail-closed on unknown scope)."""

    effective_policy = resolve_private_egress_policy(policy, deployment_profile)

    if scope_tag == "public":
        return

    if effective_policy == "dev_allow":
        if isinstance(scope_tag, str) and scope_tag.startswith("project:"):
            _warn_once_dev_allow(provider_name, scope_tag)
        return

    target_host = (urlsplit(url or "").hostname or "").strip().lower()

    if effective_policy == "block":
        raise PrivateEgressBlockedError(
            provider=provider_name,
            scope_tag=scope_tag,
            target_host=target_host,
            policy=effective_policy,
        )

    # effective_policy == "allowlist" (fail-closed when scope_tag is None or non-public)
    allowed = parse_allowlist_hosts(allowlist_hosts)
    if target_host and target_host in allowed:
        return

    raise PrivateEgressBlockedError(
        provider=provider_name,
        scope_tag=scope_tag,
        target_host=target_host,
        policy=effective_policy,
    )
