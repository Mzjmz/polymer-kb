"""Evidence authority tier contracts (zero internal deps)."""

from __future__ import annotations

from typing import Literal

AuthorityTier = Literal[
    "expert_verified",
    "tds_standard",
    "lab_internal_project",
    "peer_reviewed_paper",
    "patent_disclosure",
    "unverified_other",
]

AUTHORITY_TIER_RANK: dict[str, int] = {
    "expert_verified": 0,
    "tds_standard": 1,
    "lab_internal_project": 2,
    "peer_reviewed_paper": 3,
    "patent_disclosure": 4,
    "unverified_other": 5,
}


def derive_authority_tier(
    doc_type: str | None,
    trust_level: str | None,
    scope_tag: str | None = "public",
) -> AuthorityTier:
    """Derive canonical authority tier for a document/property evidence record."""

    norm_trust = (trust_level or "").strip().lower()
    if norm_trust == "expert_verified":
        return "expert_verified"

    norm_doc = (doc_type or "").strip().upper()
    norm_scope = (scope_tag or "").strip().lower()

    if norm_doc in {"LAB_EXPERIMENT", "PROJECT_REPORT"} and norm_scope.startswith("project:"):
        return "lab_internal_project"
    if norm_doc == "TDS":
        return "tds_standard"
    if norm_doc == "PAPER":
        return "peer_reviewed_paper"
    if norm_doc == "PATENT":
        return "patent_disclosure"
    return "unverified_other"
