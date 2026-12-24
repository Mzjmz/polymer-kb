"""Canonical polymer-family codes shared by ingestion, query, and eval."""

from __future__ import annotations

import re
from typing import Literal

PolymerFamily = Literal[
    "PA66",
    "PC",
    "EPOXY",
    "MULTI",
    "PA6",
    "PLA",
    "PEEK",
    "TPU",
    "PU",
    "PSU",
    "PBAT",
    "PET",
    "PE",
    "PP",
    "PI",
    "PDMS",
    "PVDF",
]

POLYMER_FAMILIES: frozenset[str] = frozenset(
    {
        "PA66",
        "PC",
        "EPOXY",
        "MULTI",
        "PA6",
        "PLA",
        "PEEK",
        "TPU",
        "PU",
        "PSU",
        "PBAT",
        "PET",
        "PE",
        "PP",
        "PI",
        "PDMS",
        "PVDF",
    }
)


def _bounded(inner: str) -> str:
    return rf"(?<![A-Za-z0-9])(?:{inner})(?![A-Za-z0-9])"


_SUBFAMILY_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            rf"聚醚砜|polyethersulfone|{_bounded(r'PES')}",
            re.IGNORECASE,
        ),
        "PES",
    ),
    (
        re.compile(
            rf"聚苯砜|polyphenylsulfone|{_bounded(r'PPSU')}",
            re.IGNORECASE,
        ),
        "PPSU",
    ),
    (
        re.compile(
            rf"聚砜|polysulfone|{_bounded(r'PSU')}",
            re.IGNORECASE,
        ),
        "PSU",
    ),
)

# Specific tokens precede the broad resin they would otherwise swallow.
_FAMILY_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            rf"尼龙\s*6[.,]?6|聚酰胺\s*6[.,]?6|nylon\s*6[.,]?6|polyamide\s*6[.,]?6|{_bounded(r'PA\s*6[.,]?6')}",
            re.IGNORECASE,
        ),
        "PA66",
    ),
    (
        re.compile(
            rf"热塑性聚氨酯|{_bounded(r'TPU')}",
            re.IGNORECASE,
        ),
        "TPU",
    ),
    (
        re.compile(
            rf"聚氨酯|polyurethane|{_bounded(r'PU')}",
            re.IGNORECASE,
        ),
        "PU",
    ),
    (re.compile(_bounded(r"PBAT"), re.IGNORECASE), "PBAT"),
    (
        re.compile(
            rf"聚乳酸|{_bounded(r'PLLA|PDLA|PLA')}",
            re.IGNORECASE,
        ),
        "PLA",
    ),
    (
        re.compile(
            rf"聚醚醚酮|{_bounded(r'PEEK')}",
            re.IGNORECASE,
        ),
        "PEEK",
    ),
    (
        re.compile(
            rf"聚砜|polysulfone|{_bounded(r'PSU')}",
            re.IGNORECASE,
        ),
        "PSU",
    ),
    (
        re.compile(
            rf"聚偏氟乙烯|{_bounded(r'PVDF')}",
            re.IGNORECASE,
        ),
        "PVDF",
    ),
    (
        re.compile(
            rf"硅橡胶|{_bounded(r'polysiloxane|silicone|PDMS')}",
            re.IGNORECASE,
        ),
        "PDMS",
    ),
    (
        re.compile(
            rf"聚酰亚胺|polyimide|{_bounded(r'PI')}",
            re.IGNORECASE,
        ),
        "PI",
    ),
    (
        re.compile(
            rf"聚对苯二甲酸乙二醇酯|{_bounded(r'rPET|PET')}",
            re.IGNORECASE,
        ),
        "PET",
    ),
    (
        re.compile(
            rf"聚乙烯|polyethylene|{_bounded(r'LLDPE|UHMWPE|HDPE|LDPE|PE(?!EK|S|T)')}",
            re.IGNORECASE,
        ),
        "PE",
    ),
    (
        re.compile(
            rf"聚丙烯|polypropylene|{_bounded(r'PP(?!O|S)')}",
            re.IGNORECASE,
        ),
        "PP",
    ),
    (
        re.compile(
            rf"尼龙\s*6(?![.,]?6)|聚酰胺\s*6(?![.,]?6)|nylon\s*6(?![.,]?6)|polyamide\s*6(?![.,]?6)|"
            rf"{_bounded(r'PA\s*6(?![.,]?6)')}",
            re.IGNORECASE,
        ),
        "PA6",
    ),
    (
        re.compile(
            rf"聚碳酸酯|polycarbonate|{_bounded(r'PC')}",
            re.IGNORECASE,
        ),
        "PC",
    ),
    (
        re.compile(
            rf"环氧|epoxy|{_bounded(r'EPOXY')}",
            re.IGNORECASE,
        ),
        "EPOXY",
    ),
)


def detect_polymer_subfamily(title: str, file_name: str = "") -> str | None:
    """Detect distinct sulfone sub-families without collapsing them into ``PSU``.

    Returns ``"PES"`` for polyethersulfone, ``"PPSU"`` for polyphenylsulfone,
    ``"PSU"`` for polysulfone, or ``None`` when no sulfone sub-family matches.
    """

    text = f"{title}\n{file_name}"
    for pattern, subfamily in _SUBFAMILY_RULES:
        if pattern.search(text):
            return subfamily
    return None


def infer_polymer_family(
    title: str,
    file_name: str = "",
    *,
    allow_superfamily_fallback: bool = False,
) -> str:
    """Classify a Chinese or English title into one code in ``POLYMER_FAMILIES``.

    The first matching rule wins, so ``PA66`` beats ``PA6``, ``TPU`` beats
    ``PU``, and ``PC`` beats ``EPOXY`` when a blend title names both. A token
    such as ``PCSPEC`` is not ``PC``. ``PA6.6`` / ``PA 6,6`` / ``nylon 6.6``
    classify as ``PA66`` rather than ``PA6``. ``PES`` / ``polyethersulfone``
    are NOT silently collapsed into ``PSU`` unless
    ``allow_superfamily_fallback=True``. Unknown resin text is ``MULTI``.
    """

    text = f"{title}\n{file_name}"
    for pattern, family in _FAMILY_RULES:
        if pattern.search(text):
            return family
    if allow_superfamily_fallback:
        subfamily = detect_polymer_subfamily(title, file_name)
        if subfamily in {"PES", "PPSU", "PSU"}:
            return "PSU"
    return "MULTI"
