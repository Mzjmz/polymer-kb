"""Mode A / B / C retrieval with evidence-role isolation (PRD §4.4, §5.2).

Mode A answers only from the PostgreSQL gate. Supplementary chunks must be
inside ``G_rows.allowed_block_ids``. Mode B labels every hit and keeps raw
table numbers out of the verified-fact role. Mode C stores the gate result
and the literature hits in separate fields. A failed structured parse never
calls the index, the embedder, or the reranker. In sequential Mode C (and
Mode A), an empty intersection never calls them either; in the Mode C
parallel path, literature retrieval starts speculatively after parsing
succeeds to overlap with ``execute_pg_gate`` and is discarded immediately
without blocking when the gate abstains.
"""

from __future__ import annotations

import contextlib
import logging
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Literal

from polymer_kb.db.connection import connect
from polymer_kb.domain.bilingual import (
    BilingualRewriteFn,
    build_glossary_fallback_en_query,
    is_chinese_dominant,
)
from polymer_kb.domain.families import infer_polymer_family
from polymer_kb.query.models import GatedQueryResult, MultiPropertyFilterQuery
from polymer_kb.query.pg_gate import execute_pg_gate
from polymer_kb.query.reranker import RerankFn, rerank_hits
from polymer_kb.query.router import (
    RouteDecision,
    StructuredParseError,
    parse_structured_query,
    route_query,
)
from polymer_kb.sync.filter_builder import RetrievalFilter
from polymer_kb.sync.milvus_store import SearchHit, VectorIndexBackend
from polymer_kb.sync.worker import load_approved_alias_registry

EvidenceRole = Literal["verified_property_card", "literature_text", "raw_table_context"]
ExperimentId = Literal["E0", "E1", "E2a", "E2b", "E3", "E4a", "E4b"]
TrustLevel = Literal["model_extracted", "expert_verified"]
Embedder = Callable[[Sequence[str]], Sequence[Sequence[float]]]
LLMParser = Callable[[str], MultiPropertyFilterQuery | None]
StageCallback = Callable[[str, dict[str, Any]], None]
StructuredCallback = Callable[[RouteDecision, GatedQueryResult], None]


def _emit_stage(
    on_stage: StageCallback | None,
    stage: str,
    detail: dict[str, Any] | None = None,
) -> None:
    """Invoke a stage progress callback without ever breaking retrieval/synthesis."""

    if on_stage is None:
        return
    try:
        on_stage(stage, dict(detail) if detail else {})
    except Exception:  # noqa: BLE001 - progress hooks must never fail a query
        return


def _emit_structured(
    on_structured: StructuredCallback | None,
    decision: RouteDecision,
    gated: GatedQueryResult,
) -> None:
    """Invoke a structured-facts callback without ever breaking retrieval/synthesis."""

    if on_structured is None:
        return
    try:
        on_structured(decision, gated)
    except Exception:  # noqa: BLE001 - progress hooks must never fail a query
        return

def _swallow_detached(future: Future[Any]) -> None:
    """Consume exceptions on detached speculative futures without logging noise."""

    with contextlib.suppress(BaseException):
        if not future.cancelled():
            future.exception()


logger = logging.getLogger(__name__)

_MODE_C_SPECULATIVE_POOL = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="polymer-kb-modec",
)
_BILINGUAL_POOL = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="polymer-kb-bilingual",
)

_EXPERIMENT_FLAGS: dict[str, dict[str, bool]] = {
    "E0": {
        "use_dense": True,
        "use_bm25": False,
        "use_exact": False,
        "use_rerank": False,
        "include_property_cards": False,
        "enable_mode_a_routing": False,
    },
    "E1": {
        "use_dense": True,
        "use_bm25": False,
        "use_exact": False,
        "use_rerank": False,
        "include_property_cards": False,
        "enable_mode_a_routing": False,
    },
    "E2a": {
        "use_dense": True,
        "use_bm25": True,
        "use_exact": False,
        "use_rerank": False,
        "include_property_cards": False,
        "enable_mode_a_routing": False,
    },
    "E2b": {
        "use_dense": True,
        "use_bm25": True,
        "use_exact": True,
        "use_rerank": False,
        "include_property_cards": False,
        "enable_mode_a_routing": False,
    },
    "E3": {
        "use_dense": True,
        "use_bm25": True,
        "use_exact": True,
        "use_rerank": True,
        "include_property_cards": False,
        "enable_mode_a_routing": False,
    },
    "E4a": {
        "use_dense": True,
        "use_bm25": True,
        "use_exact": True,
        "use_rerank": True,
        "include_property_cards": True,
        "enable_mode_a_routing": False,
    },
    "E4b": {
        "use_dense": True,
        "use_bm25": True,
        "use_exact": True,
        "use_rerank": True,
        "include_property_cards": True,
        "enable_mode_a_routing": True,
    },
}
_RERANK_REQUIRED = "rerank_fn is required when use_rerank is true"


_MECH_CLAUSE_SPLIT_RE = re.compile(
    r"(?:[，,；;。？?]\s*(?:(?:并且?|同时|再|然后)\s*)?(?:请\s*)?(?:解释|阐明|说明)(?:一下)?\s*|"
    r"(?:并|同时)(?:请\s*)?(?:解释|阐明|说明)(?:一下)?\s*|"
    r"[，,；;]\s*(?:(?:并且?|同时)\s*)?(?=(?:为什么|为何|如何|怎样))|"
    r"[。？?；;]\s*(?=(?:为什么|为何|如何|怎样|解释|阐明|说明))|"
    r"[,;.]?\s+\band\s+(?:also\s+)?(?:please\s+)?(?:explain|describe|clarify|discuss)\s+|"
    r"[,;.]?\s+\band\s+(?=(?:why|how)\b)|"
    r"[?;.]\s+(?=(?:explain|describe|clarify|discuss|why|how)\b)|"
    r",\s+(?=(?:explain|describe|clarify|discuss|why|how)\b))",
    re.IGNORECASE,
)
_LEADING_EN_EXPLAIN_RE = re.compile(
    r"^(?:(?:please\s+)?(?:explain|describe|clarify|discuss)\s+)",
    re.IGNORECASE,
)
_MATERIAL_MENTION_RE = re.compile(
    r"聚酰胺|尼龙|聚碳酸酯|环氧|聚乳酸|聚醚醚酮|热塑性聚氨酯|聚氨酯|聚砜|"
    r"聚乙烯|聚丙烯|聚酰亚胺|聚偏氟乙烯|硅橡胶|聚对苯二甲酸丁二醇酯|聚甲醛|"
    r"聚苯硫醚|聚醚酰亚胺|聚甲基丙烯酸甲酯|聚苯乙烯|"
    r"polyamide|nylon|polycarbonate|epoxy|polylact\w*|polyurethane|polysulfone|"
    r"polyethersulfone|polyethylene|polypropylene|polyimide|silicone|polysiloxane|"
    r"(?<![A-Za-z0-9])(?:PA\s*66|PA\s*6(?!6)|PC|EPOXY|PLLA|PDLA|PLA|PEEK|TPU|PU|"
    r"PSU|PES|PBAT|PETG|rPET|PET|PBT|ABS|POM|PPS|PEI|PMMA|PS(?!U)|"
    r"LLDPE|UHMWPE|HDPE|LDPE|PE(?!EK|S|T|I)|PP(?!O|S)|PI|PDMS|PVDF)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_PREFIX_MECH_RE = re.compile(
    r"为什么|为何|如何|怎样|怎么|机理|机制|\b(?:explain|why|how|describe|mechanism)\b",
    re.IGNORECASE,
)
_PREFIX_FILTER_CUE_RE = re.compile(
    r"筛选|推荐|找出|列出|牌号|是多少|数值|物性|参数|"
    r"\b(?:filter|recommend|find|screen|grades?|what\s+is|value\s+of)\b",
    re.IGNORECASE,
)
_MECH_FIRST_FILTER_SPLIT_RE = re.compile(
    r"(?:[，,；;。？?]\s*(?:(?:并且?|同时|再|然后)\s*)?|(?:并|同时))"
    r"(?=(?:请\s*)?(?:筛选|推荐|找出|列出))|"
    r"(?:[,;.?]\s+(?:and\s+(?:also\s+)?)?)"
    r"(?=(?:please\s+)?(?:filter|recommend|find|screen)\b)",
    re.IGNORECASE,
)
_TRAILING_ABBREV_RE = re.compile(
    r"\b(?:e\.g|i\.e|etc|vs|fig|tab|eq|no|al|ca|wt|vol)\.$",
    re.IGNORECASE,
)
_TRIVIAL_MECH_TOKENS_RE = re.compile(
    r"为什么|为何|如何|怎样|怎么|机理|机制|原因|原理|解释|阐明|说明|请|一下|的|是|吗|呢|"
    r"\b(?:why|how|what|explain|describe|clarify|discuss|mechanism|the|of|behind|is|are|does|do)\b|"
    r"[\s，,。！？?!；;、：:.]+",
    re.IGNORECASE,
)


def _extract_leading_mechanism_parts(raw: str) -> tuple[str, str] | None:
    split_match = _MECH_FIRST_FILTER_SPLIT_RE.search(raw)
    if split_match is None:
        return None
    lead = raw[: split_match.start()].strip(" ，,；;。？?!")
    tail = raw[split_match.end() :].strip()
    if not lead or not tail:
        return None
    if not _PREFIX_MECH_RE.search(lead):
        return None
    if len(_TRIVIAL_MECH_TOKENS_RE.sub("", lead)) < 4:
        return None
    with_family = lead
    if not _MATERIAL_MENTION_RE.search(lead):
        family = infer_polymer_family(tail)
        if family != "MULTI":
            with_family = f"{family} {lead}"
    return with_family, lead


