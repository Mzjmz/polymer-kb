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
    "PPA",
    "PPS",
    "LCP",
    "PEI",
    "ABS",
    "POM",
    "PBT",
    "PA12",
    "PA11",
    "PA46",
    "PA612",
    "PA9T",
    "PA10T",
    "PES",
    "PPSU",
    "PMMA",
    "PTFE",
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
        "PPA",
        "PPS",
        "LCP",
        "PEI",
        "ABS",
        "POM",
        "PBT",
        "PA12",
        "PA11",
        "PA46",
        "PA612",
        "PA9T",
        "PA10T",
        "PES",
        "PPSU",
        "PMMA",
        "PTFE",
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
_ALLOY_TOKEN_ALT = (
    r"PA\s*6[.,/\-]?12|PA\s*10T|PA\s*9T|PA\s*6[.,/\-]?6|PA\s*4[.,/\-]?6|PA\s*12|PA\s*11|PA\s*6|"
    r"PPA|PPSU|PES|PSU|PPS|TPU|PU|PBAT|PBT|PLA|PEEK|PEI|LCP|ABS|ASA|POM|PMMA|PTFE|PVDF|PVC|"
    r"PDMS|PI|PET|HDPE|LDPE|LLDPE|UHMWPE|PE|PP|PC|PS|EPOXY|SAN|HIPS|PPE|PPO|SEBS|EPDM|EVA"
)
_ALLOY_ZH_TOKEN_ALT = (
    r"聚酰胺\s*6[.,/\-]?12|尼龙\s*6[.,/\-]?12|"
    r"聚酰胺\s*10T|尼龙\s*10T|"
    r"聚酰胺\s*9T|尼龙\s*9T|"
    r"聚酰胺\s*6[.,/\-]?6|尼龙\s*6[.,/\-]?6|"
    r"聚酰胺\s*4[.,/\-]?6|尼龙\s*4[.,/\-]?6|"
    r"聚酰胺\s*12|尼龙\s*12|"
    r"聚酰胺\s*11|尼龙\s*11|"
    r"聚酰胺\s*6|尼龙\s*6|"
    r"聚邻苯二甲酰胺|聚苯砜|聚醚砜|聚砜|聚苯硫醚|热塑性聚氨酯|聚氨酯|"
    r"聚对苯二甲酸[-‐‑\s]?己二酸丁二醇酯|聚对苯二甲酸丁二醇酯|聚对苯二甲酸乙二醇酯|"
    r"聚乳酸|聚醚醚酮|聚醚酰亚胺|聚甲醛|聚甲基丙烯酸甲酯|聚四氟乙烯|聚偏氟乙烯|"
    r"聚二甲基硅氧烷|聚酰亚胺|聚丙烯|聚乙烯|聚氯乙烯|聚苯乙烯|聚碳酸酯|聚苯醚|丙烯腈[-‐‑\s]?丁二烯[-‐‑\s]?苯乙烯共聚物|丙烯腈[-‐‑\s]?丁二烯共聚物|环氧(?:树脂)?"
)
_ALLOY_MEMBER_ALT = rf"(?:{_ALLOY_ZH_TOKEN_ALT}|{_ALLOY_TOKEN_ALT})"
_ALLOY_RE = re.compile(
    rf"(?<![A-Za-z0-9])(?P<left>{_ALLOY_TOKEN_ALT})\s*[/+\-]\s*(?P<right>{_ALLOY_TOKEN_ALT})(?![A-Za-z0-9])"
)
_ALLOY_ZH_SEP_RE = re.compile(
    rf"(?<![A-Za-z0-9])(?P<left>{_ALLOY_MEMBER_ALT})\s*[/+＋\-]\s*(?P<right>{_ALLOY_MEMBER_ALT})(?![A-Za-z0-9])"
)
_ALLOY_ZH_BLEND_RE = re.compile(
    rf"(?<![A-Za-z0-9])(?P<left>{_ALLOY_MEMBER_ALT})\s*(?:与|和|及|跟)\s*(?P<right>{_ALLOY_MEMBER_ALT})"
    r"(?:\s*(?:的)?\s*(?:共混(?:物|改性)?|合金|复配|blend|alloy))",
    re.IGNORECASE,
)
_ALLOY_ZH_CANON_MAP: dict[str, str] = {
    "尼龙612": "PA612",
    "聚酰胺612": "PA612",
    "尼龙10T": "PA10T",
    "聚酰胺10T": "PA10T",
    "尼龙9T": "PA9T",
    "聚酰胺9T": "PA9T",
    "尼龙66": "PA66",
    "聚酰胺66": "PA66",
    "尼龙46": "PA46",
    "聚酰胺46": "PA46",
    "尼龙12": "PA12",
    "聚酰胺12": "PA12",
    "尼龙11": "PA11",
    "聚酰胺11": "PA11",
    "尼龙6": "PA6",
    "聚酰胺6": "PA6",
    "聚邻苯二甲酰胺": "PPA",
    "聚苯砜": "PPSU",
    "聚醚砜": "PES",
    "聚砜": "PSU",
    "聚苯硫醚": "PPS",
    "热塑性聚氨酯": "TPU",
    "聚氨酯": "PU",
    "聚对苯二甲酸己二酸丁二醇酯": "PBAT",
    "聚对苯二甲酸丁二醇酯": "PBT",
    "聚对苯二甲酸乙二醇酯": "PET",
    "聚乳酸": "PLA",
    "聚醚醚酮": "PEEK",
    "聚醚酰亚胺": "PEI",
    "聚甲醛": "POM",
    "聚甲基丙烯酸甲酯": "PMMA",
    "聚四氟乙烯": "PTFE",
    "聚偏氟乙烯": "PVDF",
    "聚二甲基硅氧烷": "PDMS",
    "聚酰亚胺": "PI",
    "聚丙烯": "PP",
    "聚乙烯": "PE",
    "聚氯乙烯": "PVC",
    "聚苯乙烯": "PS",
    "聚碳酸酯": "PC",
    "聚苯醚": "PPE",
    "丙烯腈丁二烯苯乙烯共聚物": "ABS",
    "丙烯腈丁二烯共聚物": "NBR",
    "环氧树脂": "EPOXY",
    "环氧": "EPOXY",
}


