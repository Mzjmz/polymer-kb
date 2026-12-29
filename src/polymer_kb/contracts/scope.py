"""Scope tag normalization and validation contracts (zero internal deps)."""

from __future__ import annotations

import re

MAX_SCOPE_TAG_LEN = 64
_PROJECT_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")
_GENERAL_SCOPE_TAG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9:._-]{0,63}$")


def normalize_project_code(project_code: str) -> str:
    """Normalize and validate a project code matching ``^[a-z0-9][a-z0-9_-]{1,47}$``."""

    normalized = re.sub(r"\s+", "_", project_code.strip().lower())
    if not _PROJECT_CODE_RE.fullmatch(normalized):
        raise ValueError(
            f"invalid project_code {project_code!r}: normalized {normalized!r} "
            "must match ^[a-z0-9][a-z0-9_-]{1,47}$"
        )
    return normalized


def project_scope_tag(project_code: str) -> str:
    """Return the isolated ``scope_tag`` for a project (guaranteed <= 56 chars)."""

    return f"project:{normalize_project_code(project_code)}"


def validate_scope_tag(scope_tag: str) -> str:
    """Validate and return a canonical ``scope_tag`` string.

    Accepts ``"public"``, ``"project:<code>"`` (where ``<code>`` matches
    ``^[a-z0-9][a-z0-9_-]{1,47}$``), and simple non-project scope identifiers
    matching ``^[A-Za-z0-9][A-Za-z0-9:._-]{0,63}$``.
    """

    if not isinstance(scope_tag, str):
        raise TypeError(f"invalid scope_tag type {type(scope_tag).__name__}: expected str")
    if "\x00" in scope_tag:
        raise ValueError("invalid scope_tag: must not contain NUL bytes")
    cleaned = scope_tag.strip()
    if not cleaned:
        raise ValueError("invalid scope_tag: must not be blank")
    if len(cleaned) > MAX_SCOPE_TAG_LEN:
        raise ValueError(
            f"invalid scope_tag {scope_tag!r}: length {len(cleaned)} exceeds {MAX_SCOPE_TAG_LEN}"
        )
    if cleaned == "public":
        return "public"
    if cleaned.startswith("project:"):
        code = cleaned[len("project:") :]
        if not _PROJECT_CODE_RE.fullmatch(code):
            raise ValueError(
                f"invalid project scope_tag {scope_tag!r}: project code {code!r} "
                "must match ^[a-z0-9][a-z0-9_-]{1,47}$"
            )
        return cleaned
    if not _GENERAL_SCOPE_TAG_RE.fullmatch(cleaned):
        raise ValueError(
            f"invalid scope_tag {scope_tag!r}: must match ^[A-Za-z0-9][A-Za-z0-9:._-]{{0,63}}$"
        )
    return cleaned