def _extract_mechanism_subquery_parts(query_text: str) -> tuple[str, str]:
    """Return ``(with_family_carryover, raw_clause_without_carryover)``."""

    raw = query_text.strip()
    if not raw:
        return raw, raw
    match = _MECH_CLAUSE_SPLIT_RE.search(raw)
    if match is not None:
        prefix = raw[: match.start()].strip(" ，,；;。？?!")
        mech_raw = _LEADING_EN_EXPLAIN_RE.sub("", raw[match.end() :].strip()).strip()
        if mech_raw.endswith(".") and not _TRAILING_ABBREV_RE.search(mech_raw):
            mech_raw = re.sub(r"\.+$", "", mech_raw).rstrip()
        if (
            prefix
            and mech_raw
            and not (_PREFIX_MECH_RE.search(prefix) and not _PREFIX_FILTER_CUE_RE.search(prefix))
            and len(_TRIVIAL_MECH_TOKENS_RE.sub("", mech_raw)) >= 4
        ):
            with_family = mech_raw
            if not _MATERIAL_MENTION_RE.search(mech_raw):
                family = infer_polymer_family(prefix)
                if family != "MULTI":
                    with_family = f"{family} {mech_raw}"
            return with_family, mech_raw
    leading = _extract_leading_mechanism_parts(raw)
    if leading is not None:
        return leading
    return raw, raw


def extract_mechanism_subquery(query_text: str) -> str:
    """Strip the structured filter prefix from a compound Mode C query.

    Preserves the mechanism clause and carries over the canonical polymer
    family from the prefix when the mechanism clause does not already mention
    a specific polymer family or resin name. Returns ``query_text.strip()``
    when no clean mechanism clause can be isolated.
    """

    with_family, _raw_clause = _extract_mechanism_subquery_parts(query_text)
    return with_family


def classify_evidence_role(hit: SearchHit) -> EvidenceRole:
    """Map a hit onto the Mode B evidence role.

    ``property_card`` is a verified card. A ``table`` block is raw context
    whose numbers must not be promoted. Other parsed blocks are literature.
    """

    if hit.chunk_kind == "property_card":
        return "verified_property_card"
    if hit.block_type == "table":
        return "raw_table_context"
    return "literature_text"


@dataclass(frozen=True, slots=True)
class EvidenceItem:
    """One retrieved chunk with its evidence role kept explicit."""

    chunk_id: str
    chunk_kind: str
    block_type: str
    evidence_role: EvidenceRole
    can_promote_numbers_as_verified_fact: bool
    doc_id: str
    block_id: str
    doc_type: str
    polymer_family: str
    canonical_grade: str
    page_no: int
    bbox_json: str
    trust_level: str
    scope_tag: str
    header_context: str
    body_text: str
    footnote_text: str
    searchable_text: str
    retrieval_score: float
    rerank_score: float | None
    channels: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RetrievalConfig:
    """Retrieval flags. Defaults match production ``E4b`` except ``experiment_id``."""

    use_dense: bool = True
    use_bm25: bool = True
    use_exact: bool = True
    use_rerank: bool = True
    include_property_cards: bool = True
    enable_mode_a_routing: bool = True
    top_k: int = 5
    recall_k: int = 20
    rrf_k: int = 60
    min_relevance_score: float = 0.25
    fetch_mode_a_supplementary_context: bool = True
    experiment_id: str | None = None
    filter_literature_noise: bool = True
    max_chunks_per_doc: int | None = 2
    diversity_min_score_ratio: float = 0.55
    enable_bilingual_retrieval: bool = True

    @classmethod
    def for_experiment(cls, experiment_id: ExperimentId) -> RetrievalConfig:
        """Return the PRD §5.2 row for ``experiment_id``.

        ``E0`` and ``E1`` share these flags. Only ``experiment_id`` differs.
        ``E0``–``E4a`` keep Mode A routing off. ``E4b`` is the production row.
        """

        try:
            flags = _EXPERIMENT_FLAGS[experiment_id]
        except KeyError as exc:
            raise ValueError(f"unknown experiment_id: {experiment_id!r}") from exc
        return cls(
            use_dense=flags["use_dense"],
            use_bm25=flags["use_bm25"],
            use_exact=flags["use_exact"],
            use_rerank=flags["use_rerank"],
            include_property_cards=flags["include_property_cards"],
            enable_mode_a_routing=flags["enable_mode_a_routing"],
            top_k=5,
            recall_k=20,
            rrf_k=60,
            min_relevance_score=0.25,
            fetch_mode_a_supplementary_context=True,
            experiment_id=experiment_id,
            filter_literature_noise=experiment_id != "E0",
            max_chunks_per_doc=2 if experiment_id == "E4b" else None,
            diversity_min_score_ratio=0.55,
            enable_bilingual_retrieval=(experiment_id == "E4b"),
        )


@dataclass(frozen=True, slots=True)
class QueryResponse:
    """One routed answer. Structured facts and literature stay in separate fields."""

    query: str
    route: RouteDecision
    abstained: bool
    abstention_reason: str | None
    gated_structured_facts: GatedQueryResult | None
    supplementary_context: list[EvidenceItem]
    mechanism_context: list[EvidenceItem]
    experiment_id: str | None = None
    mechanism_query: str | None = None
    bilingual_en_query: str | None = None

    def as_dict(self) -> dict[str, Any]:
        """JSON-ready copy. Tuples become lists. Gate rows use ``model_dump``."""

        route = asdict(self.route)
        route["trigger_reasons"] = list(self.route.trigger_reasons)
        gated = None
        if self.gated_structured_facts is not None:
            gated = self.gated_structured_facts.model_dump()
        return {
            "query": self.query,
            "route": route,
            "abstained": self.abstained,
            "abstention_reason": self.abstention_reason,
            "gated_structured_facts": gated,
            "supplementary_context": [_item_dict(item) for item in self.supplementary_context],
            "mechanism_context": [_item_dict(item) for item in self.mechanism_context],
            "experiment_id": self.experiment_id,
        }


@dataclass(frozen=True, slots=True)
class LiteratureSearchResult:
    """Mode B literature hits, or an abstention that did not call the reranker."""

    items: list[EvidenceItem]
    abstained: bool
    abstention_reason: str | None
    bilingual_en_query: str | None = None


