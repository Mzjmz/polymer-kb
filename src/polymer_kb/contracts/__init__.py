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
from polymer_kb.contracts.taxonomy import (
    TAXONOMY_NODES,
    TaxonomyNode,
    TaxonomyTier,
    expand_taxonomy_terms,
    resolve_taxonomy_analogies,
)

__all__ = [
    "ACTIVE_EGRESS_SCOPE",
    "AUTHORITY_TIER_RANK",
    "MAX_SCOPE_TAG_LEN",
    "TAXONOMY_NODES",
    "AuthorityTier",
    "PrivateEgressBlockedError",
    "PrivateEgressPolicy",
    "TaxonomyNode",
    "TaxonomyTier",
    "derive_authority_tier",
    "egress_scope_context",
    "enforce_private_egress_policy",
    "expand_taxonomy_terms",
    "normalize_project_code",
    "parse_allowlist_hosts",
    "project_scope_tag",
    "resolve_private_egress_policy",
    "resolve_taxonomy_analogies",
    "validate_scope_tag",
]
