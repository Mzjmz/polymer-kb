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
    (?::\d{4})?
    (?:\s*\(\s*(?P<paren>[A-Za-z0-9]+)\s*\))?
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)
# DIN EN ISO / EN ISO / DIN ISO adopt the underlying ISO standard directly,
# so they unify to ``ISO <num>`` to enable cross-region test equivalence.
_ADOPTED_ISO_RE = re.compile(
    r"""
    ^\s*(?:DIN\s+)?(?:EN\s+)?ISO[\s-]*
    (?P<num>\d+)
    (?P<parts>(?:-\d+|/-?\d+)*)
    (?:/(?P<slash>[A-Za-z0-9]+))?
    (?:/(?P<speed>\d+(?:\.\d+)?))?
    (?::\d{4})?
    (?:\s*\(\s*(?P<paren>[A-Za-z0-9]+)\s*\))?
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)
_ASTM_RE = re.compile(
    r"""
    ^\s*ASTM\s*D\s*(?P<num>\d+)
    (?:-\d{2,4}[A-Za-z]?(?:[eEε]\d+)?)?
    (?:\s*\(\s*\d{4}\s*\)(?:[eEε]\d+)?)?
    (?:\s+Type\s+(?P<kind>[A-Za-z0-9]+))?
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)
_UL_RE = re.compile(r"^\s*UL\s*-?\s*94\s*$", re.IGNORECASE)
_IEC_RE = re.compile(
    r"^\s*IEC\s*(?P<num>\d+)(?P<rest>(?:-\d+)*)(?::\d{4})?\s*$",
    re.IGNORECASE,
)
# Bare EN 60112 / EN 60695 and DIN EN 60695 adopt the IEC standard directly,
# preserving 60695 sub-parts (e.g. -2-11/-2-12/-2-13).
# DIN EN 60112 is intentionally left to _EN_RE so existing corpus test expectations stay intact.
_EN_IEC_ADOPT_RE = re.compile(
    r"^\s*(?:EN\s*(?P<num>60112|60695)|DIN\s+EN\s*(?P<din_num>60695))(?P<rest>(?:-\d+)*)(?::\d{4})?\s*$",
    re.IGNORECASE,
)
# Sub-part-sensitive families where distinct parts measure physically different protocols.
_ISO_SUBPART_FAMILIES = frozenset({"1133", "60695"})
_IEC_SUBPART_FAMILIES = frozenset({"60695"})
_GB_RE = re.compile(
    r"""
    ^\s*(?P<prefix>GB(?:\s*/\s*T)?)\s*
    (?P<num>\d+)
    (?:\.\d+)?
    (?:[-:]\d+)*
    (?:/(?P<slash>[A-Za-z0-9]+))?
    (?:\s*\(\s*(?P<paren>[A-Za-z0-9]+)\s*\))?
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)
_JIS_RE = re.compile(
    r"""
    ^\s*JIS\s*
    (?P<letter>[A-Z])\s*
    (?P<num>\d+)
    (?:[-:]\d+)*
    (?:\s*\(\s*(?P<paren>[A-Za-z0-9]+)\s*\))?
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)
# DIN EN <N> adopts EN <N> and normalizes to ``EN <N>``; standalone DIN <N>
# retains ``DIN <N>``.
_EN_RE = re.compile(
    r"""
    ^\s*(?:DIN\s+)?EN\s*
    (?P<num>\d+)
    (?:[-:]\d+)*
    (?:\s*\(\s*(?P<paren>[A-Za-z0-9]+)\s*\))?
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)
_DIN_RE = re.compile(
    r"""
    ^\s*DIN\s*
    (?P<num>\d+)
    (?:[-:]\d+)*
    (?:\s*\(\s*(?P<paren>[A-Za-z0-9]+)\s*\))?
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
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
        num = iec.group("num")
        rest = iec.group("rest") or ""
        if num in _IEC_SUBPART_FAMILIES and rest:
            return NormalizedStandard(text, f"IEC {num}{rest}", None)
        return NormalizedStandard(text, f"IEC {num}", None)

    en_iec = _EN_IEC_ADOPT_RE.fullmatch(text)
    if en_iec is not None:
        num = en_iec.group("num") or en_iec.group("din_num")
        rest = en_iec.group("rest") or ""
        if num in _IEC_SUBPART_FAMILIES and rest:
            return NormalizedStandard(text, f"IEC {num}{rest}", None)
        return NormalizedStandard(text, f"IEC {num}", None)

    iso = _ISO_RE.fullmatch(text)
    if iso is not None:
        num = iso.group("num")
        parts = iso.group("parts") or ""
        specimen = iso.group("paren") or iso.group("slash")
        if num in _ISO_SUBPART_FAMILIES and re.fullmatch(r"(?:-\d+)+", parts):
            return NormalizedStandard(text, f"ISO {num}{parts}", specimen)
        return NormalizedStandard(text, f"ISO {num}", specimen)

    adopted_iso = _ADOPTED_ISO_RE.fullmatch(text)
    if adopted_iso is not None:
        num = adopted_iso.group("num")
        parts = adopted_iso.group("parts") or ""
        specimen = adopted_iso.group("paren") or adopted_iso.group("slash")
        if num in _ISO_SUBPART_FAMILIES and re.fullmatch(r"(?:-\d+)+", parts):
            return NormalizedStandard(text, f"ISO {num}{parts}", specimen)
        return NormalizedStandard(text, f"ISO {num}", specimen)

    gb = _GB_RE.fullmatch(text)
    if gb is not None:
        prefix = "GB/T" if "/" in gb.group("prefix") else "GB"
        specimen = gb.group("paren") or gb.group("slash")
        return NormalizedStandard(text, f"{prefix} {gb.group('num')}", specimen)

    jis = _JIS_RE.fullmatch(text)
    if jis is not None:
        return NormalizedStandard(
            text,
            f"JIS {jis.group('letter').upper()} {jis.group('num')}",
            jis.group("paren"),
        )

    en = _EN_RE.fullmatch(text)
    if en is not None:
        return NormalizedStandard(text, f"EN {en.group('num')}", en.group("paren"))

    din = _DIN_RE.fullmatch(text)
    if din is not None:
        return NormalizedStandard(text, f"DIN {din.group('num')}", din.group("paren"))

    return NormalizedStandard(text, text, None)