_REF_HEADER_RE = re.compile(r"\breferences\b|参考文献|■\s*references", re.IGNORECASE)
_REF_HEADING_BODY_RE = re.compile(
    r"^(?:■\s*)?(?:references|参考文献)(?:\s*[（(]\d+[)）])?\s*$",
    re.IGNORECASE,
)
_BIB_ENTRY_RE = re.compile(r"^\s*(?:\[\d+\]|\(\d+\))\s+[A-Z][A-Za-z\-]+[,.\s]")
_BIB_HINT_RE = re.compile(r"et al\.|DOI|\[J\]\.|\[D\]\.", re.IGNORECASE)
_FRONT_MATTER_RE = re.compile(
    r"^(?:DOI|文章编号|中图分类号|文献标[识志]码|收稿日期|修回日期|基金项目|"
    r"作者简介|通讯作者|通信作者|网络首发|引用格式|关键词|Key\s*words?)\s*[:：]",
    re.IGNORECASE,
)
_SHORT_LABELS = frozenset(
    {"综述", "研究论文", "研究报告", "专论与综述", "abstract", "摘要"}
)
_AFFIL_START_RE = re.compile(
    r"^(?:\(?\s*1\s*[.、]\s*|通讯作者|Author|Corresponding|\*?E-?mail)",
    re.IGNORECASE,
)
_AFFIL_INST_RE = re.compile(
    r"大学|学院|研究所|实验室|有限公司|University|Department|Institute|College|Laboratory",
    re.IGNORECASE,
)
_MECH_KEEP_RE = re.compile(
    r"机理|机制|阻燃|增强|增韧|残炭|mechanism|synergistic|composite|modulus|strength",
    re.IGNORECASE,
)
_AUTHOR_MARK_RE = re.compile(r"\$\^\{[0-9]+\*?\}?\$")
_BOILER_PREFIX_RE = re.compile(
    r"^\s*(?:[■●▪◆►▸•\-*#]+\s*|\d+(?:\.\d+)*[.)、]?\s*)+",
)
_EN_BOILER_WORDS = (
    r"Author\s+Contributions?|Funding|Conflicts?\s+of\s+Interest|"
    r"Competing\s+Interests?|Data\s+Availability(?:\s+Statement)?|"
    r"Institutional\s+Review\s+Board(?:\s+Statement)?|"
    r"Informed\s+Consent(?:\s+Statement)?|Acknowledgm?ents?|Acknowledgements?|"
    r"Supplementary\s+Materials?|Supporting\s+Information|Publisher'?s\s+Note|"
    r"Disclaimer|Abbreviations|Nomenclature|Graphical\s+Abstract|"
    r"Table\s+of\s+Contents|Copyright\s*©|Check\s+for\s+updates\s+Received:"
)
_EN_BOILER_RE = re.compile(rf"^(?:{_EN_BOILER_WORDS})", re.IGNORECASE)
_EN_BOILER_HEADER_LINE_RE = re.compile(
    rf"^(?:{_EN_BOILER_WORDS})\s*(?:$|[:：])",
    re.IGNORECASE,
)
_MID_BLOCK_EN_BOILER_RE = re.compile(
    r"(?:Check\s+for\s+updates\b.{0,120}\bReceived:\s*\d|"
    r"\bReceived:\s*\d{1,2}\s+[A-Za-z]+\s+\d{4}.{0,120}\bAccepted:\s*\d|"
    r"\b(?:Author\s+Contributions?|Data\s+Availability\s+Statement|"
    r"Conflicts?\s+of\s+Interest|Competing\s+Interests?|"
    r"Institutional\s+Review\s+Board\s+Statement|"
    r"Informed\s+Consent\s+Statement)\s*[:：])",
    re.IGNORECASE | re.DOTALL,
)
_RECEIVED_ACCEPTED_RE = re.compile(
    r"^\s*Received:\s*\d+.*Accepted:",
    re.IGNORECASE | re.DOTALL,
)
_ORCID_META_RE = re.compile(
    r"ORCID|https://orcid\.org/|©\s*\d{4}\s+by\s+the\s+authors|"
    r"Creative\s+Commons\s+Attribution",
    re.IGNORECASE,
)
_EN_SUBSTANTIVE_VERB_RE = re.compile(
    r"\b(?:shows?|showed|improves?|improved|enhances?|enhanced|reduces?|reduced|"
    r"increases?|increased|decreases?|decreased|demonstrates?|demonstrated|"
    r"reveals?|revealed|prepared\s+by|tested\s+(?:by|under|according)|"
    r"measured\s+by|mechanism\s+(?:of|was|is))\b",
    re.IGNORECASE,
)
_EN_PROSE_KEEP_RE = re.compile(
    r"\b(?:shows?|showed|improves?|improved|enhances?|enhanced|reduces?|reduced|"
    r"mechanism|prepared|tested|added|formed|results?|increases?|increased|"
    r"decreases?|decreased|composite|flame|strength|modulus|toughness|char|"
    r"thermal|property|properties|matrix|fiber|fibers|nanotubes?|polymer|resin|"
    r"epoxy|polyamide|study|investigated|demonstrated|revealed|observed|"
    r"measured|reported|indicates?|suggests?)\b",
    re.IGNORECASE,
)
_EN_UNCONDITIONAL_META_RE = re.compile(
    r"^\s*(?:(?:Academic\s+Editor|Editor|Citation|Correspondence|Published|"
    r"Revised|Accepted|Received|Keywords?|Key\s*words?|doi)\s*[:：]|"
    r"Article\s+info\b|Article\s+history\b|Available\s+online\b|"
    r"Copyright\s*©|https?://doi\.org/)",
    re.IGNORECASE,
)
_EN_OPEN_ACCESS_BOILER_RE = re.compile(
    r"^\s*Open\s+Access\s*(?:This\s+article|is\s+distributed|article\s+distributed|license|[:.])",
    re.IGNORECASE,
)
_EN_CONTACT_HINT_RE = re.compile(
    r"\b(?:Correspondence|E-?mail|Tel\.?|Fax)\b",
    re.IGNORECASE,
)
_EN_JOURNAL_STUB_RE = re.compile(
    r"^(?:Polymers|Materials|Composites(?:\s+Part\s+[A-Z])?|Polymer|"
    r"Macromolecules|ACS\s+Applied(?:\s+[A-Za-z&]{1,20}){0,3}|"
    r"Journal\s+of\s+[^,]{1,40})\s+\d{4}\s*,\s*\d+",
    re.IGNORECASE,
)
def _latin_case_chars() -> tuple[str, str]:
    uppers: list[str] = ["A-Z"]
    lowers: list[str] = ["a-z"]
    for block in (range(0x00C0, 0x0250), range(0x1E00, 0x1F00)):
        for cp in block:
            ch = chr(cp)
            cat = unicodedata.category(ch)
            if cat == "Lu":
                uppers.append(ch)
            elif cat == "Ll":
                lowers.append(ch)
    return "".join(uppers), "".join(lowers)


_LATIN_UPPER_CHARS, _LATIN_LOWER_CHARS = _latin_case_chars()
_LATIN_LETTER_CHARS = _LATIN_UPPER_CHARS + _LATIN_LOWER_CHARS

_SUP_DIGIT_SET = frozenset("⁰¹²³⁴⁵⁶⁷⁸⁹")
_AUTHOR_HTML_SUP_RE = re.compile(r"(?i)<sup>([^<>\n]{1,32})</sup>")
_AUTHOR_UNICODE_SUP_RE = re.compile(
    r"[⁰¹²³⁴⁵⁶⁷⁸⁹]+(?:\s*,\s*[⁰¹²³⁴⁵⁶⁷⁸⁹]+)*(?:\s*[*†‡§¶])?"
)
_AUTHOR_FOOTNOTE_MARK_RE = re.compile(
    r"\\\*|[*†‡§¶]|\$\^\{[^}]*\}\$|\^\s*[0-9a-zA-Z,]+(?=\s|$|,)"
)
_AUTHOR_SUPERSCRIPT_DIGIT_RE = re.compile(
    rf"(?<=[{_LATIN_LETTER_CHARS}])\d+(?:,\d+)*|\s+\d+(?:,\d+)*(?=\s*(?:,|;|\band\b|&|$))"
)
_AUTHOR_CONNECTOR_RE = re.compile(r"\band\b|&")
_AUTHOR_INITIAL_RE = re.compile(
    rf"(?:^|[,;\s])[{_LATIN_UPPER_CHARS}]\.(?=\s+[{_LATIN_UPPER_CHARS}])"
)
_AUTHOR_PART_SPLIT_RE = re.compile(r"\s*(?:,|;|\band\b|&)\s*")
_AUTHOR_TOKEN_RE = re.compile(
    rf"^(?:[{_LATIN_UPPER_CHARS}]\.?|"
    rf"[{_LATIN_UPPER_CHARS}][{_LATIN_LOWER_CHARS}]{{0,24}}"
    rf"(?:['’-][{_LATIN_UPPER_CHARS}]?[{_LATIN_LOWER_CHARS}]{{1,24}}){{0,2}}|"
    r"de|van|von|la|di|Jr\.?|III?|IV)$"
)
_AUTHOR_SINGLE_SURNAME_RE = re.compile(
    rf"^[{_LATIN_UPPER_CHARS}][{_LATIN_LOWER_CHARS}]{{1,24}}"
    rf"(?:['’-][{_LATIN_UPPER_CHARS}]?[{_LATIN_LOWER_CHARS}]{{1,24}}){{0,2}}$"
)
_AUTHOR_NON_NAME_WORD_RE = re.compile(
    r"\b(?:University|Institute|Department|College|Laboratory|School|Center|Centre|Academy|"
    r"Figure|Fig|Table|Scheme|Section|Equation|Fiber|Fibers|Fibre|Resin|"
    r"Polymer|Polyamide|Polycarbonate|Epoxy|Composite|Acid|Ester|Amide|Imide|"
    r"Ether|Ketone|Sulfone|Siloxane|Chloride|Carbonate|Hydroxide|Oxide|"
    r"Sulfate|Phosphate|Phosphinate|Phosphorus|Melamine|Cyanurate|Polyphosphate|"
    r"Borate|Bromide|Stannate|Molybdate|Silicate|Acetate|Formamide|Tetrahydrofuran|"
    r"Sodium|Calcium|Magnesium|Aluminum|Aluminium|Potassium|Dimethyl|Ethyl|"
    r"Methyl|Propyl|Butyl|Phenyl|Testing|Mechanical|Dynamic|Static|Thermal|"
    r"Optical|Electrical|Analysis|Characterization|Spectroscopy|Microscopy|"
    r"Diffraction|Calorimetry|Strength|Modulus|Impact|Flexural|Tensile|"
    r"Nanotube|Graphene|Clay|Talc|Silica|Retardant|Retardancy|Additive|Filler|"
    r"Matrix|Blends|Salt|Layer|Phase|Agent|System|Test|Sample|Film|Tube|Sheet|"
    r"Blend|Foam|Core|Shell|Carbon|Glass|Metal|Group|Bond|Chain|Ring|Peak|"
    r"Curve|Rate|Load|Flow|Melt|Cure|Heat|Time|Temp|Data|Model|Method|Result|"
    r"Index|Factor|Value|Level|Point|Angle|Width|Depth|Force|Power|Speed|"
    r"Scale|State|Stage|Order|Ratio|Effect|Mode|Type|Form|Line|Area|Size|"
    r"Mass|Unit|Part|Case)\b",
    re.IGNORECASE,
)
_EN_SENTENCE_BREAK_RE = re.compile(
    rf"[{_LATIN_LOWER_CHARS}]{{3,}}\.\s+[{_LATIN_UPPER_CHARS}][{_LATIN_LOWER_CHARS}]"
)
_STANDALONE_CAPTION_RE = re.compile(
    r"^\s*(?:Figure|Fig\.?|Scheme)\s+\d+(?:\s*[:.\-—]|$)",
    re.IGNORECASE,
)
_CAPTION_PREFIX_LABEL_RE = re.compile(
    r"^\s*(?:"
    r"\d+(?:\.\d+)*\.?(?:\s+[^\n。！？.]{1,60})?"
    r"|[（(][a-zA-Z0-9][)）]\s*[^\n。！？.]{0,40}"
    r"|[■●▪◆►▸•]\s*[^\n。！？.]{0,60}"
    r")\s*$"
)
_CAPTION_PREFIX_PROSE_RE = re.compile(
    r"(?:根据|由|结合|对比|通过|参见|在\s*[^\n。！？]{0,30}$|"
    r"\b(?:results?\b|refer\b|comparing\b|as\s+|shown\b|see\b)|"
    r"^\s*(?:在|见)|"
    r"(?:^|\s)the\s+)",
    re.IGNORECASE,
)
_PREFIXED_CAPTION_RE = re.compile(
    r"(?:^|[\s)\]】》])(?:[Ff]igure|[Ff]ig\.?|[Ss]cheme|FIGURE|FIG\.?|SCHEME)\s+\d+[A-Za-z]?"
    r"(?:\s*[:.\-—]|\s+(?!中的|中观察|中可见)[A-Z(（\u4e00-\u9fff])"
)
_CAPTION_PROSE_GUARD_RE = re.compile(
    r"as\s+(?:shown|seen|illustrated|depicted)\s+in|"
    r"\b(?:shows?|showed|showing|indicates?|indicated|demonstrates?|demonstrated|"
    r"reveals?|revealed|suggests?|suggested|confirms?|confirmed|"
    r"increases?|increased|decreases?|decreased|improves?|improved|"
    r"enhances?|enhanced|reduces?|reduced|lowers?|lowered|raises?|raised|"
    r"higher|lower|because|therefore|thus|whereas|however|although|"
    r"measured|obtained|observed|consists?|was|were|results?\s+in|refer\s+to|comparing)\b|"
    r"表明|可知|说明|如图|显示|提高|降低|增强|改善|增加|减少|促进|抑制|"
    r"根据|在.{0,20}中|观察到|出现|测得|可见",
    re.IGNORECASE,
)


