"""Test-standard family and specimen-code normalization (PRD §3.2 / §3.5)."""

from __future__ import annotations

import re
from typing import NamedTuple

_ISO_RE = re.compile(
    r"""
    ^\s*ISO[\s-]*
    (?P<num>\d+)
    (?P<parts>(?:-\d+|/-?\d+)*)
    (?:/(?P<slash>[A-Za-z0-9]+))?
    (?:/(?P<speed>\d+(?:\.\d+)?))?
    (?:\s*\(\s*(?P<paren>[A-Za-z0-9]+)\s*\))?
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)
_ASTM_RE = re.compile(
    r"^\s*ASTM\s*D\s*(?P<num>\d+)(?:\s+Type\s+(?P<kind>[A-Za-z0-9]+))?\s*$",
    re.IGNORECASE,
)
_UL_RE = re.compile(r"^\s*UL\s*-?\s*94\s*$", re.IGNORECASE)
_IEC_RE = re.compile(
    r"^\s*IEC\s*(?P<num>\d+)(?P<rest>(?:-\d+)*)\s*$",
    re.IGNORECASE,
)


class NormalizedStandard(NamedTuple):
    """Normalized standard identity. Empty input yields null family and specimen."""

    raw: str | None
    family: str | None
    specimen_code: str | None


def normalize_test_standard(raw: str | None) -> NormalizedStandard:
    """Collapse a raw standard citation to ``(family, specimen_code)``.

    Part numbers stay out of the family (``ISO 527-2`` → ``ISO 527``). Specimen
    codes such as ``1A`` and ``1B`` stay distinct. Blank input returns
    ``(None, None)`` for the family and specimen.
    """

    if raw is None or not str(raw).strip():
        preserved = None if raw is None else raw
        return NormalizedStandard(preserved, None, None)

    text = " ".join(str(raw).split())
    if _UL_RE.fullmatch(text):
        return NormalizedStandard(text, "UL 94", None)

    astm = _ASTM_RE.fullmatch(text)
    if astm is not None:
        specimen = None
        if astm.group("kind"):
            specimen = f"Type {astm.group('kind').upper()}"
        return NormalizedStandard(text, f"ASTM D{astm.group('num')}", specimen)

    iec = _IEC_RE.fullmatch(text)
    if iec is not None:
        return NormalizedStandard(text, f"IEC {iec.group('num')}", None)

    iso = _ISO_RE.fullmatch(text)
    if iso is not None:
        specimen = iso.group("paren") or iso.group("slash")
        return NormalizedStandard(text, f"ISO {iso.group('num')}", specimen)

    return NormalizedStandard(text, text, None)