def _canonical_alloy_member(token: str) -> str:
    compact = re.sub(r"[\s.,/\-‐‑]+", "", token).upper()
    if compact in _ALLOY_ZH_CANON_MAP:
        return _ALLOY_ZH_CANON_MAP[compact]
    if compact in {"HDPE", "LDPE", "LLDPE", "UHMWPE"}:
        return "PE"
    if compact in {"PPO", "PPE"}:
        return "PPE"
    return compact


_FAMILY_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            rf"尼龙\s*6[.,/\-]?12|聚酰胺\s*6[.,/\-]?12|nylon\s*6[.,/\-]?12|polyamide\s*6[.,/\-]?12|{_bounded(r'(?-i:PA)[\s\-]*6[.,/\-]?12')}",
            re.IGNORECASE,
        ),
        "PA612",
    ),
    (
        re.compile(
            rf"尼龙\s*10T|聚酰胺\s*10T|nylon\s*10T|polyamide\s*10T|{_bounded(r'(?-i:PA)[\s\-]*10(?-i:T)')}",
            re.IGNORECASE,
        ),
        "PA10T",
    ),
    (
        re.compile(
            rf"尼龙\s*9T|聚酰胺\s*9T|nylon\s*9T|polyamide\s*9T|{_bounded(r'(?-i:PA)[\s\-]*9(?-i:T)')}",
            re.IGNORECASE,
        ),
        "PA9T",
    ),
    (
        re.compile(
            rf"尼龙\s*6[.,/\-]?6|聚酰胺\s*6[.,/\-]?6|nylon\s*6[.,/\-]?6|polyamide\s*6[.,/\-]?6|{_bounded(r'(?-i:PA)[\s\-]*6[.,/\-]?6')}",
            re.IGNORECASE,
        ),
        "PA66",
    ),
    (
        re.compile(
            rf"尼龙\s*4[.,/\-]?6|聚酰胺\s*4[.,/\-]?6|nylon\s*4[.,/\-]?6|polyamide\s*4[.,/\-]?6|{_bounded(r'(?-i:PA)[\s\-]*4[.,/\-]?6')}",
            re.IGNORECASE,
        ),
        "PA46",
    ),
    (
        re.compile(
            rf"尼龙\s*12|聚酰胺\s*12|nylon\s*12|polyamide\s*12|{_bounded(r'(?-i:PA)[\s\-]*12')}",
            re.IGNORECASE,
        ),
        "PA12",
    ),
    (
        re.compile(
            rf"尼龙\s*11|聚酰胺\s*11|nylon\s*11|polyamide\s*11|{_bounded(r'(?-i:PA)[\s\-]*11')}",
            re.IGNORECASE,
        ),
        "PA11",
    ),
    (
        re.compile(
            rf"聚邻苯二甲酰胺|polyphthalamide|{_bounded(r'(?-i:PPA)')}",
            re.IGNORECASE,
        ),
        "PPA",
    ),
    (
        re.compile(
            rf"聚苯砜|polyphenylsulfone|{_bounded(r'(?-i:PPSU)')}",
            re.IGNORECASE,
        ),
        "PPSU",
    ),
    (
        re.compile(
            rf"聚醚砜|polyethersulfone|{_bounded(r'(?-i:PES)')}",
            re.IGNORECASE,
        ),
        "PES",
    ),
    (
        re.compile(
            rf"聚砜|polysulfone|{_bounded(r'(?-i:PSU)')}",
            re.IGNORECASE,
        ),
        "PSU",
    ),
    (
        re.compile(
            rf"聚苯硫醚|polyphenylene\s+sulf(?:ide|id)|{_bounded(r'(?-i:PPS)')}",
            re.IGNORECASE,
        ),
        "PPS",
    ),
    (
        re.compile(
            rf"热塑性聚氨酯|thermoplastic\s+polyurethane|{_bounded(r'(?-i:TPU)')}",
            re.IGNORECASE,
        ),
        "TPU",
    ),
    (
        re.compile(
            rf"聚氨酯|polyurethane|{_bounded(r'(?-i:PU)')}",
            re.IGNORECASE,
        ),
        "PU",
    ),
    (
        re.compile(
            rf"聚对苯二甲酸[-‐‑\s]?己二酸丁二醇酯|polybutylene\s+adipate\s+terephthalate|{_bounded(r'(?-i:PBAT)')}",
            re.IGNORECASE,
        ),
        "PBAT",
    ),
    (
        re.compile(
            rf"聚对苯二甲酸丁二醇酯|polybutylene\s+terephthalate|{_bounded(r'(?-i:PBT)')}",
            re.IGNORECASE,
        ),
        "PBT",
    ),
    (
        re.compile(
            rf"聚乳酸|polylactic\s+acid|{_bounded(r'(?-i:PLLA|PDLA|PLA)')}",
            re.IGNORECASE,
        ),
        "PLA",
    ),
    (
        re.compile(
            rf"聚醚醚酮|polyetheretherketone|{_bounded(r'(?-i:PEEK)')}",
            re.IGNORECASE,
        ),
        "PEEK",
    ),
    (
        re.compile(
            rf"聚醚酰亚胺|polyetherimide|{_bounded(r'(?-i:PEI)')}",
            re.IGNORECASE,
        ),
        "PEI",
    ),
    (
        re.compile(
            rf"液晶聚合物|液晶高分子|liquid\s+crystal(?:line)?\s+polymer|{_bounded(r'(?-i:LCP)')}",
            re.IGNORECASE,
        ),
        "LCP",
    ),
    (
        re.compile(
            rf"丙烯腈[-‐‑\s]?丁二烯[-‐‑\s]?苯乙烯(?:共聚物)?|acrylonitrile[-‐‑\s]+butadiene[-‐‑\s]+styrene|{_bounded(r'(?-i:ABS)')}",
            re.IGNORECASE,
        ),
        "ABS",
    ),
    (
        re.compile(
            rf"聚甲醛|polyoxymethylene|polyacetal|{_bounded(r'(?-i:POM)')}",
            re.IGNORECASE,
        ),
        "POM",
    ),
    (
        re.compile(
            rf"聚甲基丙烯酸甲酯|有机玻璃|polymethyl\s+methacrylate|poly\(methyl\s+methacrylate\)|{_bounded(r'(?-i:PMMA)')}",
            re.IGNORECASE,
        ),
        "PMMA",
    ),
    (
        re.compile(
            rf"聚四氟乙烯|polytetrafluoroethylene|{_bounded(r'(?-i:PTFE)')}",
            re.IGNORECASE,
        ),
        "PTFE",
    ),
    (
        re.compile(
            rf"聚偏氟乙烯|polyvinylidene\s+fluoride|{_bounded(r'(?-i:PVDF)')}",
            re.IGNORECASE,
        ),
        "PVDF",
    ),
    (
        re.compile(
            rf"聚二甲基硅氧烷|硅橡胶|{_bounded(r'polydimethylsiloxane|polysiloxane|silicone|(?-i:PDMS)')}",
            re.IGNORECASE,
        ),
        "PDMS",
    ),
    (
        re.compile(
            rf"聚酰亚胺|polyimide|{_bounded(r'(?-i:PI)')}",
            re.IGNORECASE,
        ),
        "PI",
    ),
    (
        re.compile(
            rf"聚对苯二甲酸乙二醇酯|polyethylene\s+terephthalate|{_bounded(r'(?-i:rPET|PET)')}",
            re.IGNORECASE,
        ),
        "PET",
    ),
    (
        re.compile(
            rf"聚乙烯|polyethylene|{_bounded(r'(?-i:LLDPE|UHMWPE|HDPE|LDPE|PE(?!EK|KK|S|T|I))')}",
            re.IGNORECASE,
        ),
        "PE",
    ),
    (
        re.compile(
            rf"聚丙烯|polypropylene|{_bounded(r'(?-i:PP(?!O|E|S|A))')}",
            re.IGNORECASE,
        ),
        "PP",
    ),
    (
        re.compile(
            rf"尼龙\s*6(?![.,/\-]?(?:6|12|10)|\d|[A-Za-z])|聚酰胺\s*6(?![.,/\-]?(?:6|12|10)|\d|[A-Za-z])|"
            rf"nylon\s*6(?![.,/\-]?(?:6|12|10)|\d|[A-Za-z])|polyamide\s*6(?![.,/\-]?(?:6|12|10)|\d|[A-Za-z])|"
            rf"{_bounded(r'(?-i:PA)[\s\-]*6(?![.,/\-]?(?:6|12|10)|\d|[A-Za-z])')}",
            re.IGNORECASE,
        ),
        "PA6",
    ),
    (
        re.compile(
            rf"聚碳酸酯|polycarbonate|{_bounded(r'(?-i:PC)')}",
            re.IGNORECASE,
        ),
        "PC",
    ),
    (
        re.compile(
            rf"环氧|epoxy|{_bounded(r'(?-i:EPOXY)')}",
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

    The first matching rule wins, so specific polyamides (``PA612``, ``PA66``,
    ``PA46``, ``PA12``, ``PA11``, ``PA9T``, ``PA10T``) beat ``PA6``, ``TPU``
    beats ``PU``, ``PPSU`` / ``PES`` are first-class families distinct from
    ``PSU``, ``PBT`` beats ``PBAT`` when bare PBT appears (and ``PBAT`` beats
    ``PBT``), ``PEI`` beats ``PI``, and ``PC`` beats ``EPOXY`` when a blend
    title names both. A token such as ``PCSPEC`` is not ``PC``. Unknown resin
    text is ``MULTI``. ``allow_superfamily_fallback`` is retained for signature
    compatibility.
    """

    text = f"{title}\n{file_name}"
    for alloy_re in (_ALLOY_RE, _ALLOY_ZH_SEP_RE, _ALLOY_ZH_BLEND_RE):
        for match in alloy_re.finditer(text):
            left = _canonical_alloy_member(match.group("left"))
            right = _canonical_alloy_member(match.group("right"))
            if left != right:
                return "MULTI"
    for pattern, family in _FAMILY_RULES:
        if pattern.search(text):
            return family
    if allow_superfamily_fallback:
        subfamily = detect_polymer_subfamily(title, file_name)
        if subfamily in {"PES", "PPSU", "PSU"}:
            return "PSU"
    return "MULTI"