def is_literature_noise_hit(hit: SearchHit) -> bool:
    """True for non-substantive literature chunks that should not enter Top-k.

    Property cards and tables are never noise. Reference headings, journal
    front matter, short author lines, and bare section headings are.
    """

    if hit.chunk_kind == "property_card" or hit.block_type == "table":
        return False
    header = hit.header_context or ""
    body = hit.body_text or ""
    stripped = body.strip()
    if _REF_HEADER_RE.search(header):
        return True
    if _REF_HEADING_BODY_RE.fullmatch(stripped):
        return True
    if _BIB_ENTRY_RE.match(body) and _BIB_HINT_RE.search(body):
        return True
    if _FRONT_MATTER_RE.match(stripped):
        return True
    if len(stripped) <= 12 and stripped.casefold() in _SHORT_LABELS:
        return True
    if (
        len(stripped) < 220
        and _AFFIL_START_RE.match(stripped)
        and _AFFIL_INST_RE.search(stripped)
        and not _MECH_KEEP_RE.search(stripped)
    ):
        return True
    if (
        len(stripped) < 120
        and _AUTHOR_MARK_RE.search(stripped)
        and ("," in stripped or "，" in stripped)
        and "。" not in stripped
        and ". " not in stripped
    ):
        return True
    if "_heading_" in (hit.block_id or ""):
        return True
    if _english_paper_boilerplate(hit, header=header, body=stripped):
        return True
    header_stripped = header.strip()
    final = header_stripped.split(">")[-1].strip() if header_stripped else ""
    return stripped == final and len(stripped) < 160


def _strip_boiler_prefix(text: str) -> str:
    return _BOILER_PREFIX_RE.sub("", text).strip()


def _is_prefixed_caption_noise(body: str) -> bool:
    if not body or len(body) >= 320:
        return False
    if _CAPTION_PROSE_GUARD_RE.search(body):
        return False
    match = _PREFIXED_CAPTION_RE.search(body)
    if match is None or match.start() >= 120:
        return False
    prefix = body[: match.start()].strip()
    if not prefix:
        return False
    if not _CAPTION_PREFIX_LABEL_RE.match(prefix):
        return False
    return _CAPTION_PREFIX_PROSE_RE.search(prefix) is None


def _is_english_author_byline(body: str) -> bool:
    if not body or len(body) >= 350:
        return False
    if "。" in body or _EN_SENTENCE_BREAK_RE.search(body):
        return False
    if _EN_PROSE_KEEP_RE.search(body):
        return False
    has_footnote_mark = False
    has_affil_digits = False
    work = body.replace("\x00", "")
    if "\uf02a" in work:
        has_footnote_mark = True
        work = work.replace("\uf02a", "*")

    def _strip_sup(match: re.Match[str]) -> str:
        nonlocal has_affil_digits, has_footnote_mark
        inner = match.group(1)
        marked = False
        if any(ch.isdigit() or ch in _SUP_DIGIT_SET for ch in inner):
            has_affil_digits = True
            marked = True
        if any(ch in "*†‡§¶" for ch in inner):
            has_footnote_mark = True
            marked = True
        return " \x00 " if marked else " "

    def _strip_unicode_sup(match: re.Match[str]) -> str:
        nonlocal has_affil_digits, has_footnote_mark
        has_affil_digits = True
        if any(ch in "*†‡§¶" for ch in match.group(0)):
            has_footnote_mark = True
        return " \x00 "

    def _strip_footnote(match: re.Match[str]) -> str:
        nonlocal has_footnote_mark
        has_footnote_mark = True
        return " \x00 "

    def _strip_ascii_digits(match: re.Match[str]) -> str:
        nonlocal has_affil_digits
        has_affil_digits = True
        return " \x00 "

    work = _AUTHOR_HTML_SUP_RE.sub(_strip_sup, work)
    work = _AUTHOR_UNICODE_SUP_RE.sub(_strip_unicode_sup, work)
    has_initial = _AUTHOR_INITIAL_RE.search(work) is not None
    work = _AUTHOR_FOOTNOTE_MARK_RE.sub(_strip_footnote, work)
    work = _AUTHOR_SUPERSCRIPT_DIGIT_RE.sub(_strip_ascii_digits, work)
    work = work.replace("\\", " ")
    has_connector = _AUTHOR_CONNECTOR_RE.search(work) is not None
    raw_parts = _AUTHOR_PART_SPLIT_RE.split(work)
    parts: list[str] = []
    marked_single_surnames = 0
    for raw in raw_parts:
        part_marked = "\x00" in raw
        part = " ".join(raw.replace("\x00", " ").split()).strip(" .")
        if not part or part.isdigit() or re.fullmatch(r"[\d,\s\-]+", part):
            continue
        if _AUTHOR_NON_NAME_WORD_RE.search(part):
            return False
        tokens = part.split()
        if (
            len(tokens) == 1
            and part_marked
            and _AUTHOR_SINGLE_SURNAME_RE.fullmatch(tokens[0])
        ):
            marked_single_surnames += 1
            continue
        if not (2 <= len(tokens) <= 4):
            return False
        if not all(_AUTHOR_TOKEN_RE.fullmatch(tok) for tok in tokens):
            return False
        parts.append(part)
    if marked_single_surnames >= 1 and len(parts) >= 1 and has_connector:
        return True
    if len(parts) < 2:
        return False
    return has_footnote_mark or has_affil_digits or has_connector or has_initial


def _english_paper_boilerplate(hit: SearchHit, *, header: str, body: str) -> bool:
    """Journal boilerplate and standalone/prefixed captions on non-table paper chunks."""

    if hit.chunk_kind != "parsed_chunk" or hit.block_type == "table":
        return False
    if hit.doc_type in {"PAPER", "PATENT"} and (
        _STANDALONE_CAPTION_RE.match(body) is not None or _is_prefixed_caption_noise(body)
    ):
        return True
    if hit.doc_type != "PAPER":
        return False
    section = str(getattr(hit, "section_path", None) or header or "")
    tail = section.split(">")[-1].strip() if section else ""
    tail_clean = _strip_boiler_prefix(tail) if tail else ""
    if tail_clean and (_EN_BOILER_RE.match(tail_clean) or _RECEIVED_ACCEPTED_RE.match(tail_clean)):
        return True
    body_clean = _strip_boiler_prefix(body) if body else ""
    if body_clean and (
        _EN_BOILER_RE.match(body_clean) or _RECEIVED_ACCEPTED_RE.match(body_clean)
    ):
        return True
    if body and _MID_BLOCK_EN_BOILER_RE.search(body):
        return True
    if _is_english_author_byline(body):
        return True
    if body_clean and len(body) < 450:
        if _EN_UNCONDITIONAL_META_RE.match(body_clean):
            return True
        if _EN_OPEN_ACCESS_BOILER_RE.match(body_clean):
            return True
        if (
            not _EN_SUBSTANTIVE_VERB_RE.search(body)
            and "@" in body
            and _EN_CONTACT_HINT_RE.search(body)
        ):
            return True
    if body and "@" in body and len(body) < 260 and not _MECH_KEEP_RE.search(body):
        return True
    if (
        body_clean
        and len(body) < 180
        and _EN_JOURNAL_STUB_RE.match(body_clean)
        and not _EN_SUBSTANTIVE_VERB_RE.search(body)
    ):
        return True
    if body and len(body) <= 600:
        for line in body.splitlines():
            line_clean = _strip_boiler_prefix(line)
            if line_clean and _EN_BOILER_HEADER_LINE_RE.match(line_clean):
                return True
    return len(body) <= 450 and _ORCID_META_RE.search(body) is not None


def select_diverse_ranked_hits(
    ranked: Sequence[tuple[SearchHit, float]],
    *,
    top_k: int,
    max_chunks_per_doc: int | None,
    min_relevance_score: float = 0.25,
    min_score_ratio: float = 0.55,
) -> list[tuple[SearchHit, float]]:
    """Select up to ``top_k`` reranked hits with a per-document diversity cap.

    Pass 1 prefers up to ``max_chunks_per_doc`` chunks per document whose score
    meets ``diversity_floor = max(min_relevance_score, best_score * min_score_ratio)``
    (always allowing the top-ranked hit so downstream abstention sees ``best``).
    Pass 2 gracefully backfills remaining slots from deferred hits in original
    descending rerank order so strong extra chunks from the lead paper beat
    low-relevance noise from unrelated papers. The final list is ordered by
    descending score with original rank index as stable tie-breaker.
    """

    if not ranked or top_k <= 0:
        return []
    if max_chunks_per_doc is None or max_chunks_per_doc <= 0 or top_k <= max_chunks_per_doc:
        return list(ranked[:top_k])

    best_score = ranked[0][1]
    diversity_floor = (
        max(min_relevance_score, best_score * min_score_ratio)
        if best_score > 0
        else min_relevance_score
    )

    doc_counts: dict[str, int] = {}
    selected: list[tuple[int, SearchHit, float]] = []
    deferred: list[tuple[int, SearchHit, float]] = []

    for idx, (hit, score) in enumerate(ranked):
        if len(selected) >= top_k:
            break
        if idx == 0:
            selected.append((idx, hit, score))
            doc_counts[hit.doc_id] = doc_counts.get(hit.doc_id, 0) + 1
            continue
        count = doc_counts.get(hit.doc_id, 0)
        if count < max_chunks_per_doc and score >= diversity_floor:
            selected.append((idx, hit, score))
            doc_counts[hit.doc_id] = count + 1
        else:
            deferred.append((idx, hit, score))

    if len(selected) < top_k:
        for item in deferred:
            selected.append(item)
            if len(selected) >= top_k:
                break

    selected.sort(key=lambda item: (-item[2], item[0]))
    return [(hit, score) for _idx, hit, score in selected]


