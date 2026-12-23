"""Controlled bilingual (ZH->EN) query rewriting for cross-lingual retrieval.

Chinese polymer science queries miss English papers under pure BM25/exact match
and suffer cross-lingual score penalties in ``gte-rerank-v2``. This module
provides:

- CJK ratio and Chinese-dominance detection;
- a deterministic, longest-match-first polymer science glossary;
- a zero-LLM glossary + ASCII token fallback builder; and
- a cached, temperature-0 DashScope rewriter that degrades cleanly to the
  glossary fallback on any API or validation failure.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

from polymer_kb.clients.dashscope import DashScopeClient

BilingualRewriteFn = Callable[[str], str | None]

_logger = logging.getLogger(__name__)

_CJK_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_CJK_DIGIT_SPACE_RE = re.compile(r"(?<=[\u4e00-\u9fff])\s+(?=[0-9])")
_NON_WS_RE = re.compile(r"\S")
_ASCII_SEQ_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9\-_./+]*|[0-9]+[A-Za-z][A-Za-z0-9\-_./+]*"
)
_ASCII_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "cm",
        "deg",
        "do",
        "does",
        "for",
        "from",
        "gpa",
        "how",
        "hr",
        "in",
        "into",
        "is",
        "it",
        "its",
        "kg",
        "kpa",
        "mg",
        "min",
        "ml",
        "mm",
        "mpa",
        "nm",
        "of",
        "on",
        "or",
        "ppm",
        "sec",
        "that",
        "the",
        "this",
        "to",
        "um",
        "vol",
        "vs",
        "was",
        "were",
        "what",
        "why",
        "with",
        "wt",
    }
)

_MAX_FALLBACK_CHARS = 300
_MAX_REWRITE_CHARS = 320
_REWRITE_SCHEMA_VERSION = "bilingual-rewrite-v1"
_SHORT_ACRONYM_RE = re.compile(r"^(?:[a-z]-)?[A-Za-z][A-Za-z0-9\-]{1,9}$")

# Controlled ZH -> EN polymer science dictionary.
# Matching always sorts by (-len(zh), zh) so compound terms win over substrings.
POLYMER_BILINGUAL_GLOSSARY: tuple[tuple[str, tuple[str, ...]], ...] = (
    # Resins / monomers / fibers
    ("聚对苯二甲酸丁二醇酯", ("polybutylene terephthalate", "PBT")),
    ("聚对苯二甲酸乙二醇酯", ("polyethylene terephthalate", "PET")),
    ("主链型苯并噁嗪", ("main-chain benzoxazine", "polybenzoxazine", "PBOZ")),
    ("主链苯并噁嗪", ("main-chain benzoxazine", "polybenzoxazine", "PBOZ")),
    ("热塑性聚氨酯", ("thermoplastic polyurethane", "TPU")),
    ("聚酰胺66", ("polyamide 66", "PA66")),
    ("尼龙66", ("polyamide 66", "PA66")),
    ("苯并噁嗪", ("benzoxazine", "polybenzoxazine", "PBOZ")),
    ("环氧树脂", ("epoxy resin", "EP")),
    ("聚碳酸酯", ("polycarbonate", "PC")),
    ("聚酰胺6", ("polyamide 6", "PA6")),
    ("尼龙6", ("polyamide 6", "PA6")),
    ("聚醚醚酮", ("PEEK", "polyetheretherketone")),
    ("聚苯硫醚", ("PPS", "polyphenylene sulfide")),
    ("聚酰亚胺", ("polyimide", "PI")),
    ("芳纶纤维", ("aramid fiber", "AF")),
    ("天然纤维", ("natural fiber",)),
    ("玻璃纤维", ("glass fiber", "GF")),
    ("聚乳酸", ("polylactic acid", "PLA")),
    ("聚氨酯", ("polyurethane", "PU")),
    ("聚丙烯", ("polypropylene", "PP")),
    ("聚乙烯", ("polyethylene", "PE")),
    ("聚甲醛", ("POM", "polyoxymethylene")),
    ("碳纤维", ("carbon fiber", "CF")),
    ("环氧", ("epoxy", "EP")),
    ("芳纶", ("aramid", "AF")),
    ("玻纤", ("glass fiber", "GF")),
    # Flame retardants / nanofillers / additives
    (
        "氨基功能化多壁碳纳米管",
        ("amino-functionalized multi-walled carbon nanotubes", "a-MWCNTs"),
    ),
    (
        "氨基化多壁碳纳米管",
        (
            "aminated multi-walled carbon nanotubes",
            "amino-functionalized multi-walled carbon nanotubes",
            "a-MWCNTs",
        ),
    ),
    ("三聚氰胺聚磷酸盐", ("melamine polyphosphate", "MPP")),
    ("三聚氰胺氰尿酸盐", ("melamine cyanurate", "MCA")),
    ("层状双氢氧化物", ("layered double hydroxide", "LDH")),
    ("二乙基次磷酸铝", ("aluminum diethylphosphinate", "ADP", "AlPi")),
    ("磷碳氮三元协同", ("P-C-N ternary synergistic",)),
    ("多壁碳纳米管", ("multi-walled carbon nanotubes", "MWCNTs")),
    ("无卤阻燃剂", ("halogen-free flame retardant",)),
    ("含磷聚合物", ("phosphorus-containing polymer", "DOPO")),
    ("含磷阻燃剂", ("organophosphorus flame retardant", "DOPO")),
    ("氧化石墨烯", ("graphene oxide", "GO")),
    ("碳纳米管", ("carbon nanotubes", "CNTs")),
    ("次磷酸铝", ("aluminum hypophosphite", "AHP")),
    ("无卤阻燃", ("halogen-free flame retardant",)),
    ("聚磷酸铵", ("ammonium polyphosphate", "APP")),
    ("磷氮协同", ("P-N synergistic", "phosphorus-nitrogen synergistic")),
    ("氮磷协同", ("P-N synergistic", "phosphorus-nitrogen synergistic")),
    ("超支化", ("hyperbranched",)),
    ("微胶囊", ("microcapsule", "microencapsulated")),
    ("蒙脱土", ("montmorillonite", "MMT")),
    ("相容剂", ("compatibilizer", "maleic anhydride")),
    ("增韧剂", ("toughener", "impact modifier")),
    ("固化剂", ("curing agent", "hardener")),
    ("自修复", ("self-healing",)),
    ("核壳", ("core-shell",)),
    # Mechanisms / properties / failure modes
    ("峰值热释放速率", ("peak heat release rate", "PHRR")),
    ("玻璃化转变温度", ("glass transition temperature", "Tg")),
    ("界面相互作用", ("interfacial interaction",)),
    ("热释放速率", ("heat release rate", "PHRR", "HRR")),
    ("极限氧指数", ("limiting oxygen index", "LOI")),
    ("热变形温度", ("heat deflection temperature", "HDT")),
    ("凝聚相阻燃机理", ("condensed-phase flame retardant mechanism", "char layer", "intumescent char")),
    ("气相阻燃机理", ("gas-phase flame retardant mechanism", "vapor-phase", "free radical scavenging")),
    ("气相阻燃", ("gas-phase", "vapor-phase", "free radical scavenging")),
    ("凝聚相阻燃", ("condensed-phase", "char layer", "intumescent char")),
    ("协同阻燃", ("synergistic flame retardancy",)),
    ("阻燃机理", ("flame retardant mechanism",)),
    ("阻燃性能", ("flame retardancy",)),
    ("致密炭层", ("compact char layer", "char residue")),
    ("界面结合", ("interfacial adhesion", "interfacial bonding")),
    ("界面脱粘", ("interfacial debonding", "debonding")),
    ("脱粘", ("debonding",)),
    ("界面空隙", ("interfacial voids", "interfacial gaps")),
    ("纤维拔出", ("fiber pull-out",)),
    ("硅烷偶联剂", ("silane coupling agent", "silane compatibilization")),
    ("相容化", ("compatibilization",)),
    ("退役消防防护服", ("end-of-life firefighter protective clothing", "firefighter protective clothing")),
    ("退役消防服", ("end-of-life firefighter protective clothing", "firefighter protective clothing")),
    ("消防防护服", ("firefighter protective clothing",)),
    ("消防服", ("firefighter protective clothing",)),
    ("回收芳纶纤维", ("recycled aramid fiber", "rAF")),
    ("回收芳纶", ("recycled aramid", "rAF")),
    ("多层结构", ("multilayer structure", "multilayered architecture")),
    ("多层织物", ("multilayer textile", "multilayered fabric")),
    ("循环回收", ("recycling", "recycled")),
    ("回收", ("recycling", "recycled")),
    ("增韧机理", ("toughening mechanism", "impact toughness")),
    ("结晶机理", ("crystallization mechanism",)),
    ("退火结晶", ("annealing", "crystallization")),
    ("拉伸强度", ("tensile strength",)),
    ("弯曲强度", ("flexural strength",)),
    ("拉伸模量", ("tensile modulus", "stiffness")),
    ("缺口冲击", ("notched impact strength",)),
    ("冲击强度", ("impact strength",)),
    ("热稳定性", ("thermal stability",)),
    ("力学性能", ("mechanical properties",)),
    ("摩擦磨损", ("tribological", "wear resistance")),
    ("凝聚相", ("condensed-phase", "char layer", "intumescent char")),
    ("分散性", ("dispersion",)),
    ("热分解", ("thermal decomposition", "TGA")),
    ("气相", ("gas-phase", "vapor-phase", "free radical scavenging")),
    ("阻燃", ("flame retardant", "flame retardancy")),
    ("残炭", ("char residue",)),
    ("炭层", ("char layer",)),
    ("起霜", ("blooming", "migration", "exudation")),
    ("析出", ("exudation", "blooming", "migration")),
    ("迁移", ("migration", "blooming")),
    ("增韧", ("toughening", "impact toughness")),
    ("结晶", ("crystallization",)),
    ("水解", ("hydrolysis",)),
    ("解聚", ("depolymerization",)),
    ("刚度", ("stiffness", "modulus")),
    ("模量", ("modulus",)),
    ("耐磨", ("wear resistance", "tribological")),
)

_SORTED_GLOSSARY: tuple[tuple[str, tuple[str, ...]], ...] = tuple(
    sorted(POLYMER_BILINGUAL_GLOSSARY, key=lambda item: (-len(item[0]), item[0]))
)

_REWRITE_SYSTEM_PROMPT = (
    "You translate Chinese polymer science search queries into concise English "
    "scientific retrieval queries.\n"
    "Rules:\n"
    "1. Return ONLY a JSON object with a single key: {\"en_query\": \"...\"}.\n"
    "2. MUST accurately include every term listed in must_use_terms.\n"
    "3. Preserve all Latin binomials, species names, chemical formulas, grade codes, "
    "standards, and abbreviations verbatim (e.g., Spartium junceum, a-MWCNTs, "
    "PBOZ-DOPO, UL94, V-0, PA66).\n"
    "4. Do NOT invent numeric thresholds, test conditions, or unsupported facts.\n"
    "5. Keep en_query concise (under 280 characters) and focused on retrieval keywords."
)


def cjk_ratio(text: str) -> float:
    """Return the fraction of non-whitespace characters in ``\\u4e00-\\u9fff``."""

    if not text:
        return 0.0
    non_ws_count = len(_NON_WS_RE.findall(text))
    if non_ws_count == 0:
        return 0.0
    cjk_count = len(_CJK_CHAR_RE.findall(text))
    return cjk_count / non_ws_count


def is_chinese_dominant(text: str, threshold: float = 0.15) -> bool:
    """True when ``text`` is predominantly Chinese or a short CJK phrase."""

    if not text:
        return False
    non_ws_count = len(_NON_WS_RE.findall(text))
    if non_ws_count == 0:
        return False
    cjk_count = len(_CJK_CHAR_RE.findall(text))
    if cjk_count == 0:
        return False
    if (cjk_count / non_ws_count) >= threshold:
        return True
    return non_ws_count <= 20 and cjk_count >= 2


def _normalize_glossary_search_text(text: str) -> str:
    """Collapse spaces between CJK characters and ASCII digits for glossary matching."""

    return _CJK_DIGIT_SPACE_RE.sub("", text)


def match_glossary_terms(query_text: str) -> list[tuple[str, tuple[str, ...]]]:
    """Return greedy non-overlapping longest-match ZH->EN glossary entries.

    Longer Chinese phrases always claim their character spans before shorter
    substrings, and the returned list is deduplicated and ordered by first
    appearance in ``query_text``.
    """

    if not query_text:
        return []
    search_text = _normalize_glossary_search_text(query_text)
    occupied = [False] * len(search_text)
    matched: list[tuple[int, str, tuple[str, ...]]] = []
    seen_zh: set[str] = set()

    for zh_term, en_terms in _SORTED_GLOSSARY:
        start = 0
        term_len = len(zh_term)
        while True:
            idx = search_text.find(zh_term, start)
            if idx < 0:
                break
            end = idx + term_len
            if not any(occupied[idx:end]):
                for pos in range(idx, end):
                    occupied[pos] = True
                if zh_term not in seen_zh:
                    seen_zh.add(zh_term)
                    matched.append((idx, zh_term, en_terms))
            start = idx + 1

    matched.sort(key=lambda item: item[0])
    return [(zh_term, en_terms) for _idx, zh_term, en_terms in matched]


def _extract_meaningful_ascii_tokens(query_text: str) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for match in _ASCII_SEQ_RE.finditer(query_text):
        token = match.group(0).strip(".-_/+")
        if not token:
            continue
        low = token.casefold()
        if low in _ASCII_STOPWORDS:
            continue
        if len(token) == 1 and not token.isupper():
            continue
        if low in seen:
            continue
        seen.add(low)
        tokens.append(token)
    return tokens


def _append_bounded(
    parts: list[str],
    seen: set[str],
    candidate: str,
    *,
    max_chars: int = _MAX_FALLBACK_CHARS,
) -> None:
    cleaned = " ".join(candidate.split())
    if not cleaned:
        return
    low = cleaned.casefold()
    if low in seen:
        return
    current_len = sum(len(part) for part in parts) + max(0, len(parts) - 1)
    added_len = len(cleaned) + (1 if parts else 0)
    if current_len + added_len > max_chars:
        return
    seen.add(low)
    parts.append(cleaned)


def _is_short_acronym(term: str) -> bool:
    cleaned = term.strip()
    if " " in cleaned or len(cleaned) < 2 or len(cleaned) > 10:
        return False
    if not _SHORT_ACRONYM_RE.fullmatch(cleaned):
        return False
    upper_count = sum(1 for ch in cleaned if ch.isupper())
    return upper_count >= 2 or (len(cleaned) <= 3 and upper_count >= 1)


def _select_glossary_anchors(en_terms: tuple[str, ...]) -> list[str]:
    """Return primary English term plus one concise acronym anchor when present."""

    if not en_terms:
        return []
    anchors = [en_terms[0]]
    if len(en_terms) >= 2:
        candidates = (en_terms[1],) if len(en_terms) == 2 else (en_terms[1], en_terms[-1])
        for candidate in candidates:
            if candidate != anchors[0] and _is_short_acronym(candidate):
                anchors.append(candidate)
                break
    return anchors


def build_glossary_fallback_en_query(query_text: str) -> str | None:
    """Build a deterministic English retrieval query without calling an LLM.

    Returns ``None`` when ``query_text`` is not Chinese-dominant or when no
    meaningful ASCII tokens or glossary terms can be extracted.
    """

    if not isinstance(query_text, str) or not is_chinese_dominant(query_text):
        return None
    parts: list[str] = []
    seen: set[str] = set()

    for token in _extract_meaningful_ascii_tokens(query_text):
        _append_bounded(parts, seen, token)

    for _zh_term, en_terms in match_glossary_terms(query_text):
        for anchor in _select_glossary_anchors(en_terms):
            _append_bounded(parts, seen, anchor)

    if not parts:
        return None
    result = " ".join(parts)
    if is_chinese_dominant(result):
        return None
    return result


def _normalize_candidate_en_query(raw: Any, original_query: str) -> str | None:
    if not isinstance(raw, str):
        return None
    normalized = " ".join(raw.split())
    if not normalized or len(normalized) > _MAX_REWRITE_CHARS:
        return None
    if normalized.casefold() == " ".join(original_query.split()).casefold():
        return None
    if is_chinese_dominant(normalized):
        return None
    return normalized


def _extract_en_query_field(response: Any) -> Any:
    parsed = getattr(response, "parsed_json", None)
    if isinstance(parsed, dict):
        return parsed.get("en_query")
    content = getattr(response, "content", None)
    if isinstance(content, str) and content.strip():
        try:
            loaded = json.loads(content)
        except json.JSONDecodeError:
            return None
        if isinstance(loaded, dict):
            return loaded.get("en_query")
    return None


def dashscope_bilingual_query_rewriter(
    client: DashScopeClient,
    *,
    model_id: str = "qwen-flash",
    fallback_model_id: str | None = "qwen-plus",
    prompt_version: str = "bilingual-rewrite-v2",
    cache_max_size: int = 256,
) -> BilingualRewriteFn:
    """Create a cached, fail-safe ZH->EN retrieval query rewriter.

    English or non-Chinese-dominant queries return ``None`` immediately with
    zero LLM calls. Tries ``model_id`` first and falls back to
    ``fallback_model_id`` (when distinct and non-empty) on API failure or
    invalid output. If all candidate models fail, degrades gracefully to
    :func:`build_glossary_fallback_en_query`.
    """

    primary_model = model_id.strip() if isinstance(model_id, str) else ""
    fallback_model = fallback_model_id.strip() if isinstance(fallback_model_id, str) else ""
    candidate_models = tuple(
        dict.fromkeys(m for m in (primary_model, fallback_model) if m)
    )
    lock = threading.Lock()
    lru: OrderedDict[str, str] = OrderedDict()

    def _rewrite(query_text: str) -> str | None:
        if not isinstance(query_text, str) or not is_chinese_dominant(query_text):
            return None
        normalized_query = " ".join(query_text.split())
        if not normalized_query:
            return None

        matched = match_glossary_terms(normalized_query)
        must_use_terms = [
            f"{zh} -> {', '.join(_select_glossary_anchors(en_terms))}"
            for zh, en_terms in matched
            if en_terms
        ]
        must_use_digest = json.dumps(must_use_terms, ensure_ascii=False, separators=(",", ":"))
        cache_key = f"{normalized_query}|{must_use_digest}"

        if cache_max_size > 0:
            with lock:
                cached = lru.get(cache_key)
                if cached is not None:
                    lru.move_to_end(cache_key)
                    return cached

        user_payload = {
            "query_zh": normalized_query,
            "must_use_terms": must_use_terms,
        }
        messages = [
            {"role": "system", "content": _REWRITE_SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ]

        en_query: str | None = None
        for candidate_model_id in candidate_models:
            content_hash = hashlib.sha256(
                f"{prompt_version}|{candidate_model_id}|{normalized_query}|{must_use_digest}".encode()
            ).hexdigest()
            try:
                response = client.extract_structured(
                    content_hash,
                    messages,
                    candidate_model_id,
                    prompt_version,
                    _REWRITE_SCHEMA_VERSION,
                    temperature=0.0,
                    response_format={"type": "json_object"},
                    max_tokens=180,
                )
                en_query = _normalize_candidate_en_query(
                    _extract_en_query_field(response),
                    normalized_query,
                )
                if en_query is not None:
                    break
                _logger.debug(
                    "Bilingual rewrite model %s returned invalid output; trying next candidate.",
                    candidate_model_id,
                )
            except Exception as exc:  # noqa: BLE001 - rewrite must degrade cleanly to fallback
                _logger.warning(
                    "Bilingual rewrite model %s failed (%s); trying next candidate.",
                    candidate_model_id,
                    exc.__class__.__name__,
                )
                en_query = None

        if en_query is None:
            return build_glossary_fallback_en_query(normalized_query)

        if cache_max_size > 0:
            with lock:
                lru[cache_key] = en_query
                lru.move_to_end(cache_key)
                while len(lru) > cache_max_size:
                    lru.popitem(last=False)
        return en_query

    return _rewrite


__all__ = [
    "POLYMER_BILINGUAL_GLOSSARY",
    "BilingualRewriteFn",
    "build_glossary_fallback_en_query",
    "cjk_ratio",
    "dashscope_bilingual_query_rewriter",
    "is_chinese_dominant",
    "match_glossary_terms",
]
