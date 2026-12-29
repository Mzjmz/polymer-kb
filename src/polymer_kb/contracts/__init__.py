"""Zero-reverse-dependency shared contracts for Polymer-KB."""

from __future__ import annotations

from polymer_kb.contracts.authority import (
    AUTHORITY_TIER_RANK,
    AuthorityTier,
    derive_authority_tier,
)
from polymer_kb.contracts.egress import (
    ACTIVE_EGRESS_SCOPE,
    PrivateEgressBlockedError,
    PrivateEgressPolicy,
    egress_scope_context,
    enforce_private_egress_policy,
    parse_allowlist_hosts,
    resolve_private_egress_policy,
)
from polymer_kb.contracts.scope import (
    MAX_SCOPE_TAG_LEN,
    normalize_project_code,
    project_scope_tag,
    validate_scope_tag,
)

__all__ = [
    "ACTIVE_EGRESS_SCOPE",
    "AUTHORITY_TIER_RANK",
    "MAX_SCOPE_TAG_LEN",
    "AuthorityTier",
    "PrivateEgressBlockedError",
    "PrivateEgressPolicy",
    "derive_authority_tier",
    "egress_scope_context",
    "enforce_private_egress_policy",
    "normalize_project_code",
    "parse_allowlist_hosts",
    "project_scope_tag",
    "resolve_private_egress_policy",
    "validate_scope_tag",
]