def _item_dict(item: EvidenceItem) -> dict[str, Any]:
    data = asdict(item)
    data["channels"] = list(item.channels)
    return data


def _evidence(hit: SearchHit, *, rerank_score: float | None = None) -> EvidenceItem:
    role = classify_evidence_role(hit)
    return EvidenceItem(
        chunk_id=hit.chunk_id,
        chunk_kind=hit.chunk_kind,
        block_type=hit.block_type,
        evidence_role=role,
        can_promote_numbers_as_verified_fact=role == "verified_property_card",
        doc_id=hit.doc_id,
        block_id=hit.block_id,
        doc_type=hit.doc_type,
        polymer_family=hit.polymer_family,
        canonical_grade=hit.canonical_grade,
        page_no=hit.page_no,
        bbox_json=hit.bbox_json,
        trust_level=hit.trust_level,
        scope_tag=hit.scope_tag,
        header_context=hit.header_context,
        body_text=hit.body_text,
        footnote_text=hit.footnote_text,
        searchable_text=hit.searchable_text,
        retrieval_score=hit.score,
        rerank_score=rerank_score,
        channels=tuple(hit.channels),
    )


@dataclass
class HybridRetriever:
    """Route a question and run the gate, literature search, or both.

    ``search_literature`` is the Mode B helper Stage 4 can call directly.
    """

    index_store: VectorIndexBackend
    embed_fn: Embedder
    rerank_fn: RerankFn | None = None
    database_url: str | None = None
    conn: Any = None
    config: RetrievalConfig | None = None
    llm_parser: LLMParser | None = None
    bilingual_rewriter: BilingualRewriteFn | None = None
    alias_cache_ttl_s: float = 30.0
    _alias_lock: threading.Lock = field(
        default_factory=threading.Lock,
        init=False,
        repr=False,
        compare=False,
    )
    _alias_cache: tuple[float, dict[str, list[str]]] | None = field(
        default=None,
        init=False,
        repr=False,
        compare=False,
    )

    def clear_alias_cache(self) -> None:
        """Drop the database-url alias registry so the next lookup reloads it."""

        with self._alias_lock:
            self._alias_cache = None

    def query(
        self,
        query_text: str,
        *,
        structured_query: MultiPropertyFilterQuery | None = None,
        caller_scope_filter: str = "public",
        allow_cross_doc_join: bool = False,
        min_trust_level: TrustLevel | None = None,
        config: RetrievalConfig | None = None,
        alias_registry: Mapping[str, Any] | None = None,
        polymer_family: str | None = None,
        doc_type: str | None = None,
        canonical_grade: str | None = None,
        on_stage: StageCallback | None = None,
        on_structured: StructuredCallback | None = None,
    ) -> QueryResponse:
        """Answer ``query_text`` under ``config`` or this retriever's config.

        A caller-supplied ``structured_query`` forces Mode A, or Mode C when
        the text also asks for a mechanism, but only while routing is enabled.
        Ablation configs ignore that object and stay on Mode B.

        ``polymer_family``, ``doc_type``, and ``canonical_grade`` are optional
        literature filters. ``None`` leaves the retrieval filter unchanged.
        They apply to Mode B, to Mode C mechanism hits, and to Mode A
        supplementary chunks. Existing callers that omit them stay on the
        previous filter.
        """

        if not isinstance(query_text, str):
            raise TypeError("query_text must be a string")
        cfg = config if config is not None else (self.config or RetrievalConfig())
        _emit_stage(on_stage, "routing")
        aliases = self._resolve_aliases(alias_registry)
        decision = route_query(
            query_text,
            enable_mode_a_routing=cfg.enable_mode_a_routing,
            alias_registry=aliases,
        )
        if structured_query is not None and cfg.enable_mode_a_routing:
            reasons = decision.trigger_reasons or ("explicit_structured_query",)
            mode = "C" if decision.has_mechanism_intent else "A"
            decision = RouteDecision(
                mode=mode,
                triggered_mode_a=True,
                trigger_reasons=tuple(reasons),
                has_mechanism_intent=decision.has_mechanism_intent,
                routing_enabled=True,
            )
        if decision.mode == "B":
            return self._mode_b(
                query_text,
                decision=decision,
                caller_scope_filter=caller_scope_filter,
                config=cfg,
                alias_registry=aliases,
                polymer_family=polymer_family,
                doc_type=doc_type,
                canonical_grade=canonical_grade,
                on_stage=on_stage,
            )
        rerank_emitted = False
        rerank_lock = threading.Lock()

        def _stage_once(stage: str, detail: dict[str, Any]) -> None:
            nonlocal rerank_emitted
            if stage == "reranking":
                with rerank_lock:
                    if rerank_emitted:
                        return
                    rerank_emitted = True
            _emit_stage(on_stage, stage, detail)

        if decision.mode == "A":
            gated = self._run_gate(
                query_text,
                decision=decision,
                structured_query=structured_query,
                caller_scope_filter=caller_scope_filter,
                allow_cross_doc_join=allow_cross_doc_join,
                min_trust_level=min_trust_level,
                config=cfg,
                alias_registry=aliases,
                polymer_family=polymer_family,
                doc_type=doc_type,
                canonical_grade=canonical_grade,
                on_stage=_stage_once,
            )
            if not gated.abstained and gated.gated_structured_facts is not None:
                _emit_structured(on_structured, decision, gated.gated_structured_facts)
            return gated

        mech_with_family, raw_mech_clause = _extract_mechanism_subquery_parts(query_text)
        mech_cfg = replace(cfg, include_property_cards=False)
        candidates = [
            c for c in dict.fromkeys((mech_with_family, raw_mech_clause, query_text.strip())) if c
        ]

        def _run_mode_c_literature(
            stage_cb: StageCallback | None,
        ) -> tuple[LiteratureSearchResult, str]:
            primary_en_query: str | None = None
            if (
                mech_cfg.enable_bilingual_retrieval
                and self.bilingual_rewriter is not None
                and candidates
                and is_chinese_dominant(candidates[0])
            ):
                primary_en_query = self._rewrite_bilingual_en(candidates[0])
            batch_targets: list[str] = []
            if mech_cfg.use_dense:
                if len(candidates) >= 2:
                    batch_targets.extend(candidates[:2])
                elif candidates and primary_en_query:
                    batch_targets.append(candidates[0])
                if primary_en_query:
                    batch_targets.append(primary_en_query)
            pre_vecs = self._embed_batch(batch_targets) if batch_targets else {}
            result = LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="no_evidence",
            )
            matched_candidate = mech_with_family
            for idx, candidate in enumerate(candidates):
                cand_en_query = primary_en_query if idx == 0 else None
                cand_en_vec = (
                    pre_vecs.get(cand_en_query) if cand_en_query is not None else None
                )
                result = self._search_literature_impl(
                    candidate,
                    caller_scope_filter=caller_scope_filter,
                    config=mech_cfg,
                    alias_registry=aliases,
                    polymer_family=polymer_family,
                    doc_type=doc_type,
                    canonical_grade=canonical_grade,
                    on_stage=stage_cb,
                    emit_retrieving=False,
                    precomputed_vector=pre_vecs.get(candidate),
                    precomputed_en_query=cand_en_query,
                    precomputed_en_vector=cand_en_vec,
                    bilingual_already_attempted=(idx == 0 and primary_en_query is None and (
                        mech_cfg.enable_bilingual_retrieval
                        and self.bilingual_rewriter is not None
                        and is_chinese_dominant(candidate)
                    )),
                )
                if not result.abstained and result.items:
                    matched_candidate = candidate
                    break
            return result, matched_candidate

        can_parallel = (
            self.conn is None
            and not cfg.fetch_mode_a_supplementary_context
            and getattr(self.index_store, "_conn", None) is None
        )
        if can_parallel:
            parsed, parse_abstained = self._parse_gate_query(
                query_text,
                decision=decision,
                structured_query=structured_query,
                caller_scope_filter=caller_scope_filter,
                allow_cross_doc_join=allow_cross_doc_join,
                min_trust_level=min_trust_level,
                config=cfg,
                alias_registry=aliases,
                on_stage=_stage_once,
            )
            if parse_abstained is not None:
                return parse_abstained
            if parsed is None:
                return _response(
                    query=query_text,
                    route=decision,
                    config=cfg,
                    abstained=True,
                    reason="structured_parse_failed",
                )

            stage_lock = threading.Lock()
            gate_passed = threading.Event()
            gate_aborted = threading.Event()
            buffered_stages: list[tuple[str, dict[str, Any]]] = []

            def _speculative_stage(stage: str, detail: dict[str, Any]) -> None:
                live = False
                with stage_lock:
                    if gate_aborted.is_set():
                        return
                    if gate_passed.is_set():
                        live = True
                    else:
                        buffered_stages.append((stage, detail))
                if live:
                    _stage_once(stage, detail)

            lit_future = _MODE_C_SPECULATIVE_POOL.submit(
                _run_mode_c_literature,
                _speculative_stage,
            )
            lit_future.add_done_callback(_swallow_detached)
            try:
                gated = self._execute_parsed_gate(
                    query_text,
                    parsed,
                    decision=decision,
                    caller_scope_filter=caller_scope_filter,
                    config=cfg,
                    alias_registry=aliases,
                    polymer_family=polymer_family,
                    doc_type=doc_type,
                    canonical_grade=canonical_grade,
                    on_stage=_stage_once,
                )
            except BaseException:
                with stage_lock:
                    gate_aborted.set()
                    buffered_stages.clear()
                lit_future.cancel()
                raise

            if gated.abstained:
                with stage_lock:
                    gate_aborted.set()
                    buffered_stages.clear()
                lit_future.cancel()
                return gated

            if gated.gated_structured_facts is not None:
                _emit_structured(on_structured, decision, gated.gated_structured_facts)

            with stage_lock:
                gate_passed.set()
                to_flush = list(buffered_stages)
                buffered_stages.clear()
            for st, det in to_flush:
                _stage_once(st, det)

            literature, matched_candidate = lit_future.result()
        else:
            gated = self._run_gate(
                query_text,
                decision=decision,
                structured_query=structured_query,
                caller_scope_filter=caller_scope_filter,
                allow_cross_doc_join=allow_cross_doc_join,
                min_trust_level=min_trust_level,
                config=cfg,
                alias_registry=aliases,
                polymer_family=polymer_family,
                doc_type=doc_type,
                canonical_grade=canonical_grade,
                on_stage=_stage_once,
            )
            if gated.abstained:
                return gated
            if gated.gated_structured_facts is not None:
                _emit_structured(on_structured, decision, gated.gated_structured_facts)
            literature, matched_candidate = _run_mode_c_literature(_stage_once)

        mechanism = [] if literature.abstained else literature.items
        return _response(
            query=query_text,
            route=decision,
            config=cfg,
            gated=gated.gated_structured_facts,
            supplementary=gated.supplementary_context,
            mechanism=mechanism,
            mechanism_query=matched_candidate,
            bilingual_en_query=literature.bilingual_en_query,
        )

    def search_literature(
        self,
        query_text: str,
        *,
        caller_scope_filter: str = "public",
        config: RetrievalConfig | None = None,
        alias_registry: Mapping[str, Any] | None = None,
        polymer_family: str | None = None,
        doc_type: str | None = None,
        canonical_grade: str | None = None,
        on_stage: StageCallback | None = None,
    ) -> LiteratureSearchResult:
        """Hybrid literature search for Mode B and for ``search_literature_evidence``.

        This method does not route. ``E1``–``E3`` pass only ``parsed_chunk``.
        ``E4a`` and ``E4b`` also pass ``property_card``. Optional
        ``polymer_family``, ``doc_type``, and ``canonical_grade`` narrow the
        same ``RetrievalFilter``. ``None`` does not add a clause.
        """

        return self._search_literature_impl(
            query_text,
            caller_scope_filter=caller_scope_filter,
            config=config,
            alias_registry=alias_registry,
            polymer_family=polymer_family,
            doc_type=doc_type,
            canonical_grade=canonical_grade,
            on_stage=on_stage,
            emit_retrieving=True,
        )

    def _rewrite_bilingual_en(self, query_text: str) -> str | None:
        if self.bilingual_rewriter is None or not is_chinese_dominant(query_text):
            return None
        try:
            raw = self.bilingual_rewriter(query_text)
        except Exception:  # noqa: BLE001 - degrade gracefully to glossary fallback
            raw = build_glossary_fallback_en_query(query_text)
        if not isinstance(raw, str):
            return None
        normalized = " ".join(raw.split())
        if not normalized:
            return None
        if normalized.casefold() == " ".join(query_text.split()).casefold():
            return None
        if is_chinese_dominant(normalized):
            return None
        return normalized

    @staticmethod
    def _rrf_merge_hits(
        zh_hits: Sequence[SearchHit],
        en_hits: Sequence[SearchHit],
        *,
        rrf_k: int,
        limit: int,
    ) -> list[SearchHit]:
        scores: dict[str, float] = {}
        first_seen: dict[str, tuple[int, SearchHit]] = {}
        channels_by_id: dict[str, list[str]] = {}
        order_idx = 0
        for bucket in (zh_hits, en_hits):
            for rank_1based, hit in enumerate(bucket, start=1):
                cid = hit.chunk_id
                scores[cid] = scores.get(cid, 0.0) + 1.0 / (rrf_k + rank_1based)
                if cid not in first_seen:
                    first_seen[cid] = (order_idx, hit)
                    order_idx += 1
                    channels_by_id[cid] = list(dict.fromkeys(hit.channels))
                else:
                    existing = channels_by_id[cid]
                    for ch in hit.channels:
                        if ch not in existing:
                            existing.append(ch)
        ordered_ids = sorted(
            scores,
            key=lambda cid: (-scores[cid], first_seen[cid][0]),
        )[:limit]
        return [
            replace(
                first_seen[cid][1],
                score=scores[cid],
                channels=tuple(channels_by_id[cid]),
            )
            for cid in ordered_ids
        ]

    def _search_bilingual_literature(
        self,
        query_text: str,
        en_query: str,
        *,
        retrieval_filter: RetrievalFilter,
        cfg: RetrievalConfig,
        aliases: Mapping[str, Any] | None,
        canonical_grade: str | None,
        on_stage: StageCallback | None,
        precomputed_vector: Sequence[float] | None,
        precomputed_en_vector: Sequence[float] | None,
    ) -> LiteratureSearchResult:
        zh_vec = precomputed_vector
        en_vec = precomputed_en_vector
        if cfg.use_dense:
            to_embed: list[str] = []
            if zh_vec is None:
                to_embed.append(query_text)
            if en_vec is None:
                to_embed.append(en_query)
            if to_embed:
                embedded = self._embed_batch(to_embed)
                if zh_vec is None:
                    zh_vec = embedded.get(query_text)
                if en_vec is None:
                    en_vec = embedded.get(en_query)

        def _recall_one(
            q_text: str,
            q_vec: Sequence[float] | None,
        ) -> tuple[list[SearchHit], list[SearchHit]]:
            raw_hits = self._search(
                q_text,
                retrieval_filter,
                cfg,
                aliases,
                query_vector=q_vec,
            )
            if raw_hits and cfg.filter_literature_noise:
                clean_hits = self._filter_literature_noise(
                    q_text,
                    retrieval_filter,
                    cfg,
                    aliases,
                    raw_hits,
                    query_vector=q_vec,
                    allow_unfiltered_fallback=False,
                )
            else:
                clean_hits = raw_hits
            return clean_hits, raw_hits

        zh_clean: list[SearchHit] = []
        zh_raw: list[SearchHit] = []
        en_clean: list[SearchHit] = []
        en_raw: list[SearchHit] = []
        zh_err: Exception | None = None
        en_err: Exception | None = None

        use_threads = getattr(self.index_store, "_conn", None) is None
        if use_threads:
            zh_future = _BILINGUAL_POOL.submit(_recall_one, query_text, zh_vec)
            en_future = _BILINGUAL_POOL.submit(_recall_one, en_query, en_vec)
            zh_future.add_done_callback(_swallow_detached)
            en_future.add_done_callback(_swallow_detached)
            try:
                zh_clean, zh_raw = zh_future.result()
            except Exception as exc:  # noqa: BLE001 - degrade to surviving branch
                zh_err = exc
                logger.warning("bilingual ZH recall branch failed: %s", exc)
            try:
                en_clean, en_raw = en_future.result()
            except Exception as exc:  # noqa: BLE001 - degrade to surviving branch
                en_err = exc
                logger.warning("bilingual EN recall branch failed: %s", exc)
        else:
            try:
                zh_clean, zh_raw = _recall_one(query_text, zh_vec)
            except Exception as exc:  # noqa: BLE001 - degrade to surviving branch
                zh_err = exc
                logger.warning("bilingual ZH recall branch failed: %s", exc)
            try:
                en_clean, en_raw = _recall_one(en_query, en_vec)
            except Exception as exc:  # noqa: BLE001 - degrade to surviving branch
                en_err = exc
                logger.warning("bilingual EN recall branch failed: %s", exc)

        if zh_err is not None and en_err is not None:
            raise zh_err

        if not zh_clean and not en_clean:
            zh_hits = zh_raw[: cfg.recall_k]
            en_hits = en_raw[: cfg.recall_k]
        else:
            zh_hits = zh_clean
            en_hits = en_clean

        merged = self._rrf_merge_hits(
            zh_hits,
            en_hits,
            rrf_k=cfg.rrf_k,
            limit=max(cfg.recall_k, 24),
        )
        if not merged:
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="no_evidence",
                bilingual_en_query=en_query,
            )
        if not cfg.use_rerank:
            return LiteratureSearchResult(
                items=[_evidence(hit) for hit in merged[: cfg.top_k]],
                abstained=False,
                abstention_reason=None,
                bilingual_en_query=en_query,
            )
        if self.rerank_fn is None:
            raise RuntimeError(_RERANK_REQUIRED)
        _emit_stage(on_stage, "reranking", {"candidates": len(merged)})

        zh_indexed: list[tuple[int, SearchHit]] = []
        en_indexed: list[tuple[int, SearchHit]] = []
        for idx, hit in enumerate(merged):
            if is_chinese_dominant(hit.body_text or hit.searchable_text):
                zh_indexed.append((idx, hit))
            else:
                en_indexed.append((idx, hit))

        def _rerank_bucket(
            q_text: str,
            indexed: list[tuple[int, SearchHit]],
        ) -> list[tuple[int, SearchHit, float]]:
            if not indexed:
                return []
            bucket_hits = [hit for _idx, hit in indexed]
            idx_by_chunk = {hit.chunk_id: idx for idx, hit in indexed}
            scored = rerank_hits(
                q_text,
                bucket_hits,
                rerank_fn=self.rerank_fn,  # type: ignore[arg-type]
                top_k=len(bucket_hits),
            )
            return [
                (idx_by_chunk[hit.chunk_id], hit, score)
                for hit, score in scored
                if hit.chunk_id in idx_by_chunk
            ]

        if zh_indexed and en_indexed:
            zh_rerank_future = _BILINGUAL_POOL.submit(_rerank_bucket, query_text, zh_indexed)
            en_rerank_future = _BILINGUAL_POOL.submit(_rerank_bucket, en_query, en_indexed)
            zh_rerank_future.add_done_callback(_swallow_detached)
            en_rerank_future.add_done_callback(_swallow_detached)
            zh_scored: list[tuple[int, SearchHit, float]] = []
            en_scored: list[tuple[int, SearchHit, float]] = []
            zh_rerank_err: Exception | None = None
            en_rerank_err: Exception | None = None
            try:
                zh_scored = zh_rerank_future.result()
            except Exception as exc:  # noqa: BLE001 - degrade to surviving rerank bucket
                zh_rerank_err = exc
                logger.warning("bilingual ZH rerank bucket failed: %s", exc)
            try:
                en_scored = en_rerank_future.result()
            except Exception as exc:  # noqa: BLE001 - degrade to surviving rerank bucket
                en_rerank_err = exc
                logger.warning("bilingual EN rerank bucket failed: %s", exc)
            if zh_rerank_err is not None and en_rerank_err is not None:
                raise zh_rerank_err
            combined_scored = zh_scored + en_scored
        elif zh_indexed:
            combined_scored = _rerank_bucket(query_text, zh_indexed)
        else:
            combined_scored = _rerank_bucket(en_query, en_indexed)

        if not combined_scored:
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="no_evidence",
                bilingual_en_query=en_query,
            )
        combined_scored.sort(key=lambda item: (-item[2], item[0]))
        ranked: list[tuple[SearchHit, float]] = [
            (hit, score) for _idx, hit, score in combined_scored
        ]
        diversity_active = (
            cfg.max_chunks_per_doc is not None
            and cfg.max_chunks_per_doc > 0
            and cfg.top_k > cfg.max_chunks_per_doc
            and canonical_grade is None
        )
        if diversity_active:
            ranked = select_diverse_ranked_hits(
                ranked,
                top_k=cfg.top_k,
                max_chunks_per_doc=cfg.max_chunks_per_doc,
                min_relevance_score=cfg.min_relevance_score,
                min_score_ratio=cfg.diversity_min_score_ratio,
            )
        else:
            ranked = ranked[: cfg.top_k]
        best = ranked[0][1]
        if best < cfg.min_relevance_score:
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="low_relevance",
                bilingual_en_query=en_query,
            )
        return LiteratureSearchResult(
            items=[_evidence(hit, rerank_score=score) for hit, score in ranked],
            abstained=False,
            abstention_reason=None,
            bilingual_en_query=en_query,
        )

    def _search_literature_impl(
        self,
        query_text: str,
        *,
        caller_scope_filter: str = "public",
        config: RetrievalConfig | None = None,
        alias_registry: Mapping[str, Any] | None = None,
        polymer_family: str | None = None,
        doc_type: str | None = None,
        canonical_grade: str | None = None,
        on_stage: StageCallback | None = None,
        emit_retrieving: bool = True,
        precomputed_vector: Sequence[float] | None = None,
        precomputed_en_query: str | None = None,
        precomputed_en_vector: Sequence[float] | None = None,
        bilingual_already_attempted: bool = False,
    ) -> LiteratureSearchResult:
        cfg = config if config is not None else (self.config or RetrievalConfig())
        if emit_retrieving:
            _emit_stage(on_stage, "retrieving", {"mode": "B", "trigger_reasons": []})
        aliases = self._resolve_aliases(alias_registry)
        kinds = ("parsed_chunk", "property_card") if cfg.include_property_cards else ("parsed_chunk",)
        retrieval_filter = RetrievalFilter(
            is_searchable=True,
            caller_scope_filter=caller_scope_filter,
            chunk_kinds=kinds,
            polymer_family=polymer_family,
            doc_type=doc_type,
            canonical_grade=canonical_grade,
        )
        if (
            cfg.enable_bilingual_retrieval
            and self.bilingual_rewriter is not None
            and is_chinese_dominant(query_text)
        ):
            en_query = precomputed_en_query
            if en_query is None and not bilingual_already_attempted:
                en_query = self._rewrite_bilingual_en(query_text)
            if en_query:
                return self._search_bilingual_literature(
                    query_text,
                    en_query,
                    retrieval_filter=retrieval_filter,
                    cfg=cfg,
                    aliases=aliases,
                    canonical_grade=canonical_grade,
                    on_stage=on_stage,
                    precomputed_vector=precomputed_vector,
                    precomputed_en_vector=precomputed_en_vector,
                )
        if cfg.use_dense:
            query_vector = (
                precomputed_vector
                if precomputed_vector is not None
                else self._embed_query(query_text)
            )
        else:
            query_vector = None
        hits = self._search(
            query_text,
            retrieval_filter,
            cfg,
            aliases,
            query_vector=query_vector,
        )
        if not hits:
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="no_evidence",
            )
        if cfg.filter_literature_noise:
            hits = self._filter_literature_noise(
                query_text,
                retrieval_filter,
                cfg,
                aliases,
                hits,
                query_vector=query_vector,
            )
        if not hits:
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="no_evidence",
            )
        if not cfg.use_rerank:
            return LiteratureSearchResult(
                items=[_evidence(hit) for hit in hits[: cfg.top_k]],
                abstained=False,
                abstention_reason=None,
            )
        if self.rerank_fn is None:
            raise RuntimeError(_RERANK_REQUIRED)
        _emit_stage(on_stage, "reranking", {"candidates": len(hits)})
        diversity_active = (
            cfg.max_chunks_per_doc is not None
            and cfg.max_chunks_per_doc > 0
            and cfg.top_k > cfg.max_chunks_per_doc
            and canonical_grade is None
        )
        rerank_top_k = len(hits) if diversity_active else cfg.top_k
        ranked = rerank_hits(query_text, hits, rerank_fn=self.rerank_fn, top_k=rerank_top_k)
        if not ranked:
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="no_evidence",
            )
        if diversity_active:
            ranked = select_diverse_ranked_hits(
                ranked,
                top_k=cfg.top_k,
                max_chunks_per_doc=cfg.max_chunks_per_doc,
                min_relevance_score=cfg.min_relevance_score,
                min_score_ratio=cfg.diversity_min_score_ratio,
            )
        best = ranked[0][1]
        if best < cfg.min_relevance_score:
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="low_relevance",
            )
        return LiteratureSearchResult(
            items=[_evidence(hit, rerank_score=score) for hit, score in ranked],
            abstained=False,
            abstention_reason=None,
        )

    def _resolve_aliases(
        self,
        alias_registry: Mapping[str, Any] | None,
    ) -> Mapping[str, Any] | None:
        if alias_registry is not None:
            return alias_registry
        if self.conn is not None:
            return load_approved_alias_registry(self.conn)
        if not self.database_url:
            return None
        if self.alias_cache_ttl_s <= 0:
            return self._load_aliases_from_database()
        now = time.monotonic()
        with self._alias_lock:
            cached = self._alias_cache
            if cached is not None and now < cached[0]:
                return cached[1]
        loaded = self._load_aliases_from_database()
        expires_at = time.monotonic() + self.alias_cache_ttl_s
        with self._alias_lock:
            cached = self._alias_cache
            now = time.monotonic()
            if cached is not None and now < cached[0]:
                return cached[1]
            self._alias_cache = (expires_at, loaded)
            return loaded

    def _load_aliases_from_database(self) -> dict[str, list[str]]:
        with connect(self.database_url) as conn:
            return load_approved_alias_registry(conn)

    def _filter_literature_noise(
        self,
        query_text: str,
        retrieval_filter: RetrievalFilter,
        cfg: RetrievalConfig,
        alias_registry: Mapping[str, Any] | None,
        hits: list[SearchHit],
        query_vector: Sequence[float] | None = None,
        *,
        allow_unfiltered_fallback: bool = True,
    ) -> list[SearchHit]:
        """Drop literature noise, over-fetching only when the first page is full.

        The first ``hybrid_search`` always uses ``recall_k``. A second call
        with ``max(recall_k, 40)`` runs only when that page is saturated and
        too few substantive hits remain. When ``allow_unfiltered_fallback`` is
        true, an empty clean list falls back to the unfiltered page so a tiny
        synthetic fixture does not abstain.
        """

        page = hits
        clean = [hit for hit in page if not is_literature_noise_hit(hit)]
        fetch_k = max(cfg.recall_k, 40)
        if len(page) >= cfg.recall_k and len(clean) < cfg.recall_k and fetch_k > cfg.recall_k:
            wider = self._search(
                query_text,
                retrieval_filter,
                cfg,
                alias_registry,
                top_k=fetch_k,
                query_vector=query_vector,
            )
            if wider:
                page = wider
                clean = [hit for hit in page if not is_literature_noise_hit(hit)]
        if clean:
            return clean[: cfg.recall_k]
        if allow_unfiltered_fallback:
            return page[: cfg.recall_k]
        return []

    def _embed_query(self, query_text: str) -> Sequence[float]:
        vectors = self.embed_fn([query_text])
        if isinstance(vectors, str) or not vectors:
            raise RuntimeError("embed_fn returned no vector")
        return vectors[0]

    def _embed_batch(self, texts: Sequence[str]) -> dict[str, Sequence[float]]:
        unique_texts = [text for text in dict.fromkeys(texts) if text]
        if not unique_texts:
            return {}
        raw_vectors = self.embed_fn(unique_texts)
        if isinstance(raw_vectors, str):
            return {text: self._embed_query(text) for text in unique_texts}
        vectors = list(raw_vectors)
        if len(vectors) == len(unique_texts):
            return dict(zip(unique_texts, vectors, strict=True))
        return {text: self._embed_query(text) for text in unique_texts}

    def _search(
        self,
        query_text: str,
        retrieval_filter: RetrievalFilter,
        cfg: RetrievalConfig,
        alias_registry: Mapping[str, Any] | None,
        top_k: int | None = None,
        query_vector: Sequence[float] | None = None,
    ) -> list[SearchHit]:
        vector = None
        if cfg.use_dense:
            vector = query_vector if query_vector is not None else self._embed_query(query_text)
        return list(
            self.index_store.hybrid_search(
                query_text,
                query_vector=vector,
                retrieval_filter=retrieval_filter,
                top_k=cfg.recall_k if top_k is None else top_k,
                use_dense=cfg.use_dense,
                use_bm25=cfg.use_bm25,
                use_exact=cfg.use_exact,
                rrf_k=cfg.rrf_k,
                alias_registry=alias_registry,
            )
        )

    def _mode_b(
        self,
        query_text: str,
        *,
        decision: RouteDecision,
        caller_scope_filter: str,
        config: RetrievalConfig,
        alias_registry: Mapping[str, Any] | None,
        polymer_family: str | None = None,
        doc_type: str | None = None,
        canonical_grade: str | None = None,
        on_stage: StageCallback | None = None,
    ) -> QueryResponse:
        _emit_stage(
            on_stage,
            "retrieving",
            {"mode": decision.mode, "trigger_reasons": list(decision.trigger_reasons)},
        )
        literature = self._search_literature_impl(
            query_text,
            caller_scope_filter=caller_scope_filter,
            config=config,
            alias_registry=alias_registry,
            polymer_family=polymer_family,
            doc_type=doc_type,
            canonical_grade=canonical_grade,
            on_stage=on_stage,
            emit_retrieving=False,
        )
        if literature.abstained:
            return _response(
                query=query_text,
                route=decision,
                config=config,
                abstained=True,
                reason=literature.abstention_reason,
                bilingual_en_query=literature.bilingual_en_query,
            )
        return _response(
            query=query_text,
            route=decision,
            config=config,
            mechanism=literature.items,
            bilingual_en_query=literature.bilingual_en_query,
        )

    def _parse_gate_query(
        self,
        query_text: str,
        *,
        decision: RouteDecision,
        structured_query: MultiPropertyFilterQuery | None,
        caller_scope_filter: str,
        allow_cross_doc_join: bool,
        min_trust_level: TrustLevel | None,
        config: RetrievalConfig,
        alias_registry: Mapping[str, Any] | None,
        on_stage: StageCallback | None = None,
    ) -> tuple[MultiPropertyFilterQuery | None, QueryResponse | None]:
        _emit_stage(
            on_stage,
            "retrieving",
            {"mode": decision.mode, "trigger_reasons": list(decision.trigger_reasons)},
        )
        try:
            if structured_query is None:
                parsed = parse_structured_query(
                    query_text,
                    caller_scope_filter=caller_scope_filter,
                    allow_cross_doc_join=allow_cross_doc_join,
                    min_trust_level=min_trust_level,
                    alias_registry=alias_registry,
                    llm_parser=self.llm_parser,
                )
            else:
                parsed = structured_query.model_copy(
                    update={
                        "caller_scope_filter": caller_scope_filter,
                        "allow_cross_doc_join": allow_cross_doc_join,
                        "min_trust_level": min_trust_level,
                    }
                )
        except StructuredParseError as exc:
            reason = (
                "unsupported_polymer_family"
                if str(exc) == "unsupported_polymer_family"
                else "structured_parse_failed"
            )
            return None, _response(
                query=query_text,
                route=decision,
                config=config,
                abstained=True,
                reason=reason,
            )
        return parsed, None

    def _execute_parsed_gate(
        self,
        query_text: str,
        parsed: MultiPropertyFilterQuery,
        *,
        decision: RouteDecision,
        caller_scope_filter: str,
        config: RetrievalConfig,
        alias_registry: Mapping[str, Any] | None,
        polymer_family: str | None = None,
        doc_type: str | None = None,
        canonical_grade: str | None = None,
        on_stage: StageCallback | None = None,
    ) -> QueryResponse:
        gated = execute_pg_gate(parsed, conn=self.conn, database_url=self.database_url)
        if gated.abstained:
            return _response(
                query=query_text,
                route=decision,
                config=config,
                abstained=True,
                reason="empty_intersection",
                gated=gated,
            )
        supplementary = self._supplementary(
            query_text,
            gated,
            caller_scope_filter=caller_scope_filter,
            config=config,
            alias_registry=alias_registry,
            polymer_family=polymer_family,
            doc_type=doc_type,
            canonical_grade=canonical_grade,
            on_stage=on_stage,
        )
        return _response(
            query=query_text,
            route=decision,
            config=config,
            gated=gated,
            supplementary=supplementary,
        )

    def _run_gate(
        self,
        query_text: str,
        *,
        decision: RouteDecision,
        structured_query: MultiPropertyFilterQuery | None,
        caller_scope_filter: str,
        allow_cross_doc_join: bool,
        min_trust_level: TrustLevel | None,
        config: RetrievalConfig,
        alias_registry: Mapping[str, Any] | None,
        polymer_family: str | None = None,
        doc_type: str | None = None,
        canonical_grade: str | None = None,
        on_stage: StageCallback | None = None,
    ) -> QueryResponse:
        parsed, abstained_resp = self._parse_gate_query(
            query_text,
            decision=decision,
            structured_query=structured_query,
            caller_scope_filter=caller_scope_filter,
            allow_cross_doc_join=allow_cross_doc_join,
            min_trust_level=min_trust_level,
            config=config,
            alias_registry=alias_registry,
            on_stage=on_stage,
        )
        if abstained_resp is not None:
            return abstained_resp
        if parsed is None:
            return _response(
                query=query_text,
                route=decision,
                config=config,
                abstained=True,
                reason="structured_parse_failed",
            )
        return self._execute_parsed_gate(
            query_text,
            parsed,
            decision=decision,
            caller_scope_filter=caller_scope_filter,
            config=config,
            alias_registry=alias_registry,
            polymer_family=polymer_family,
            doc_type=doc_type,
            canonical_grade=canonical_grade,
            on_stage=on_stage,
        )

    def _supplementary(
        self,
        query_text: str,
        gated: GatedQueryResult,
        *,
        caller_scope_filter: str,
        config: RetrievalConfig,
        alias_registry: Mapping[str, Any] | None,
        polymer_family: str | None = None,
        doc_type: str | None = None,
        canonical_grade: str | None = None,
        on_stage: StageCallback | None = None,
    ) -> list[EvidenceItem]:
        if not config.fetch_mode_a_supplementary_context or not gated.allowed_block_ids:
            return []
        allowed = tuple(gated.allowed_block_ids)
        allowed_set = set(allowed)
        retrieval_filter = RetrievalFilter(
            is_searchable=True,
            caller_scope_filter=caller_scope_filter,
            chunk_ids=allowed,
            polymer_family=polymer_family,
            doc_type=doc_type,
            canonical_grade=canonical_grade,
        )
        hits = [
            hit
            for hit in self._search(query_text, retrieval_filter, config, alias_registry)
            if hit.chunk_id in allowed_set or hit.block_id in allowed_set
        ]
        if not hits:
            return []
        if not config.use_rerank:
            return [_evidence(hit) for hit in hits[: config.top_k]]
        if self.rerank_fn is None:
            raise RuntimeError(_RERANK_REQUIRED)
        _emit_stage(on_stage, "reranking", {"candidates": len(hits)})
        ranked = rerank_hits(query_text, hits, rerank_fn=self.rerank_fn, top_k=config.top_k)
        return [_evidence(hit, rerank_score=score) for hit, score in ranked]


def _response(
    *,
    query: str,
    route: RouteDecision,
    config: RetrievalConfig,
    abstained: bool = False,
    reason: str | None = None,
    gated: GatedQueryResult | None = None,
    supplementary: list[EvidenceItem] | None = None,
    mechanism: list[EvidenceItem] | None = None,
    mechanism_query: str | None = None,
    bilingual_en_query: str | None = None,
) -> QueryResponse:
    return QueryResponse(
        query=query,
        route=route,
        abstained=abstained,
        abstention_reason=reason,
        gated_structured_facts=gated,
        supplementary_context=list(supplementary or []),
        mechanism_context=list(mechanism or []),
        experiment_id=config.experiment_id,
        mechanism_query=mechanism_query,
        bilingual_en_query=bilingual_en_query,
    )


__all__ = [
    "Embedder",
    "EvidenceItem",
    "EvidenceRole",
    "ExperimentId",
    "HybridRetriever",
    "LiteratureSearchResult",
    "QueryResponse",
    "RetrievalConfig",
    "StageCallback",
    "StructuredCallback",
    "classify_evidence_role",
    "extract_mechanism_subquery",
    "is_literature_noise_hit",
    "select_diverse_ranked_hits",
]
