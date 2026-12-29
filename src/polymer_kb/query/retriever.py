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

import atexit
import contextlib
import contextvars
import inspect
import logging
import math
import re
import threading
import time
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Literal

from polymer_kb.clients.dashscope import (
    CacheMissInOfflineModeError,
    NonZeroTemperatureError,
)
from polymer_kb.contracts.taxonomy import (
    expand_taxonomy_terms,
    resolve_taxonomy_analogies,
)
from polymer_kb.db.connection import connect
from polymer_kb.domain.bilingual import (
    BilingualRewriteFn,
    QueryPlan,
    QueryPlanFn,
    build_glossary_fallback_en_query,
    build_glossary_fallback_zh_query,
    is_chinese_dominant,
)
from polymer_kb.domain.families import infer_polymer_family
from polymer_kb.domain.text_clean import clean_mineru_text
from polymer_kb.query.grade_resolver import resolve_natural_language_grades
from polymer_kb.query.models import GatedQueryResult, MultiPropertyFilterQuery
from polymer_kb.query.pg_gate import execute_pg_gate
from polymer_kb.query.reranker import (
    RerankFn,
    recommended_rerank_thresholds,
    rerank_hits,
)
from polymer_kb.query.router import (
    RouteDecision,
    StructuredParseError,
    detect_query_intent_signals,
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


def _submit_with_context(
    pool: ThreadPoolExecutor,
    fn: Callable[..., Any],
    *args: Any,
    **kwargs: Any,
) -> Future[Any]:
    """Submit ``fn`` to ``pool`` preserving the caller's ``contextvars`` snapshot."""

    ctx = contextvars.copy_context()
    return pool.submit(ctx.run, fn, *args, **kwargs)


def _callable_accepts_kwarg(fn: Any, kwarg: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if kwarg in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def _cancel_event_and_future(
    cancel_event: threading.Event | None,
    future: Future[Any] | None,
) -> None:
    if cancel_event is not None:
        cancel_event.set()
    if future is not None:
        future.cancel()


def _remaining_timeout(deadline: float) -> float:
    return max(0.0, deadline - time.monotonic())


logger = logging.getLogger(__name__)

MODE_C_SPECULATIVE_TIMEOUT_S: float = 30.0
BILINGUAL_RECALL_TIMEOUT_S: float = 15.0
BILINGUAL_RERANK_TIMEOUT_S: float = 20.0

_MODE_C_SPECULATIVE_POOL = ThreadPoolExecutor(
    max_workers=8,
    thread_name_prefix="polymer-kb-modec",
)
_BILINGUAL_RECALL_POOL = ThreadPoolExecutor(
    max_workers=8,
    thread_name_prefix="polymer-kb-bilingual-recall",
)
_BILINGUAL_RERANK_POOL = ThreadPoolExecutor(
    max_workers=8,
    thread_name_prefix="polymer-kb-bilingual-rerank",
)
# Backward-compatibility alias for callers/tests importing ``_BILINGUAL_POOL``.
_BILINGUAL_POOL = _BILINGUAL_RECALL_POOL

atexit.register(_MODE_C_SPECULATIVE_POOL.shutdown, wait=False)
atexit.register(_BILINGUAL_RECALL_POOL.shutdown, wait=False)
atexit.register(_BILINGUAL_RERANK_POOL.shutdown, wait=False)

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
    r"聚酰胺|尼龙|聚碳酸酯|环氧|聚乳酸|聚醚醚酮|热塑性聚氨酯|聚氨酯|聚醚砜|聚苯砜|聚砜|"
    r"聚乙烯|聚丙烯|聚酰亚胺|聚偏氟乙烯|聚四氟乙烯|硅橡胶|聚对苯二甲酸丁二醇酯|"
    r"聚对苯二甲酸乙二醇酯|聚己二酸|聚甲醛|聚苯硫醚|聚醚酰亚胺|聚甲基丙烯酸甲酯|"
    r"聚苯乙烯|聚邻苯二甲酰胺|液晶聚合物|液晶高分子|丙烯腈-?丁二烯-?苯乙烯|"
    r"polyamide|nylon|polycarbonate|epoxy|polylact\w*|polyurethane|"
    r"polyphenylsulfone|polyethersulfone|polysulfone|polyethylene|polypropylene|"
    r"polyimide|polytetrafluoroethylene|polyoxymethylene|polyphenylene\s+sulfide|"
    r"polyetherimide|polyphthalamide|polybutylene\s+terephthalate|"
    r"polyethylene\s+terephthalate|polymethyl\s+methacrylate|"
    r"liquid\s+crystal\s+polymer|silicone|polysiloxane|"
    r"(?<![A-Za-z0-9])(?:PA\s*6[.,]?12|PA\s*66|PA\s*6(?!6|12|\d)|PA\s*12|PA\s*11|"
    r"PA\s*46|PA\s*9T|PA\s*10T|PC|EPOXY|PLLA|PDLA|PLA|PEEK|TPU|PU|"
    r"PPSU|PSU|PES|PBAT|PETG|rPET|PET|PBT|ABS|POM|PPA|PPS|PEI|LCP|PTFE|"
    r"PMMA|PS(?!U)|LLDPE|UHMWPE|HDPE|LDPE|PE(?!EK|S|T|I)|"
    r"PP(?!A|O|S|SU)|PI|PDMS|PVDF)(?![A-Za-z0-9])",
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
    surrounding_context: str = ""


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
    pre_rerank_limit: int = 50
    pre_rerank_doc_cap: int = 5
    crag_high_threshold: float | None = None
    per_item_min_score_floor: float | None = None
    per_item_min_ratio: float = 0.45
    enforce_per_item_floor: bool = False
    enable_crag_retry: bool = False
    mmr_jaccard_threshold: float = 0.78
    enable_adjacent_context: bool = False
    soft_family_boost: float = 0.08
    cross_lingual_secondary_weight: float = 0.15
    cross_lingual_min_branch_confidence: float = 0.25
    mode_c_preserve_literature_on_empty_gate: bool = False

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
    fallback_mode: str | None = None
    analogy_suggestions: list[dict[str, Any]] = field(default_factory=list)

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
            "fallback_mode": self.fallback_mode,
            "analogy_suggestions": list(self.analogy_suggestions),
        }


@dataclass(frozen=True, slots=True)
class LiteratureSearchResult:
    """Mode B literature hits, or an abstention that did not call the reranker."""

    items: list[EvidenceItem]
    abstained: bool
    abstention_reason: str | None
    bilingual_en_query: str | None = None
    fallback_mode: str | None = None
    analogy_suggestions: list[dict[str, Any]] = field(default_factory=list)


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


_BODY_SEGMENT_RE = re.compile(
    r"^(?:[IVXLC]+\.\s*|\d+(?:\.\d+)*[.)、]?\s*)?"
    r"(?:introduction|experimental(?:\s+section|\s+details|\s+procedures?)?|"
    r"materials?\s+and\s+methods?|methods?|methodology|"
    r"results?(?:\s+and\s+discussions?)?|discussions?|conclusions?|"
    r"引言|前言|绪论|实验(?:部分|方法)?|材料与方法|研究方法|结果(?:与讨论)?|讨论|结论)\s*$",
    re.IGNORECASE,
)
_SECTION_SPLIT_RE = re.compile(r"\s*[>/|]\s*")


def _is_in_body_section(section_path: str) -> bool:
    """True when a non-title segment strictly matches a canonical body heading.

    Splits ``section_path`` on ``>``, ``/``, or ``|``. When multiple segments
    exist, skips the leading segment (paper/journal title) so titles such as
    ``"Materials 2024, 17 > Authors"`` or ``"Composite Materials > 1. Affiliation"``
    never trigger main-body protection.
    """

    if not section_path or _REF_HEADER_RE.search(section_path):
        return False
    segments = [seg.strip() for seg in _SECTION_SPLIT_RE.split(section_path) if seg.strip()]
    if not segments:
        return False
    tail_clean = _strip_boiler_prefix(segments[-1])
    if tail_clean and (_EN_BOILER_RE.match(tail_clean) or _RECEIVED_ACCEPTED_RE.match(tail_clean)):
        return False
    first_is_numbered = re.match(r"^(?:[IVXLC]+\.\s*|\d+(?:\.\d+)*[.)、]?\s*)", segments[0]) is not None
    candidates = segments if (len(segments) == 1 or first_is_numbered) else segments[1:]
    return any(_BODY_SEGMENT_RE.fullmatch(seg) is not None for seg in candidates)


def is_literature_noise_hit(hit: SearchHit) -> bool:
    """True for non-substantive literature chunks that should not enter Top-k.

    Property cards, tables, and TDS chunks are never noise. Reference headings,
    journal front matter, short author lines, and bare section headings are.
    Main-body sections (Introduction / Experimental / Materials / Methods /
    Results / Discussion / Conclusion) are shielded from false-positive author/
    affiliation heuristics while still filtering genuine References, Author
    Contributions, Funding, Acknowledgments, ORCID, and copyright boilerplate.
    """

    if hit.chunk_kind == "property_card" or hit.block_type == "table":
        return False
    if (getattr(hit, "doc_type", "") or "").upper() == "TDS":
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
    in_body = _is_in_body_section(str(getattr(hit, "section_path", None) or header or ""))
    if (
        not in_body
        and len(stripped) < 220
        and _AFFIL_START_RE.match(stripped)
        and _AFFIL_INST_RE.search(stripped)
        and not _MECH_KEEP_RE.search(stripped)
    ):
        return True
    if (
        not in_body
        and len(stripped) < 120
        and _AUTHOR_MARK_RE.search(stripped)
        and ("," in stripped or "，" in stripped)
        and "。" not in stripped
        and ". " not in stripped
    ):
        return True
    if "_heading_" in (hit.block_id or ""):
        return True
    if _english_paper_boilerplate(hit, header=header, body=stripped, in_body=in_body):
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


def _english_paper_boilerplate(
    hit: SearchHit,
    *,
    header: str,
    body: str,
    in_body: bool = False,
) -> bool:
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
            not in_body
            and not _EN_SUBSTANTIVE_VERB_RE.search(body)
            and "@" in body
            and _EN_CONTACT_HINT_RE.search(body)
        ):
            return True
    if not in_body and body and "@" in body and len(body) < 260 and not _MECH_KEEP_RE.search(body):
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


_MMR_ASCII_RE = re.compile(r"[A-Za-z0-9]+")
_MMR_CJK_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def _channel_weights(query_text: str) -> dict[str, float]:
    """Return dynamic intra-language channel weights based on exact-code signals."""

    signals = detect_query_intent_signals(query_text)
    if signals.has_exact_code:
        return {"dense": 0.35, "bm25": 0.30, "exact": 0.35}
    return {"dense": 0.55, "bm25": 0.35, "exact": 0.10}


def fuse_channel_hits(
    channel_hits: Mapping[str, Sequence[SearchHit]],
    *,
    weights: Mapping[str, float],
    rrf_k: int = 25,
    dbsf_min_hits: int = 8,
    soft_families: Sequence[str] = (),
    soft_family_boost: float = 0.08,
    limit: int = 50,
) -> list[SearchHit]:
    """Intra-language single-layer fusion using DBSF (3σ) with small-channel RRF fallback.

    For each active non-empty channel:
    - When ``len(hits) >= dbsf_min_hits`` and sample ``std > 1e-9``, applies
      distribution-based score fusion:
      ``clip((s - (mu - 3*sigma)) / (6*sigma), 0.0, 1.0)``.
    - Otherwise smoothly falls back to normalized single-layer RRF:
      ``(1 / (rrf_k + rank)) / (1 / (rrf_k + 1))`` in ``(0, 1]``.

    Active weights are renormalized to sum to ``1.0``. ``channels`` provenance
    contains only the channels that actually returned each ``chunk_id``.
    ``soft_families`` adds ``+soft_family_boost`` without ever hard-filtering.
    """

    if limit <= 0:
        return []

    active: list[tuple[str, float, Sequence[SearchHit]]] = []
    for name, hits in channel_hits.items():
        if not hits:
            continue
        w = float(weights.get(name, 0.0))
        if w <= 0.0:
            continue
        active.append((name, w, hits))

    if not active:
        return []

    total_w = sum(w for _name, w, _hits in active)
    norm_families = {str(f).strip().upper() for f in soft_families if str(f).strip()}

    scores: dict[str, float] = {}
    first_seen: dict[str, tuple[int, SearchHit]] = {}
    provenance: dict[str, list[str]] = {}
    order_idx = 0

    for ch_name, raw_w, hits in active:
        w = raw_w / total_w
        # Deduplicate chunk_id within each channel keeping the HIGHEST score
        # BEFORE computing len, mean, std, and ranks (P2-3).
        best_by_cid: dict[str, tuple[int, SearchHit]] = {}
        for pos, hit in enumerate(hits):
            cid = hit.chunk_id
            prev = best_by_cid.get(cid)
            if prev is None or float(hit.score) > float(prev[1].score):
                best_by_cid[cid] = (prev[0] if prev is not None else pos, hit)
        deduped_hits = [
            hit
            for _pos, hit in sorted(
                best_by_cid.values(),
                key=lambda item: (-float(item[1].score), item[0]),
            )
        ]

        raw_scores = [float(h.score) for h in deduped_hits]
        use_dbsf = False
        mu = 0.0
        sigma = 0.0
        if len(deduped_hits) >= dbsf_min_hits:
            mu = sum(raw_scores) / len(raw_scores)
            var = sum((s - mu) ** 2 for s in raw_scores) / max(1, len(raw_scores) - 1)
            sigma = math.sqrt(var)
            if sigma > 1e-9:
                use_dbsf = True

        rrf_top = 1.0 / (rrf_k + 1.0)
        is_small_exact = ch_name == "exact" and 2 <= len(deduped_hits) < dbsf_min_hits
        exact_hi = max(raw_scores)
        exact_lo = min(raw_scores)
        exact_span = exact_hi - exact_lo
        exact_eff_k = min(rrf_k, 3)
        exact_rrf_top = 1.0 / (exact_eff_k + 1.0)
        for rank_1based, hit in enumerate(deduped_hits, start=1):
            cid = hit.chunk_id
            if use_dbsf:
                low = mu - 3.0 * sigma
                norm_score = (float(hit.score) - low) / (6.0 * sigma)
                if norm_score < 0.0:
                    norm_score = 0.0
                elif norm_score > 1.0:
                    norm_score = 1.0
            elif is_small_exact:
                # Avoid RRF flattening on small exact channels (2-7 hits): use a
                # steeper rank curve and preserve genuine raw score contrast
                # only when the relative spread clears a 1e-3 dead-zone.
                steep_rank = (1.0 / (exact_eff_k + rank_1based)) / exact_rrf_top
                if exact_span / max(abs(exact_hi), 1e-9) > 1e-3:
                    mm_score = (float(hit.score) - exact_lo) / exact_span
                    norm_score = 0.6 * mm_score + 0.4 * steep_rank
                else:
                    norm_score = steep_rank
            else:
                norm_score = (1.0 / (rrf_k + rank_1based)) / rrf_top

            scores[cid] = scores.get(cid, 0.0) + w * norm_score
            if cid not in first_seen:
                first_seen[cid] = (order_idx, hit)
                order_idx += 1
                provenance[cid] = []
            # Record strictly ch_name as channel provenance (not stale hit.channels).
            ch_list = provenance[cid]
            if ch_name not in ch_list:
                ch_list.append(ch_name)

    if norm_families and soft_family_boost > 0.0:
        for cid, (_idx, hit) in first_seen.items():
            fam = (hit.polymer_family or "").strip().upper()
            if fam and fam != "MULTI" and fam in norm_families:
                scores[cid] += soft_family_boost

    ordered_ids = sorted(
        scores,
        key=lambda cid: (-scores[cid], first_seen[cid][0]),
    )[:limit]
    return [
        replace(
            first_seen[cid][1],
            score=scores[cid],
            channels=tuple(provenance[cid]),
        )
        for cid in ordered_ids
    ]


def _raw_branch_peak_confidence(
    channel_hits: Mapping[str, Sequence[SearchHit]],
) -> float | None:
    """Extract comparable pre-fusion raw peak confidence (dense cosine max)."""

    dense_hits = channel_hits.get("dense")
    if not dense_hits:
        return None
    return max(float(hit.score) for hit in dense_hits)


def _search_accepts_out_confidence(search_fn: Any) -> bool:
    import inspect

    try:
        params = inspect.signature(search_fn).parameters
    except (TypeError, ValueError):
        return False
    if "out_confidence" in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


_LEXICAL_ONLY_BRANCH_CAP = 0.15


def merge_cross_lingual_hits(
    branch_lists: Sequence[Sequence[SearchHit]],
    *,
    secondary_weight: float = 0.15,
    sparse_branch_min_hits: int = 3,
    pre_rerank_doc_cap: int = 5,
    min_branch_score_floor: float = 0.0,
    branch_confidences: Sequence[float | None] | None = None,
    limit: int = 50,
) -> list[SearchHit]:
    """Cross-language Max-Dominant fusion with confidence floor and doc diversity cap.

    Normalizes each non-empty branch onto ``[0, branch_scale]``. When raw
    pre-fusion ``branch_confidences`` (e.g. dense cosine peaks before
    ``fuse_channel_hits`` anchors rank-1 to ``1.0``) are supplied, weak-branch
    scaling and ``min_branch_score_floor`` operate on those true raw peaks so a
    low-confidence noise branch cannot hijack rank-1 over a strong branch.
    """

    if limit <= 0:
        return []

    non_empty_branches: list[Sequence[SearchHit]] = []
    non_empty_confs: list[float | None] = []
    for idx, branch in enumerate(branch_lists):
        if not branch:
            continue
        non_empty_branches.append(branch)
        if branch_confidences is not None and idx < len(branch_confidences):
            raw_c = branch_confidences[idx]
            if isinstance(raw_c, (int, float)) and not isinstance(raw_c, bool) and math.isfinite(float(raw_c)):
                non_empty_confs.append(float(raw_c))
            else:
                non_empty_confs.append(None)
        else:
            non_empty_confs.append(None)

    if not non_empty_branches:
        return []

    floor_val = max(0.0, float(min_branch_score_floor))
    branch_highs = [max(float(h.score) for h in branch) for branch in non_empty_branches]
    global_hi = max(branch_highs)
    valid_confs = [c for c in non_empty_confs if c is not None]
    use_raw_conf = bool(valid_confs)
    global_conf_hi = max(valid_confs) if use_raw_conf else global_hi
    lexical_highs = [
        hi
        for hi, conf in zip(branch_highs, non_empty_confs, strict=True)
        if conf is None
    ]
    num_lexical_branches = len(lexical_highs)
    lexical_global_hi = max(lexical_highs) if lexical_highs else 0.0
    num_non_empty_branches = len(non_empty_branches)

    branch_entries: dict[str, list[tuple[float, float]]] = {}
    first_seen: dict[str, tuple[int, SearchHit]] = {}
    provenance: dict[str, list[str]] = {}
    order_idx = 0

    for branch, hi, conf_b in zip(
        non_empty_branches,
        branch_highs,
        non_empty_confs,
        strict=True,
    ):
        damp = (
            min(1.0, len(branch) / sparse_branch_min_hits)
            if sparse_branch_min_hits > 0
            else 1.0
        )
        branch_scale = 1.0
        if use_raw_conf:
            if conf_b is not None:
                if num_non_empty_branches > 1 and global_conf_hi > 1e-9:
                    rel_ratio = max(0.0, conf_b) / global_conf_hi
                    if rel_ratio < 0.5:
                        branch_scale = rel_ratio / 0.5
                if floor_val > 0.0 and conf_b < floor_val:
                    floor_scale = max(0.0, conf_b) / floor_val
                    branch_scale = min(branch_scale, floor_scale)
            else:
                # Pure-BM25 / non-dense branch lacks calibrated dense cosine confidence.
                # Keep lexical branch scaling decoupled from dense floor_val and mixed
                # global_hi: conservatively cap at <= 0.5 (0.15 keeps dense rank-1 > 5x
                # lexical-only noise) and compare only against sibling lexical peaks
                # when multiple conf_b is None branches exist.
                branch_scale = _LEXICAL_ONLY_BRANCH_CAP
                if num_lexical_branches > 1 and lexical_global_hi > 1e-9:
                    rel_ratio = max(0.0, hi) / lexical_global_hi
                    if rel_ratio < 0.5:
                        branch_scale = min(
                            branch_scale,
                            _LEXICAL_ONLY_BRANCH_CAP * (rel_ratio / 0.5),
                        )
        else:
            if num_non_empty_branches > 1 and global_hi > 1e-9:
                rel_ratio = max(0.0, hi) / global_hi
                if rel_ratio < 0.5:
                    branch_scale = rel_ratio / 0.5
            if floor_val > 0.0 and hi < floor_val:
                floor_scale = max(0.0, hi) / floor_val
                branch_scale = min(branch_scale, floor_scale)

        raw_scores = [float(h.score) for h in branch]
        lo = min(raw_scores)
        seen_in_branch: set[str] = set()
        for rank_1based, hit in enumerate(branch, start=1):
            cid = hit.chunk_id
            if cid in seen_in_branch:
                continue
            seen_in_branch.add(cid)
            if hi - lo > 1e-9:
                norm_score = (float(hit.score) - lo) / (hi - lo)
            elif len(branch) == 1:
                norm_score = 1.0
            else:
                # Steep decay so tied-score rank-20 (~0.26) stays far below rank-1 (1.0)
                # even across many branches.
                norm_score = 1.0 / (1.0 + 0.15 * (rank_1based - 1))
            norm_score *= branch_scale

            branch_entries.setdefault(cid, []).append((norm_score, damp))
            if cid not in first_seen:
                first_seen[cid] = (order_idx, hit)
                order_idx += 1
                provenance[cid] = list(dict.fromkeys(hit.channels))
            else:
                ch_list = provenance[cid]
                for ch in hit.channels:
                    if ch not in ch_list:
                        ch_list.append(ch)

    if not branch_entries:
        return []

    secondary_denom = max(1, num_non_empty_branches - 1)
    combined_scores: dict[str, float] = {}
    for cid, entries in branch_entries.items():
        # Primary contribution is NEVER damped by branch sparsity.
        entries_sorted = sorted(entries, key=lambda item: -item[0])
        primary = entries_sorted[0][0]
        raw_secondary = sum(score * damp for score, damp in entries_sorted[1:])
        secondary_bonus = min(
            secondary_weight,
            secondary_weight * raw_secondary / secondary_denom,
        )
        combined_scores[cid] = primary + secondary_bonus

    ordered_ids = sorted(
        combined_scores,
        key=lambda cid: (-combined_scores[cid], first_seen[cid][0]),
    )
    merged_all = [
        replace(
            first_seen[cid][1],
            score=combined_scores[cid],
            channels=tuple(provenance[cid]),
        )
        for cid in ordered_ids
    ]

    if pre_rerank_doc_cap <= 0:
        return merged_all[:limit]

    # Cap child slices per parent block before doc-cap pruning so one long split
    # block cannot starve sibling blocks from the same document before reranking.
    max_slices_per_block = 2
    block_counts: dict[str, int] = {}
    doc_counts: dict[str, int] = {}
    selected: list[SearchHit] = []
    deferred: list[SearchHit] = []
    for hit in merged_all:
        bid = hit.block_id
        is_child = bool(bid) and _is_v2_child_chunk_id(hit.chunk_id)
        if is_child and block_counts.get(bid, 0) >= max_slices_per_block:
            deferred.append(hit)
            continue
        count = doc_counts.get(hit.doc_id, 0)
        if count < pre_rerank_doc_cap:
            selected.append(hit)
            doc_counts[hit.doc_id] = count + 1
            if is_child:
                block_counts[bid] = block_counts.get(bid, 0) + 1
            if len(selected) >= limit:
                return selected
        else:
            deferred.append(hit)

    if len(selected) < limit:
        for hit in deferred:
            selected.append(hit)
            if len(selected) >= limit:
                break
    return selected


def _mmr_tokens(text: str) -> frozenset[str]:
    if not text:
        return frozenset()
    tokens: set[str] = set()
    for match in _MMR_ASCII_RE.findall(text.casefold()):
        if len(match) >= 2:
            tokens.add(match)
    for run in _MMR_CJK_RE.findall(text):
        for idx in range(len(run) - 1):
            tokens.add(run[idx : idx + 2])
    return frozenset(tokens)


def _token_jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a or not b:
        return 0.0
    inter = len(a & b)
    if inter == 0:
        return 0.0
    return inter / len(a | b)


_MMR_NUM_RE = re.compile(r"\d+(?:\.\d+)?")


def _numeric_signature(text: str) -> frozenset[str]:
    if not text:
        return frozenset()
    return frozenset(_MMR_NUM_RE.findall(text))


def _mmr_deduplicate_ranked(
    ranked: Sequence[tuple[SearchHit, float]],
    *,
    jaccard_threshold: float = 0.78,
    top_k: int = 5,
    protected_chunk_ids: frozenset[str] = frozenset(),
) -> list[tuple[SearchHit, float]]:
    """Suppress near-duplicate chunks while keeping Top-1, differing numeric sets, and protected slots."""

    if not ranked or top_k <= 0:
        return []
    # Reserve space for protected hits even when they appear after index top_k-1.
    protected_kept: list[tuple[int, SearchHit, float]] = []
    protected_meta: list[tuple[frozenset[str], frozenset[str]]] = []
    if protected_chunk_ids:
        for idx, (hit, score) in enumerate(ranked):
            if hit.chunk_id in protected_chunk_ids and len(protected_kept) < top_k:
                body = hit.body_text or hit.searchable_text
                protected_kept.append((idx, hit, score))
                protected_meta.append((_mmr_tokens(body), _numeric_signature(body)))

    kept: list[tuple[int, SearchHit, float]] = list(protected_kept)
    kept_indices: set[int] = {idx for idx, _h, _s in protected_kept}
    kept_meta: list[tuple[frozenset[str], frozenset[str]]] = list(protected_meta)
    for idx, (hit, score) in enumerate(ranked):
        if len(kept) >= top_k:
            break
        if idx in kept_indices:
            continue
        body = hit.body_text or hit.searchable_text
        toks = _mmr_tokens(body)
        nums = _numeric_signature(body)
        if idx == 0:
            kept.append((idx, hit, score))
            kept_meta.append((toks, nums))
        else:
            is_dup = False
            if toks:
                for prev_toks, prev_nums in kept_meta:
                    if _token_jaccard(toks, prev_toks) < jaccard_threshold:
                        continue
                    # Protect condition-variant chunks (e.g., 10 wt% vs 30 wt%).
                    if nums and prev_nums and nums != prev_nums:
                        continue
                    is_dup = True
                    break
            if is_dup:
                continue
            kept.append((idx, hit, score))
            kept_meta.append((toks, nums))
    kept.sort(key=lambda item: (-item[2], item[0]))
    return [(hit, score) for _idx, hit, score in kept]


def _neighbor_is_noise(
    *,
    doc_id: str,
    block_id: str,
    doc_type: str,
    block_type: str,
    section_path: str,
    content_text: str,
    scope_tag: str,
) -> bool:
    dummy = SearchHit(
        chunk_id=block_id,
        score=0.0,
        chunk_kind="parsed_chunk",
        block_type=block_type,
        doc_id=doc_id,
        block_id=block_id,
        doc_type=doc_type,
        polymer_family="",
        canonical_grade="",
        page_no=1,
        bbox_json="[]",
        trust_level="model_extracted",
        is_searchable=True,
        scope_tag=scope_tag,
        header_context=section_path,
        body_text=content_text,
        footnote_text="",
        searchable_text=content_text,
        exact_tokens="",
        channels=(),
    )
    return is_literature_noise_hit(dummy)


def _expand_adjacent_context(
    items: Sequence[EvidenceItem],
    *,
    conn: Any = None,
    database_url: str | None = None,
    scope_tag: str = "public",
    max_chars: int = 600,
) -> list[EvidenceItem]:
    """Attach compact ``reading_order_idx ± 1`` neighbor snippets in ONE batched SQL query.

    Uses a ``SAVEPOINT`` on caller-managed connections so a SQL error never
    poisons the outer transaction. Excludes ``heading`` and ``table`` blocks,
    runs ``is_literature_noise_hit`` on every neighbor, and budgets ``[Prev]``
    and ``[Next]`` independently so a long ``[Prev]`` cannot truncate ``[Next]``.
    """

    if not items or (conn is None and not database_url):
        return list(items)
    block_ids = list(
        dict.fromkeys(
            item.block_id
            for item in items
            if item.chunk_kind == "parsed_chunk" and item.block_id
        )
    )
    if not block_ids:
        return list(items)

    sql = """
    WITH anchors AS (
        SELECT pb.block_id, pb.doc_id, pb.reading_order_idx
        FROM parsed_blocks pb
        JOIN raw_documents rd ON rd.doc_id = pb.doc_id
        WHERE pb.block_id = ANY(%s)
          AND pb.is_active_parse = TRUE
          AND rd.scope_tag = %s
    )
    SELECT a.block_id AS anchor_block_id,
           n.reading_order_idx - a.reading_order_idx AS rel_pos,
           n.content_text,
           n.block_id AS neighbor_block_id,
           n.block_type AS neighbor_block_type,
           COALESCE(n.section_path, '') AS neighbor_section_path,
           a.doc_id AS doc_id,
           COALESCE(rd_n.doc_type, 'PAPER') AS doc_type
    FROM anchors a
    JOIN parsed_blocks n
      ON n.doc_id = a.doc_id
     AND n.is_active_parse = TRUE
     AND n.reading_order_idx IN (a.reading_order_idx - 1, a.reading_order_idx + 1)
     AND n.block_type NOT IN ('heading', 'table')
    JOIN raw_documents rd_n ON rd_n.doc_id = n.doc_id
    WHERE rd_n.scope_tag = %s
      AND n.content_text IS NOT NULL
      AND BTRIM(n.content_text) <> ''
    ORDER BY a.block_id, n.reading_order_idx
    """
    max_each = max(1, max_chars // 2)
    neighbors_by_anchor: dict[str, list[str]] = {}
    try:
        if conn is not None:
            tx_factory = getattr(conn, "transaction", None)
            if callable(tx_factory):
                with tx_factory():
                    rows = conn.execute(sql, (block_ids, scope_tag, scope_tag)).fetchall()
            else:
                rows = conn.execute(sql, (block_ids, scope_tag, scope_tag)).fetchall()
        else:
            with connect(database_url) as managed_conn:
                rows = managed_conn.execute(sql, (block_ids, scope_tag, scope_tag)).fetchall()
        for row in rows:
            anchor_id = str(row[0])
            rel_pos = int(row[1])
            raw_text = str(row[2] or "").strip()
            if not raw_text:
                continue
            n_block_id = str(row[3]) if len(row) > 3 and row[3] is not None else ""
            n_block_type = str(row[4]) if len(row) > 4 and row[4] is not None else "text"
            n_section_path = str(row[5]) if len(row) > 5 and row[5] is not None else ""
            n_doc_id = str(row[6]) if len(row) > 6 and row[6] is not None else ""
            n_doc_type = str(row[7]) if len(row) > 7 and row[7] is not None else "PAPER"
            if n_block_type in ("heading", "table"):
                continue
            cleaned = clean_mineru_text(raw_text, mode="storage").strip()
            if not cleaned:
                continue
            if _neighbor_is_noise(
                doc_id=n_doc_id,
                block_id=n_block_id,
                doc_type=n_doc_type,
                block_type=n_block_type,
                section_path=n_section_path,
                content_text=cleaned,
                scope_tag=scope_tag,
            ):
                continue
            label = "Prev" if rel_pos < 0 else "Next"
            prefix = f"[{label}] "
            avail = max(1, max_each - len(prefix))
            snippet = cleaned if len(cleaned) <= avail else (cleaned[: avail - 1].rstrip() + "…")
            neighbors_by_anchor.setdefault(anchor_id, []).append(f"{prefix}{snippet}")
    except (CacheMissInOfflineModeError, NonZeroTemperatureError):
        raise
    except Exception as exc:  # noqa: BLE001 - neighbor expansion must never break retrieval
        logger.debug("adjacent context expansion skipped: %s", exc)
        return list(items)

    if not neighbors_by_anchor:
        return list(items)

    out: list[EvidenceItem] = []
    for item in items:
        snippets = neighbors_by_anchor.get(item.block_id)
        if not snippets or item.chunk_kind != "parsed_chunk":
            out.append(item)
            continue
        out.append(replace(item, surrounding_context="\n".join(snippets)))
    return out


_CMP_MARKDOWN_RE = re.compile(r"[*_`]+")
_CMP_SUMMARY_CUE_RE = re.compile(
    r"\b(?:comparison|versus|vs\.?|compare|difference|differences)\b|差异|比较|对比|区别",
    re.IGNORECASE,
)
_CMP_GENERIC_ASCII_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "the",
        "and",
        "or",
        "of",
        "in",
        "on",
        "at",
        "to",
        "for",
        "with",
        "by",
        "from",
        "as",
        "is",
        "are",
        "be",
        "between",
        "compare",
        "comparing",
        "comparison",
        "versus",
        "vs",
        "difference",
        "differences",
        "different",
        "effect",
        "effects",
        "impact",
        "impacts",
        "influence",
        "influences",
        "role",
        "roles",
        "performance",
        "property",
        "properties",
        "behavior",
        "behaviour",
        "mechanism",
        "mechanisms",
        "modification",
        "modifications",
        "improving",
        "improved",
        "improve",
        "enhancing",
        "enhanced",
        "enhance",
        "study",
        "analysis",
        "focus",
        "regulation",
        "molding",
        "material",
        "materials",
        "polymer",
        "polymers",
        "resin",
        "resins",
        "composite",
        "composites",
        "membrane",
        "membranes",
        "system",
        "systems",
        "flame",
        "retardant",
        "retardants",
        "retardancy",
        "antifouling",
        "thermal",
        "mechanical",
        "stability",
        "strength",
    }
)
_CMP_GENERIC_CJK_STOPWORDS = frozenset(
    {
        "影响",
        "性能",
        "差异",
        "机制",
        "机理",
        "改性",
        "作用",
        "比较",
        "对比",
        "区别",
        "研究",
        "分析",
        "侧重",
        "重点",
        "特点",
        "行为",
        "材料",
        "树脂",
        "体系",
        "应用",
        "提高",
        "改善",
        "增强",
        "调控",
        "成型",
        "方面",
        "不同",
        "什么",
        "如何",
        "以及",
        "对于",
        "进行",
        "通过",
        "用于",
        "中的",
        "关于",
        "复合材料",
        "阻燃",
        "阻燃剂",
        "阻燃性能",
        "力学",
        "力学性能",
        "热稳定性",
        "拉伸",
        "弯曲",
    }
)
_CMP_CJK_SPLIT_RE = re.compile(
    r"[^\u4e00-\u9fff]+|"
    r"(?:比较|对比|区别|差异|作用|机制|机理|体系|侧重点|重点|方面|不同|中的|"
    r"以及|对于|进行|通过|用于|关于|改性|成型|性能|调控|影响|研究|分析|提高|改善|增强|"
    r"[在对于与和的及含])"
)


def _normalize_cmp_text(text: str) -> str:
    """Fold Unicode sub/superscripts, dashes, and markdown emphasis for matching."""

    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text)
    norm = _CMP_MARKDOWN_RE.sub("", norm)
    norm = norm.replace("–", "-").replace("—", "-").replace("−", "-")
    return norm.casefold()


def _cmp_hit_blob(hit: SearchHit) -> str:
    return _normalize_cmp_text(
        f"{hit.polymer_family} {hit.canonical_grade} "
        f"{hit.header_context} {hit.exact_tokens} {hit.body_text} {hit.searchable_text}"
    )


def _compile_cmp_ascii_pattern(token: str) -> re.Pattern[str]:
    """Compile a word-boundary matcher with safe chemical/plural suffix support.

    Short acronyms (len <= 3, e.g. ``PE``, ``PP``, ``UV``) keep strict word
    boundaries so ``PE`` never matches ``performance`` and ``PP`` never matches
    ``application``. Longer uppercase acronyms (e.g. ``MWCNT``, ``DWCNTs``)
    also match their singular/plural or hyphenated/aminated derivatives such as
    ``MWCNT/Tb4O7`` or ``DWCNTNH2``.
    """

    raw = token.strip()
    low = _normalize_cmp_text(raw)
    is_long_acronym_plural = (
        len(raw) >= 5
        and raw.endswith(("s", "S"))
        and raw[:-1].isalpha()
        and sum(1 for ch in raw[:-1] if ch.isupper()) >= len(raw[:-1]) - 1
    )
    stem_raw = raw[:-1] if is_long_acronym_plural else raw
    stem_low = _normalize_cmp_text(stem_raw)
    if len(stem_low) >= 4 and stem_raw.isalpha() and stem_raw.isupper():
        return re.compile(
            rf"(?<![A-Za-z0-9]){re.escape(stem_low)}(?:s|nh2|-[a-z0-9]+)?(?![A-Za-z0-9])",
            re.IGNORECASE,
        )
    if any(ch.isdigit() for ch in low) and any(ch.isalpha() for ch in low):
        return re.compile(
            rf"(?<![A-Za-z0-9]){re.escape(low)}(?![A-Za-z0-9]|-[A-Za-z0-9])",
            re.IGNORECASE,
        )
    return re.compile(
        rf"(?<![A-Za-z0-9]){re.escape(low)}(?![A-Za-z0-9])",
        re.IGNORECASE,
    )


def _extract_cmp_ascii_tokens(text: str) -> list[str]:
    raw_norm = _CMP_MARKDOWN_RE.sub("", unicodedata.normalize("NFKC", text))
    out: list[str] = []
    seen: set[str] = set()
    for match in re.findall(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*", raw_norm):
        low = match.casefold()
        if len(low) < 2 or low in _CMP_GENERIC_ASCII_STOPWORDS:
            continue
        if low in seen:
            continue
        seen.add(low)
        out.append(match)
    return out


def _extract_cjk_entity_phrases(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for part in _CMP_CJK_SPLIT_RE.split(text):
        phrase = part.strip()
        if len(phrase) < 2 or phrase in _CMP_GENERIC_CJK_STOPWORDS:
            continue
        if phrase in seen:
            continue
        seen.add(phrase)
        out.append(phrase)
    return out


def _select_target_sub_queries(
    sub_query_hits: Sequence[tuple[str, Sequence[SearchHit]]],
) -> list[tuple[str, Sequence[SearchHit]]]:
    """Drop combined comparison summary sub-queries (e.g. 'compare A vs B')."""

    if len(sub_query_hits) < 3:
        return list(sub_query_hits)
    sig_sets: list[set[str]] = []
    for sq_text, _hits in sub_query_hits:
        toks: set[str] = set()
        for t in _extract_cmp_ascii_tokens(sq_text):
            low = t.casefold()
            toks.add(low)
            if "-" in low:
                for part in low.split("-"):
                    if len(part) >= 2 and part not in _CMP_GENERIC_ASCII_STOPWORDS:
                        toks.add(part)
        toks.update(_extract_cjk_entity_phrases(sq_text))
        sig_sets.append(toks)
    common_all = set.intersection(*sig_sets) if sig_sets else set()
    distinct_sets = [s - common_all for s in sig_sets]

    def _sets_overlap(a: set[str], b: set[str]) -> bool:
        if a & b:
            return True
        return any(
            len(ta) >= 2 and len(tb) >= 2 and (ta in tb or tb in ta)
            for ta in a
            for tb in b
            if not ta.isascii() and not tb.isascii()
        )

    keep: list[tuple[str, Sequence[SearchHit]]] = []
    dropped = 0
    max_drops = len(sub_query_hits) - 2
    for i, entry in enumerate(sub_query_hits):
        sq_text, _hits = entry
        if dropped < max_drops and _CMP_SUMMARY_CUE_RE.search(sq_text):
            overlap_count = sum(
                1
                for j, other in enumerate(distinct_sets)
                if j != i and other and _sets_overlap(distinct_sets[i], other)
            )
            if overlap_count >= 2:
                dropped += 1
                continue
        keep.append(entry)
    return keep if len(keep) >= 2 else list(sub_query_hits)


def _cmp_match_quality(matcher: Callable[[SearchHit], bool], hit: SearchHit) -> int:
    """Return match tier: 3=core explicit, 2=partial explicit, 1=fallback, 0=none."""

    quality_fn = getattr(matcher, "match_quality", None)
    if callable(quality_fn):
        return int(quality_fn(hit))
    return 2 if matcher(hit) else 0


def _reserve_comparison_slots(
    ranked: Sequence[tuple[SearchHit, float]],
    matchers: Sequence[Callable[[SearchHit], bool]],
    *,
    top_k: int,
    cmp_floor: float,
) -> list[tuple[int, SearchHit, float]]:
    """Reserve up to 1 slot per comparison target above ``cmp_floor``.

    Prefers explicit target-entity mentions over branch-only fallback, and
    prefers distinct documents within the same match-quality tier so one
    multi-topic paper cannot occupy every comparison slot when another relevant
    target document exists. ALWAYS preserves ``ranked[0]`` (Top-1) by capping
    reservations at ``top_k - 1`` when ``ranked[0]`` is not already reserved.
    """

    reserved: list[tuple[int, SearchHit, float]] = []
    reserved_chunks: set[str] = set()
    reserved_docs: set[str] = set()
    top1_reserved = False
    for matcher in matchers:
        if len(reserved) >= top_k:
            break
        # If top_k - 1 slots are already reserved without ranked[0], keep 1 slot for Top-1.
        if len(reserved) == top_k - 1 and not top1_reserved and ranked:
            top1_hit, top1_score = ranked[0]
            if (
                top1_score >= cmp_floor
                and top1_hit.chunk_id not in reserved_chunks
                and matcher(top1_hit)
            ):
                chosen = (0, top1_hit, top1_score)
                reserved.append(chosen)
                reserved_chunks.add(top1_hit.chunk_id)
                reserved_docs.add(top1_hit.doc_id)
                top1_reserved = True
            break
        best_key: tuple[int, int, int] | None = None
        best_entry: tuple[int, SearchHit, float] | None = None
        for idx, (hit, score) in enumerate(ranked):
            if score < cmp_floor:
                continue
            if hit.chunk_id in reserved_chunks:
                continue
            quality = _cmp_match_quality(matcher, hit)
            if quality <= 0:
                continue
            is_distinct = 1 if hit.doc_id not in reserved_docs else 0
            key = (quality, is_distinct, -idx)
            if best_key is None or key > best_key:
                best_key = key
                best_entry = (idx, hit, score)
        if best_entry is not None:
            reserved.append(best_entry)
            reserved_chunks.add(best_entry[1].chunk_id)
            reserved_docs.add(best_entry[1].doc_id)
            if best_entry[0] == 0:
                top1_reserved = True
    return reserved


def _build_comparison_matchers(
    query_text: str,
    plan: QueryPlan,
    sub_query_hits: Sequence[tuple[str, Sequence[SearchHit]]],
) -> list[Callable[[SearchHit], bool]]:
    """Construct target matchers for ``plan.intent == 'comparison'`` queries."""

    if plan.intent != "comparison":
        return []

    def _token_matcher(token: str) -> Callable[[SearchHit], bool]:
        tok_low = _normalize_cmp_text(token).strip()
        tok_up = token.strip().upper()
        pattern = (
            _compile_cmp_ascii_pattern(token)
            if re.fullmatch(r"[A-Za-z0-9\-]+", token.strip())
            else None
        )

        def _match(hit: SearchHit) -> bool:
            if (hit.polymer_family or "").strip().upper() == tok_up and tok_up != "MULTI":
                return True
            blob = _cmp_hit_blob(hit)
            if pattern is not None:
                return pattern.search(blob) is not None
            return tok_low in blob

        _match.match_quality = lambda hit: 3 if _match(hit) else 0  # type: ignore[attr-defined]
        return _match

    matchers: list[Callable[[SearchHit], bool]] = []
    target_sq_hits = _select_target_sub_queries(sub_query_hits)
    if len(target_sq_hits) >= 2:
        branch_id_sets = [
            frozenset(h.chunk_id for h in hits) for _sq, hits in target_sq_hits
        ]
        ascii_lists = [_extract_cmp_ascii_tokens(sq) for sq, _hits in target_sq_hits]
        cjk_lists = [_extract_cjk_entity_phrases(sq) for sq, _hits in target_sq_hits]
        common_ascii = (
            set.intersection(*({t.casefold() for t in lst} for lst in ascii_lists))
            if ascii_lists
            else set()
        )
        common_cjk = (
            set.intersection(*(set(lst) for lst in cjk_lists))
            if cjk_lists
            else set()
        )
        sq_tokens = [_mmr_tokens(sq) for sq, _hits in target_sq_hits]
        common_mmr = set.intersection(*(set(t) for t in sq_tokens)) if sq_tokens else set()

        for i, (sq_text, _hits) in enumerate(target_sq_hits):
            own_ids = branch_id_sets[i]
            other_ids = set().union(
                *(branch_id_sets[j] for j in range(len(branch_id_sets)) if j != i)
            )
            exclusive_ids = own_ids - other_ids
            distinct_ascii = tuple(
                t for t in ascii_lists[i] if t.casefold() not in common_ascii
            )
            distinct_cjk = tuple(
                sorted((p for p in cjk_lists[i] if p not in common_cjk), key=len, reverse=True)
            )
            distinct_mmr_cjk = tuple(
                sorted(
                    (
                        tok
                        for tok in (sq_tokens[i] - common_mmr)
                        if len(tok) >= 2
                        and not re.fullmatch(r"[A-Za-z0-9\-]+", tok)
                        and tok not in _CMP_GENERIC_CJK_STOPWORDS
                    ),
                    key=len,
                    reverse=True,
                )
            )
            sq_clean = _normalize_cmp_text(sq_text).strip()

            def _make_sq_matcher(
                exc: frozenset[str],
                own: frozenset[str],
                dascii: tuple[str, ...],
                dcjk: tuple[str, ...],
                dmmr_cjk: tuple[str, ...],
                raw_sq: str,
            ) -> Callable[[SearchHit], bool]:
                # ASCII tokens use word-boundary regexes (strict for len <= 3,
                # safe plural/compound support for longer acronyms like MWCNT/DWCNTs).
                ascii_patterns = [_compile_cmp_ascii_pattern(tok) for tok in dascii]
                cjk_core = tuple(p for p in dcjk if len(p) >= 2)
                cjk_core_folded = tuple(_normalize_cmp_text(p) for p in cjk_core)
                # Keep non-trivial CJK bigrams strictly as tier-2 partial evidence.
                cjk_bigrams = tuple(
                    t for t in dmmr_cjk if t not in cjk_core and t not in _CMP_GENERIC_CJK_STOPWORDS
                )

                def _quality(hit: SearchHit) -> int:
                    blob = _cmp_hit_blob(hit)
                    if ascii_patterns and any(pat.search(blob) is not None for pat in ascii_patterns):
                        return 3
                    if cjk_core_folded and any(p in blob for p in cjk_core_folded):
                        return 3
                    if raw_sq and len(raw_sq) >= 2 and raw_sq in blob:
                        return 3
                    if cjk_bigrams:
                        matched_bg = sum(1 for t in cjk_bigrams if t in blob)
                        if matched_bg >= 2 or (len(cjk_bigrams) == 1 and matched_bg == 1):
                            return 2
                    if hit.chunk_id in exc:
                        return 1
                    if hit.chunk_id in own and not exc:
                        return 1
                    return 0

                def _match(hit: SearchHit) -> bool:
                    return _quality(hit) > 0

                _match.match_quality = _quality  # type: ignore[attr-defined]
                return _match

            matchers.append(
                _make_sq_matcher(
                    exclusive_ids,
                    own_ids,
                    distinct_ascii,
                    distinct_cjk,
                    distinct_mmr_cjk,
                    sq_clean,
                )
            )
        return matchers

    signals = detect_query_intent_signals(query_text)
    targets = list(signals.comparison_targets)
    if len(targets) < 2 and len(plan.soft_families) >= 2:
        targets = list(plan.soft_families)
    if len(targets) >= 2:
        for tok in targets[:4]:
            if tok.strip():
                matchers.append(_token_matcher(tok))
    return matchers


def _ensure_comparison_pre_rerank_candidates(
    merged: list[SearchHit],
    target_sub_query_hits: Sequence[tuple[str, Sequence[SearchHit]]],
    matchers: Sequence[Callable[[SearchHit], bool]],
    *,
    limit: int,
) -> list[SearchHit]:
    """Guarantee top explicit target chunks enter the pre-rerank pool.

    Runs only for ``plan.intent == 'comparison'`` with >= 2 target sub-queries.
    Evicts lowest-ranked non-reserved items from the tail when needed so pool
    size never exceeds ``limit``.
    """

    if not merged or limit <= 0 or len(target_sub_query_hits) < 2 or len(matchers) < 2:
        return merged
    per_target_min = max(2, min(4, limit // max(2, len(matchers))))
    out = list(merged)
    present_ids = {h.chunk_id for h in out}
    protected_ids: set[str] = set()

    for (_sq_text, branch_hits), matcher in zip(target_sub_query_hits, matchers, strict=False):
        if not branch_hits:
            continue
        # Count already-present strong matches for this target.
        existing_strong = [
            h for h in out if _cmp_match_quality(matcher, h) >= 2
        ]
        for h in existing_strong[:per_target_min]:
            protected_ids.add(h.chunk_id)
        need = per_target_min - len(existing_strong)
        if need <= 0:
            continue
        seen_docs = {h.doc_id for h in existing_strong}
        ranked_branch = sorted(
            (
                (_cmp_match_quality(matcher, h), 1 if h.doc_id not in seen_docs else 0, float(h.score), -idx, h)
                for idx, h in enumerate(branch_hits)
                if h.chunk_id not in present_ids and _cmp_match_quality(matcher, h) >= 2
            ),
            reverse=True,
        )
        for _q, _d, _s, _neg_i, hit in ranked_branch[:need]:
            if len(out) < limit:
                out.append(hit)
                present_ids.add(hit.chunk_id)
                protected_ids.add(hit.chunk_id)
                seen_docs.add(hit.doc_id)
                continue
            evict_idx: int | None = None
            for idx in range(len(out) - 1, -1, -1):
                if out[idx].chunk_id not in protected_ids:
                    evict_idx = idx
                    break
            if evict_idx is None:
                break
            removed = out.pop(evict_idx)
            present_ids.discard(removed.chunk_id)
            out.append(hit)
            present_ids.add(hit.chunk_id)
            protected_ids.add(hit.chunk_id)
            seen_docs.add(hit.doc_id)
    return out


def select_diverse_ranked_hits(
    ranked: Sequence[tuple[SearchHit, float]],
    *,
    top_k: int,
    max_chunks_per_doc: int | None,
    min_relevance_score: float = 0.25,
    min_score_ratio: float = 0.55,
    per_item_min_score_floor: float | None = None,
    per_item_min_ratio: float = 0.45,
    enforce_per_item_floor: bool = False,
    comparison_target_matchers: Sequence[Callable[[SearchHit], bool]] = (),
    comparison_floor_ratio: float = 0.35,
    comparison_min_score_floor: float | None = None,
) -> list[tuple[SearchHit, float]]:
    """Select up to ``top_k`` reranked hits with a per-document diversity cap.

    When ``comparison_target_matchers`` has >= 2 targets and ``top_k >= 2``,
    Pass 0 reserves at least 1 slot per target (highest-scoring candidate
    clearing ``max(comparison_min_score_floor or min_relevance_score, comparison_floor_ratio * top1)``),
    preferring distinct documents.

    Pass 1 prefers up to ``max_chunks_per_doc`` chunks per document whose score
    meets ``diversity_floor = max(min_relevance_score, best_score * min_score_ratio)``
    (always allowing the top-ranked hit so downstream abstention sees ``best``).
    Pass 2 gracefully backfills remaining slots from deferred hits in original
    descending rerank order. When ``enforce_per_item_floor`` is true (or
    ``per_item_min_score_floor`` is provided), EVERY Top-2..K hit (including
    Pass-2 backfill) must satisfy
    ``score >= max(per_item_floor, per_item_min_ratio * best_score)``.
    """

    if not ranked or top_k <= 0:
        return []

    best_score = ranked[0][1]
    apply_item_floor = enforce_per_item_floor or (per_item_min_score_floor is not None)
    item_floor = 0.0
    if apply_item_floor:
        base_floor = (
            float(per_item_min_score_floor)
            if per_item_min_score_floor is not None
            else float(min_relevance_score)
        )
        item_floor = max(base_floor, per_item_min_ratio * best_score) if best_score > 0 else base_floor

    cmp_active = len(comparison_target_matchers) >= 2 and top_k >= 2
    reserved: list[tuple[int, SearchHit, float]] = []
    reserved_indices: set[int] = set()
    if cmp_active:
        cmp_base = (
            float(comparison_min_score_floor)
            if comparison_min_score_floor is not None
            else (
                float(per_item_min_score_floor)
                if per_item_min_score_floor is not None
                else float(min_relevance_score)
            )
        )
        cmp_floor = max(cmp_base, comparison_floor_ratio * best_score) if best_score > 0 else cmp_base
        reserved = _reserve_comparison_slots(
            ranked,
            comparison_target_matchers,
            top_k=top_k,
            cmp_floor=cmp_floor,
        )
        reserved_indices = {idx for idx, _hit, _score in reserved}

    if not cmp_active and (
        max_chunks_per_doc is None or max_chunks_per_doc <= 0 or top_k <= max_chunks_per_doc
    ):
        if not apply_item_floor:
            return list(ranked[:top_k])
        filtered: list[tuple[SearchHit, float]] = [ranked[0]]
        for hit, score in ranked[1:]:
            if len(filtered) >= top_k:
                break
            if score >= item_floor:
                filtered.append((hit, score))
        return filtered

    diversity_floor = (
        max(min_relevance_score, best_score * min_score_ratio)
        if best_score > 0
        else min_relevance_score
    )

    doc_counts: dict[str, int] = {}
    selected: list[tuple[int, SearchHit, float]] = list(reserved)
    selected_indices = set(reserved_indices)
    for _idx, r_hit, _score in reserved:
        doc_counts[r_hit.doc_id] = doc_counts.get(r_hit.doc_id, 0) + 1
    # ALWAYS guarantee Top-1 (ranked[0]) is retained!
    if 0 not in selected_indices and len(selected) < top_k:
        top1_hit, top1_score = ranked[0]
        selected.insert(0, (0, top1_hit, top1_score))
        selected_indices.add(0)
        doc_counts[top1_hit.doc_id] = doc_counts.get(top1_hit.doc_id, 0) + 1
    deferred: list[tuple[int, SearchHit, float]] = []
    cap_active = max_chunks_per_doc is not None and max_chunks_per_doc > 0

    for idx, (hit, score) in enumerate(ranked):
        if len(selected) >= top_k:
            break
        if idx in selected_indices:
            continue
        if idx == 0:
            selected.append((idx, hit, score))
            doc_counts[hit.doc_id] = doc_counts.get(hit.doc_id, 0) + 1
            continue
        if apply_item_floor and score < item_floor:
            continue
        count = doc_counts.get(hit.doc_id, 0)
        if (not cap_active or count < max_chunks_per_doc) and (not cap_active or score >= diversity_floor):
            selected.append((idx, hit, score))
            doc_counts[hit.doc_id] = count + 1
        else:
            deferred.append((idx, hit, score))

    if len(selected) < top_k:
        for item in deferred:
            if apply_item_floor and item[2] < item_floor:
                continue
            selected.append(item)
            if len(selected) >= top_k:
                break

    selected.sort(key=lambda item: (-item[2], item[0]))
    return [(hit, score) for _idx, hit, score in selected]


def _is_v2_child_chunk_id(chunk_id: str) -> bool:
    return bool(re.search(r"#[ct]\d+$", chunk_id))


def _dedup_child_chunks_by_block_id(
    ranked: Sequence[tuple[SearchHit, float]],
) -> list[tuple[SearchHit, float]]:
    """Keep only the highest-scoring child slice per parent ``block_id``.

    Only collapses duplicates involving V2 child chunk IDs (``#c{i}`` /
    ``#t{i}``) so distinct legacy V1 blocks or test fixtures sharing a
    placeholder ``block_id`` remain untouched.
    """

    seen_child_blocks: set[str] = set()
    seen_any_blocks: set[str] = set()
    out: list[tuple[SearchHit, float]] = []
    for hit, score in ranked:
        bid = hit.block_id
        if bid:
            is_child = _is_v2_child_chunk_id(hit.chunk_id)
            if is_child and (bid in seen_child_blocks or bid in seen_any_blocks):
                continue
            if not is_child and bid in seen_child_blocks:
                continue
            seen_any_blocks.add(bid)
            if is_child:
                seen_child_blocks.add(bid)
        out.append((hit, score))
    return out


def _item_dict(item: EvidenceItem) -> dict[str, Any]:
    data = asdict(item)
    data["channels"] = list(item.channels)
    return data


_PYPDF_FALLBACK_SCORE_FACTOR = 0.85


def _is_pypdf_fallback_fingerprint(fp: Any) -> bool:
    return isinstance(fp, str) and fp.strip().lower().startswith("pypdf_fallback")


def _lookup_doc_parser_fingerprints(
    doc_ids: Sequence[str],
    *,
    conn: Any = None,
    database_url: str | None = None,
    scope_tag: str = "public",
) -> dict[str, str]:
    """Best-effort lookup of ``raw_documents.parser_fingerprint`` for Mode B ranking."""

    unique_ids = list(dict.fromkeys(d for d in doc_ids if d))
    if not unique_ids or (conn is None and not database_url):
        return {}
    sql = """
    SELECT doc_id, parser_fingerprint
    FROM raw_documents
    WHERE doc_id = ANY(%s)
      AND scope_tag = %s
    """
    out: dict[str, str] = {}
    try:
        if conn is not None:
            tx_factory = getattr(conn, "transaction", None)
            if callable(tx_factory):
                with tx_factory():
                    rows = conn.execute(sql, (unique_ids, scope_tag)).fetchall()
            else:
                rows = conn.execute(sql, (unique_ids, scope_tag)).fetchall()
        else:
            with connect(database_url) as managed_conn:
                rows = managed_conn.execute(sql, (unique_ids, scope_tag)).fetchall()
        for row in rows:
            if row is None:
                continue
            if isinstance(row, Mapping):
                doc_id = row.get("doc_id")
                fp = row.get("parser_fingerprint")
            elif len(row) >= 2:
                doc_id, fp = row[0], row[1]
            else:
                continue
            if doc_id and fp:
                out[str(doc_id)] = str(fp)
    except Exception:  # noqa: BLE001 — mock rows or legacy schemas lacking the column stay compatible
        return {}
    return out


def _apply_pypdf_fallback_penalty(
    ranked: list[tuple[SearchHit, float]],
    *,
    conn: Any = None,
    database_url: str | None = None,
    scope_tag: str = "public",
    penalized_pre_scores: dict[str, float] | None = None,
) -> list[tuple[SearchHit, float]]:
    """Apply auditable 0.85x ranking discount to ``pypdf_fallback`` chunks.

    When ``penalized_pre_scores`` is supplied, it is populated with
    ``{chunk_id: pre_penalty_score}`` strictly for hits that actually received
    the ``pypdf_fallback`` discount.
    """

    if not ranked:
        return ranked
    inline_fps: dict[str, str] = {}
    missing_doc_ids: list[str] = []
    for hit, _score in ranked:
        hit_fp = getattr(hit, "parser_fingerprint", None)
        if isinstance(hit_fp, str) and hit_fp.strip():
            inline_fps[hit.doc_id] = hit_fp
        elif hit.doc_id:
            missing_doc_ids.append(hit.doc_id)
    db_fps = (
        _lookup_doc_parser_fingerprints(
            missing_doc_ids,
            conn=conn,
            database_url=database_url,
            scope_tag=scope_tag,
        )
        if missing_doc_ids
        else {}
    )
    if not inline_fps and not db_fps:
        return ranked
    adjusted: list[tuple[int, SearchHit, float]] = []
    changed = False
    for idx, (hit, score) in enumerate(ranked):
        fp = inline_fps.get(hit.doc_id) or db_fps.get(hit.doc_id)
        raw_score = float(score)
        if _is_pypdf_fallback_fingerprint(fp):
            if penalized_pre_scores is not None:
                penalized_pre_scores[hit.chunk_id] = raw_score
            adjusted.append((idx, hit, raw_score * _PYPDF_FALLBACK_SCORE_FACTOR))
            changed = True
        else:
            adjusted.append((idx, hit, raw_score))
    if not changed:
        return ranked
    adjusted.sort(key=lambda item: (-item[2], item[0]))
    return [(hit, score) for _idx, hit, score in adjusted]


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
    query_planner: QueryPlanFn | None = None
    alias_cache_ttl_s: float = 30.0
    alias_cache_max_entries: int = 64
    _alias_lock: threading.Lock = field(
        default_factory=threading.Lock,
        init=False,
        repr=False,
        compare=False,
    )
    _alias_cache: dict[str, tuple[float, dict[str, list[str]]]] = field(
        default_factory=dict,
        init=False,
        repr=False,
        compare=False,
    )

    def clear_alias_cache(self) -> None:
        """Drop the database-url alias registry so the next lookup reloads it."""

        with self._alias_lock:
            if isinstance(self._alias_cache, dict):
                self._alias_cache.clear()
            else:
                self._alias_cache = {}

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
        include_conflicts: bool = False,
        allow_taxonomy_analogy: bool = False,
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
        aliases = self._resolve_aliases(alias_registry, scope_tag=caller_scope_filter)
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
                allow_taxonomy_analogy=allow_taxonomy_analogy,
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
                include_conflicts=include_conflicts,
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
            cancel_event: threading.Event | None = None,
        ) -> tuple[LiteratureSearchResult, str]:
            if cancel_event is not None and cancel_event.is_set():
                return (
                    LiteratureSearchResult(
                        items=[],
                        abstained=True,
                        abstention_reason="cancelled",
                    ),
                    mech_with_family,
                )
            use_planner = (
                self.query_planner is not None and mech_cfg.enable_bilingual_retrieval
            )
            primary_en_query: str | None = None
            if (
                not use_planner
                and mech_cfg.enable_bilingual_retrieval
                and self.bilingual_rewriter is not None
                and candidates
                and is_chinese_dominant(candidates[0])
            ):
                primary_en_query = self._rewrite_bilingual_en(candidates[0])
            if cancel_event is not None and cancel_event.is_set():
                return (
                    LiteratureSearchResult(
                        items=[],
                        abstained=True,
                        abstention_reason="cancelled",
                    ),
                    mech_with_family,
                )
            batch_targets: list[str] = []
            if mech_cfg.use_dense:
                if len(candidates) >= 2:
                    batch_targets.extend(candidates[:2])
                elif candidates and primary_en_query:
                    batch_targets.append(candidates[0])
                if primary_en_query:
                    batch_targets.append(primary_en_query)
            pre_vecs = (
                self._embed_batch(batch_targets, cancel_event=cancel_event)
                if batch_targets
                else {}
            )
            result = LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="no_evidence",
            )
            matched_candidate = mech_with_family
            for idx, candidate in enumerate(candidates):
                if cancel_event is not None and cancel_event.is_set():
                    return (
                        LiteratureSearchResult(
                            items=[],
                            abstained=True,
                            abstention_reason="cancelled",
                        ),
                        matched_candidate,
                    )
                cand_en_query = primary_en_query if idx == 0 else None
                cand_en_vec = (
                    pre_vecs.get(cand_en_query) if cand_en_query is not None else None
                )
                impl_kwargs: dict[str, Any] = {
                    "caller_scope_filter": caller_scope_filter,
                    "config": mech_cfg,
                    "alias_registry": aliases,
                    "polymer_family": polymer_family,
                    "doc_type": doc_type,
                    "canonical_grade": canonical_grade,
                    "on_stage": stage_cb,
                    "emit_retrieving": False,
                    "precomputed_vector": pre_vecs.get(candidate),
                    "precomputed_en_query": cand_en_query,
                    "precomputed_en_vector": cand_en_vec,
                    "bilingual_already_attempted": (idx == 0 and primary_en_query is None and (
                        mech_cfg.enable_bilingual_retrieval
                        and self.bilingual_rewriter is not None
                        and is_chinese_dominant(candidate)
                    )),
                }
                if cancel_event is not None and _callable_accepts_kwarg(
                    self._search_literature_impl, "cancel_event"
                ):
                    impl_kwargs["cancel_event"] = cancel_event
                result = self._search_literature_impl(candidate, **impl_kwargs)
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
                include_conflicts=include_conflicts,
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
            lit_cancel_event = threading.Event()
            buffered_stages: list[tuple[str, dict[str, Any]]] = []

            def _speculative_stage(stage: str, detail: dict[str, Any]) -> None:
                live = False
                with stage_lock:
                    if gate_aborted.is_set() or lit_cancel_event.is_set():
                        return
                    if gate_passed.is_set():
                        live = True
                    else:
                        buffered_stages.append((stage, detail))
                if live:
                    _stage_once(stage, detail)

            lit_future = _submit_with_context(
                _MODE_C_SPECULATIVE_POOL,
                _run_mode_c_literature,
                _speculative_stage,
                lit_cancel_event,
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
                _cancel_event_and_future(lit_cancel_event, lit_future)
                raise

            if gated.abstained:
                if (
                    cfg.mode_c_preserve_literature_on_empty_gate
                    and gated.gated_structured_facts is not None
                    and gated.abstention_reason == "empty_intersection"
                ):
                    with stage_lock:
                        gate_passed.set()
                        to_flush = list(buffered_stages)
                        buffered_stages.clear()
                    for st, det in to_flush:
                        _stage_once(st, det)
                    try:
                        literature, matched_candidate = lit_future.result(
                            timeout=MODE_C_SPECULATIVE_TIMEOUT_S
                        )
                    except FuturesTimeoutError:
                        with stage_lock:
                            gate_aborted.set()
                            buffered_stages.clear()
                        _cancel_event_and_future(lit_cancel_event, lit_future)
                        logger.warning(
                            "Mode C speculative literature timed out after %.2fs (empty_intersection branch)",
                            MODE_C_SPECULATIVE_TIMEOUT_S,
                        )
                        literature = LiteratureSearchResult(
                            items=[],
                            abstained=True,
                            abstention_reason="timeout",
                        )
                        matched_candidate = mech_with_family
                    mechanism = [] if literature.abstained else literature.items
                    if mechanism and gated.gated_structured_facts is not None:
                        _emit_structured(on_structured, decision, gated.gated_structured_facts)
                    return _response(
                        query=query_text,
                        route=decision,
                        config=cfg,
                        abstained=not mechanism,
                        reason=None if mechanism else "empty_intersection",
                        gated=gated.gated_structured_facts,
                        supplementary=[],
                        mechanism=mechanism,
                        mechanism_query=matched_candidate,
                        bilingual_en_query=literature.bilingual_en_query,
                        fallback_mode=getattr(gated, "fallback_mode", None),
                        analogy_suggestions=list(
                            getattr(gated, "analogy_suggestions", None) or []
                        ),
                    )
                with stage_lock:
                    gate_aborted.set()
                    buffered_stages.clear()
                _cancel_event_and_future(lit_cancel_event, lit_future)
                return gated

            if gated.gated_structured_facts is not None:
                _emit_structured(on_structured, decision, gated.gated_structured_facts)

            with stage_lock:
                gate_passed.set()
                to_flush = list(buffered_stages)
                buffered_stages.clear()
            for st, det in to_flush:
                _stage_once(st, det)

            try:
                literature, matched_candidate = lit_future.result(
                    timeout=MODE_C_SPECULATIVE_TIMEOUT_S
                )
            except FuturesTimeoutError:
                with stage_lock:
                    gate_aborted.set()
                    buffered_stages.clear()
                _cancel_event_and_future(lit_cancel_event, lit_future)
                logger.warning(
                    "Mode C speculative literature timed out after %.2fs",
                    MODE_C_SPECULATIVE_TIMEOUT_S,
                )
                literature = LiteratureSearchResult(
                    items=[],
                    abstained=True,
                    abstention_reason="timeout",
                )
                matched_candidate = mech_with_family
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
                include_conflicts=include_conflicts,
                on_stage=_stage_once,
            )
            if gated.abstained:
                if (
                    cfg.mode_c_preserve_literature_on_empty_gate
                    and gated.gated_structured_facts is not None
                    and gated.abstention_reason == "empty_intersection"
                ):
                    literature, matched_candidate = _run_mode_c_literature(_stage_once)
                    mechanism = [] if literature.abstained else literature.items
                    if mechanism and gated.gated_structured_facts is not None:
                        _emit_structured(on_structured, decision, gated.gated_structured_facts)
                    return _response(
                        query=query_text,
                        route=decision,
                        config=cfg,
                        abstained=not mechanism,
                        reason=None if mechanism else "empty_intersection",
                        gated=gated.gated_structured_facts,
                        supplementary=[],
                        mechanism=mechanism,
                        mechanism_query=matched_candidate,
                        bilingual_en_query=literature.bilingual_en_query,
                        fallback_mode=getattr(gated, "fallback_mode", None),
                        analogy_suggestions=list(
                            getattr(gated, "analogy_suggestions", None) or []
                        ),
                    )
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
        allow_taxonomy_analogy: bool = False,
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
            allow_taxonomy_analogy=allow_taxonomy_analogy,
            on_stage=on_stage,
            emit_retrieving=True,
        )

    def _rewrite_bilingual_en(self, query_text: str) -> str | None:
        if self.bilingual_rewriter is None or not is_chinese_dominant(query_text):
            return None
        try:
            raw = self.bilingual_rewriter(query_text)
        except (CacheMissInOfflineModeError, NonZeroTemperatureError):
            raise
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

    def _supports_unified_rerank(self) -> bool:
        return bool(getattr(self.rerank_fn, "_supports_unified_cross_lingual", False))

    def _resolve_thresholds(self, cfg: RetrievalConfig) -> tuple[float, float, float]:
        model_id = getattr(self.rerank_fn, "_rerank_model_id", None)
        _rec_low, rec_high, rec_floor = recommended_rerank_thresholds(model_id)
        tau_low = cfg.min_relevance_score
        tau_high = cfg.crag_high_threshold if cfg.crag_high_threshold is not None else rec_high
        if tau_high < tau_low:
            tau_high = max(tau_low, rec_high)
        tau_floor = (
            cfg.per_item_min_score_floor
            if cfg.per_item_min_score_floor is not None
            else (rec_floor if self._supports_unified_rerank() else cfg.min_relevance_score)
        )
        return tau_low, tau_high, tau_floor

    def _resolve_plan(self, query_text: str) -> QueryPlan | None:
        if self.query_planner is None:
            return None
        try:
            plan = self.query_planner(query_text)
        except (CacheMissInOfflineModeError, NonZeroTemperatureError):
            raise
        except Exception as exc:  # noqa: BLE001 - degrade safely to legacy path
            logger.warning("query_planner failed: %s", exc)
            return None
        return plan if isinstance(plan, QueryPlan) else None

    @staticmethod
    def _build_crag_rescue_query(
        query_text: str,
        *,
        plan: QueryPlan | None,
        en_query: str | None,
    ) -> str | None:
        parts: list[str] = []
        seen: set[str] = set()
        orig_norm = " ".join(query_text.split()).casefold()

        def _add(raw: str | None) -> None:
            if not raw:
                return
            cleaned = " ".join(raw.split())
            if not cleaned:
                return
            key = cleaned.casefold()
            if key in seen:
                return
            seen.add(key)
            parts.append(cleaned)

        if plan is not None and plan.lexical_synonyms:
            for syn in plan.lexical_synonyms[:6]:
                _add(syn)
        if plan is not None and plan.soft_entities:
            for ent in plan.soft_entities[:4]:
                _add(ent)
        if en_query:
            _add(en_query)
        else:
            if is_chinese_dominant(query_text):
                _add(build_glossary_fallback_en_query(query_text))
            else:
                _add(build_glossary_fallback_zh_query(query_text))
        if not parts:
            return None
        candidate = " ".join(parts)
        if candidate.casefold() == orig_norm:
            return None
        return candidate

    def _finalize_ranked(
        self,
        ranked: list[tuple[SearchHit, float]],
        *,
        cfg: RetrievalConfig,
        canonical_grade: str | None,
        en_query: str | None,
        caller_scope_filter: str,
        comparison_target_matchers: Sequence[Callable[[SearchHit], bool]] = (),
    ) -> LiteratureSearchResult:
        if not ranked:
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="no_evidence",
                bilingual_en_query=en_query,
            )
        ranked = _dedup_child_chunks_by_block_id(ranked)
        tau_low, _tau_high, tau_floor = self._resolve_thresholds(cfg)
        is_unified = self._supports_unified_rerank()
        use_item_floor = (
            cfg.enforce_per_item_floor
            or cfg.per_item_min_score_floor is not None
            or (is_unified and cfg.experiment_id is None)
        )
        diversity_active = (
            cfg.max_chunks_per_doc is not None
            and cfg.max_chunks_per_doc > 0
            and cfg.top_k > cfg.max_chunks_per_doc
            and canonical_grade is None
        )
        cmp_active = len(comparison_target_matchers) >= 2 and cfg.top_k >= 2
        penalized_pre_scores: dict[str, float] = {}
        ranked = _apply_pypdf_fallback_penalty(
            ranked,
            conn=self.conn,
            database_url=self.database_url,
            scope_tag=caller_scope_filter,
            penalized_pre_scores=penalized_pre_scores,
        )
        best = ranked[0][1]
        if best < tau_low:
            top_cid = ranked[0][0].chunk_id
            if (
                len(ranked) == 1
                and top_cid in penalized_pre_scores
                and penalized_pre_scores[top_cid] >= tau_low
                and (not use_item_floor or penalized_pre_scores[top_cid] >= tau_floor)
            ):
                # Single surviving pypdf_fallback evidence remains recallable when
                # its pre-penalty score satisfied both tau_low and tau_floor.
                use_item_floor = False
            else:
                return LiteratureSearchResult(
                    items=[],
                    abstained=True,
                    abstention_reason="low_relevance",
                    bilingual_en_query=en_query,
                )
        elif len(ranked) == 1 and use_item_floor and ranked[0][1] < tau_floor:
            top_cid = ranked[0][0].chunk_id
            if top_cid in penalized_pre_scores and penalized_pre_scores[top_cid] >= tau_floor:
                # Single surviving pypdf_fallback evidence remains recallable only when
                # its pre-penalty score actually satisfied tau_floor.
                use_item_floor = False
            else:
                return LiteratureSearchResult(
                    items=[],
                    abstained=True,
                    abstention_reason="low_relevance",
                    bilingual_en_query=en_query,
                )
        use_mmr = (
            is_unified
            or cfg.enable_crag_retry
            or cfg.enforce_per_item_floor
            or cfg.per_item_min_score_floor is not None
        )
        protected_chunk_ids: frozenset[str] = frozenset()
        if cmp_active:
            cmp_floor = max(tau_floor, 0.35 * best) if best > 0 else tau_floor
            reserved = _reserve_comparison_slots(
                ranked,
                comparison_target_matchers,
                top_k=cfg.top_k,
                cmp_floor=cmp_floor,
            )
            protected_chunk_ids = frozenset(hit.chunk_id for _i, hit, _s in reserved)
        if diversity_active or use_item_floor or cmp_active:
            # Oversample slightly before MMR so near-duplicate suppression can fill top_k.
            select_k = cfg.top_k + (4 if use_mmr else 0)
            selected = select_diverse_ranked_hits(
                ranked,
                top_k=select_k,
                max_chunks_per_doc=cfg.max_chunks_per_doc if diversity_active else None,
                min_relevance_score=tau_low,
                min_score_ratio=cfg.diversity_min_score_ratio,
                per_item_min_score_floor=tau_floor if use_item_floor else None,
                per_item_min_ratio=cfg.per_item_min_ratio,
                enforce_per_item_floor=use_item_floor,
                comparison_target_matchers=comparison_target_matchers if cmp_active else (),
                comparison_floor_ratio=0.35,
                comparison_min_score_floor=tau_floor if cmp_active else None,
            )
        else:
            selected = list(ranked[: cfg.top_k + (4 if use_mmr else 0)])
        if use_mmr:
            selected = _mmr_deduplicate_ranked(
                selected,
                jaccard_threshold=cfg.mmr_jaccard_threshold,
                top_k=cfg.top_k,
                protected_chunk_ids=protected_chunk_ids,
            )
        else:
            selected = selected[: cfg.top_k]

        items = [_evidence(hit, rerank_score=score) for hit, score in selected]
        if cfg.enable_adjacent_context and (self.conn is not None or self.database_url):
            items = _expand_adjacent_context(
                items,
                conn=self.conn,
                database_url=self.database_url,
                scope_tag=caller_scope_filter,
            )
        return LiteratureSearchResult(
            items=items,
            abstained=False,
            abstention_reason=None,
            bilingual_en_query=en_query,
        )

    def _maybe_crag_rescue(
        self,
        query_text: str,
        merged: list[SearchHit],
        ranked: list[tuple[SearchHit, float]],
        *,
        retrieval_filter: RetrievalFilter,
        cfg: RetrievalConfig,
        aliases: Mapping[str, Any] | None,
        plan: QueryPlan | None,
        en_query: str | None,
        on_stage: StageCallback | None,
    ) -> list[tuple[SearchHit, float]]:
        if not cfg.enable_crag_retry or not ranked or self.rerank_fn is None:
            return ranked
        tau_low, tau_high, _tau_floor = self._resolve_thresholds(cfg)
        best = ranked[0][1]
        # Fast path: confident hit (>= tau_high) or clearly out-of-scope (< tau_low).
        if best >= tau_high or best < tau_low:
            return ranked
        rescue_query = self._build_crag_rescue_query(
            query_text,
            plan=plan,
            en_query=en_query,
        )
        if not rescue_query:
            return ranked
        _emit_stage(on_stage, "crag_retry", {"best_score": round(best, 4)})
        try:
            rescue_vec = self._embed_query(rescue_query) if cfg.use_dense else None
            rescue_raw = self._search(
                rescue_query,
                retrieval_filter,
                cfg,
                aliases,
                top_k=cfg.pre_rerank_limit,
                query_vector=rescue_vec,
                soft_families=plan.soft_families if plan is not None else (),
            )
        except (CacheMissInOfflineModeError, NonZeroTemperatureError):
            raise
        except Exception as exc:  # noqa: BLE001 - rescue is best-effort
            logger.warning("CRAG rescue search failed: %s", exc)
            return ranked
        if rescue_raw and cfg.filter_literature_noise:
            rescue_clean = [h for h in rescue_raw if not is_literature_noise_hit(h)]
        else:
            rescue_clean = rescue_raw
        existing_ids = {h.chunk_id for h in merged}
        new_hits = [h for h in rescue_clean if h.chunk_id not in existing_ids]
        if not new_hits:
            return ranked
        combined_pool = merged + new_hits
        try:
            rescued_ranked = rerank_hits(
                query_text,
                combined_pool,
                rerank_fn=self.rerank_fn,
                top_k=len(combined_pool),
            )
        except (CacheMissInOfflineModeError, NonZeroTemperatureError):
            raise
        except Exception as exc:  # noqa: BLE001 - keep original ranking on rescue rerank error
            logger.warning("CRAG rescue rerank failed: %s", exc)
            return ranked
        if rescued_ranked and rescued_ranked[0][1] > best:
            return rescued_ranked
        return ranked

    def _search_planned_literature(
        self,
        query_text: str,
        plan: QueryPlan,
        *,
        retrieval_filter: RetrievalFilter,
        cfg: RetrievalConfig,
        aliases: Mapping[str, Any] | None,
        canonical_grade: str | None,
        on_stage: StageCallback | None,
        precomputed_vector: Sequence[float] | None = None,
        taxonomy_terms: Sequence[str] = (),
        taxonomy_suggestions: Sequence[dict[str, Any]] = (),
        cancel_event: threading.Event | None = None,
    ) -> LiteratureSearchResult:
        """Bidirectional ZH<->EN and comparison sub-query retrieval via QueryPlan."""

        if cancel_event is not None and cancel_event.is_set():
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="cancelled",
            )
        branch_queries = [
            q
            for q in dict.fromkeys(
                (query_text, plan.zh_query, plan.en_query, *plan.sub_queries[:3])
            )
            if q and q.strip()
        ]
        if not branch_queries:
            branch_queries = [query_text]
        en_query_out = (
            plan.en_query
            if plan.en_query and not is_chinese_dominant(plan.en_query)
            else None
        )
        vecs: dict[str, Sequence[float]] = {}
        if cfg.use_dense:
            to_embed: list[str] = []
            for bq in branch_queries:
                if bq == query_text and precomputed_vector is not None:
                    vecs[bq] = precomputed_vector
                else:
                    to_embed.append(bq)
            if to_embed:
                vecs.update(self._embed_batch(to_embed, cancel_event=cancel_event))

        soft_fams = plan.soft_families
        per_branch_limit = max(cfg.recall_k, cfg.pre_rerank_limit)

        accepts_conf = _search_accepts_out_confidence(self._search)
        accepts_cancel = _callable_accepts_kwarg(self._search, "cancel_event")

        def _recall_branch(
            bq: str,
            branch_cancel: threading.Event | None = None,
        ) -> tuple[list[SearchHit], list[SearchHit], float | None]:
            if (branch_cancel is not None and branch_cancel.is_set()) or (
                cancel_event is not None and cancel_event.is_set()
            ):
                return [], [], None
            conf_box: list[float | None] = []
            search_kwargs: dict[str, Any] = {
                "top_k": per_branch_limit,
                "query_vector": vecs.get(bq),
                "soft_families": soft_fams,
            }
            if accepts_conf:
                search_kwargs["out_confidence"] = conf_box
            if accepts_cancel and branch_cancel is not None:
                search_kwargs["cancel_event"] = branch_cancel
            raw_hits = self._search(
                bq,
                retrieval_filter,
                cfg,
                aliases,
                **search_kwargs,
            )
            if raw_hits and cfg.filter_literature_noise:
                clean_hits = [hit for hit in raw_hits if not is_literature_noise_hit(hit)]
            else:
                clean_hits = raw_hits
            raw_conf = conf_box[0] if conf_box else None
            return clean_hits, raw_hits, raw_conf

        branch_clean: list[list[SearchHit]] = []
        branch_raw: list[list[SearchHit]] = []
        branch_confs: list[float | None] = []
        errors: list[Exception] = []
        timeout_count = 0
        use_threads = (
            len(branch_queries) > 1 and getattr(self.index_store, "_conn", None) is None
        )
        if use_threads:
            branch_events = [threading.Event() for _ in branch_queries]
            futures = [
                _submit_with_context(_BILINGUAL_RECALL_POOL, _recall_branch, bq, ev)
                for bq, ev in zip(branch_queries, branch_events, strict=True)
            ]
            for fut in futures:
                fut.add_done_callback(_swallow_detached)
            recall_deadline = time.monotonic() + BILINGUAL_RECALL_TIMEOUT_S
            for idx, (bq, fut, ev) in enumerate(
                zip(branch_queries, futures, branch_events, strict=True)
            ):
                try:
                    c_hits, r_hits, r_conf = fut.result(
                        timeout=_remaining_timeout(recall_deadline)
                    )
                    branch_clean.append(c_hits)
                    branch_raw.append(r_hits)
                    branch_confs.append(r_conf)
                except (CacheMissInOfflineModeError, NonZeroTemperatureError):
                    for rem_ev, rem_fut in zip(
                        branch_events[idx:], futures[idx:], strict=True
                    ):
                        _cancel_event_and_future(rem_ev, rem_fut)
                    raise
                except FuturesTimeoutError:
                    timeout_count += 1
                    _cancel_event_and_future(ev, fut)
                    logger.warning(
                        "planned recall branch %r timed out after %.2fs",
                        bq[:40],
                        BILINGUAL_RECALL_TIMEOUT_S,
                    )
                except Exception as exc:  # noqa: BLE001 - degrade to surviving branches
                    errors.append(exc)
                    logger.warning("planned recall branch %r failed: %s", bq[:40], exc)
        else:
            for bq in branch_queries:
                try:
                    c_hits, r_hits, r_conf = _recall_branch(bq, cancel_event)
                    branch_clean.append(c_hits)
                    branch_raw.append(r_hits)
                    branch_confs.append(r_conf)
                except (CacheMissInOfflineModeError, NonZeroTemperatureError):
                    raise
                except Exception as exc:  # noqa: BLE001 - degrade to surviving branches
                    errors.append(exc)
                    logger.warning("planned recall branch %r failed: %s", bq[:40], exc)

        if errors and not any(branch_clean) and not any(branch_raw):
            raise errors[0]
        if timeout_count and not any(branch_clean) and not any(branch_raw):
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="timeout",
                bilingual_en_query=en_query_out,
            )

        has_any_clean = any(branch_clean)
        effective_branches = branch_clean if has_any_clean else branch_raw
        sub_query_set = set(plan.sub_queries[:3])
        sub_query_hits: list[tuple[str, Sequence[SearchHit]]] = []
        if plan.intent == "comparison":
            for bq, b_hits in zip(branch_queries, effective_branches, strict=False):
                if bq in sub_query_set:
                    sub_query_hits.append((bq, b_hits))
        target_sub_query_hits = (
            _select_target_sub_queries(sub_query_hits)
            if plan.intent == "comparison"
            else []
        )
        comparison_matchers = _build_comparison_matchers(
            query_text,
            plan,
            target_sub_query_hits if target_sub_query_hits else sub_query_hits,
        )
        trgm_hint_hits = self._recall_trgm_grade_hints(
            query_text,
            retrieval_filter=retrieval_filter,
            cfg=cfg,
            aliases=aliases,
            canonical_grade=canonical_grade,
        )
        merged = merge_cross_lingual_hits(
            effective_branches,
            secondary_weight=cfg.cross_lingual_secondary_weight,
            pre_rerank_doc_cap=cfg.pre_rerank_doc_cap,
            min_branch_score_floor=cfg.cross_lingual_min_branch_confidence,
            branch_confidences=branch_confs if any(c is not None for c in branch_confs) else None,
            limit=cfg.pre_rerank_limit,
        )
        if trgm_hint_hits:
            merged = self._merge_trgm_hint_hits(
                merged,
                trgm_hint_hits,
                limit=cfg.pre_rerank_limit,
            )
        if plan.intent == "comparison" and len(target_sub_query_hits) >= 2:
            merged = _ensure_comparison_pre_rerank_candidates(
                merged,
                target_sub_query_hits,
                comparison_matchers,
                limit=cfg.pre_rerank_limit,
            )
        planned_tax_mode: str | None = None
        if taxonomy_terms and not (cancel_event is not None and cancel_event.is_set()):
            merged = self._taxonomy_weak_expand_hits(
                query_text,
                taxonomy_terms,
                merged,
                retrieval_filter=retrieval_filter,
                cfg=cfg,
                aliases=aliases,
                cancel_event=cancel_event,
            )
            planned_tax_mode = "taxonomy_analogy"
        if not merged:
            return self._annotate_taxonomy_result(
                LiteratureSearchResult(
                    items=[],
                    abstained=True,
                    abstention_reason="no_evidence",
                    bilingual_en_query=en_query_out,
                ),
                fallback_mode=planned_tax_mode,
                suggestions=list(taxonomy_suggestions) if planned_tax_mode else [],
            )
        if not cfg.use_rerank:
            deduped_merged = [
                h for h, _s in _dedup_child_chunks_by_block_id([(h, h.score) for h in merged])
            ]
            items = [_evidence(hit) for hit in deduped_merged[: cfg.top_k]]
            if cfg.enable_adjacent_context and (self.conn is not None or self.database_url):
                items = _expand_adjacent_context(
                    items,
                    conn=self.conn,
                    database_url=self.database_url,
                    scope_tag=retrieval_filter.caller_scope_filter,
                )
            return self._annotate_taxonomy_result(
                LiteratureSearchResult(
                    items=items,
                    abstained=False,
                    abstention_reason=None,
                    bilingual_en_query=en_query_out,
                ),
                fallback_mode=planned_tax_mode,
                suggestions=list(taxonomy_suggestions) if planned_tax_mode else [],
            )
        if self.rerank_fn is None:
            raise RuntimeError(_RERANK_REQUIRED)
        _emit_stage(on_stage, "reranking", {"candidates": len(merged)})

        if self._supports_unified_rerank() or en_query_out is None:
            ranked = rerank_hits(
                query_text,
                merged,
                rerank_fn=self.rerank_fn,
                top_k=len(merged),
            )
        else:
            zh_indexed: list[tuple[int, SearchHit]] = []
            en_indexed: list[tuple[int, SearchHit]] = []
            for idx, hit in enumerate(merged):
                if is_chinese_dominant(hit.body_text or hit.searchable_text):
                    zh_indexed.append((idx, hit))
                else:
                    en_indexed.append((idx, hit))
            zh_q = plan.zh_query or query_text
            en_q = en_query_out
            combined_scored: list[tuple[int, SearchHit, float]] = []
            for q_text, indexed in ((zh_q, zh_indexed), (en_q, en_indexed)):
                if not indexed:
                    continue
                bucket_hits = [h for _i, h in indexed]
                idx_by_cid = {h.chunk_id: i for i, h in indexed}
                scored = rerank_hits(
                    q_text,
                    bucket_hits,
                    rerank_fn=self.rerank_fn,
                    top_k=len(bucket_hits),
                )
                combined_scored.extend(
                    (idx_by_cid[h.chunk_id], h, s)
                    for h, s in scored
                    if h.chunk_id in idx_by_cid
                )
            combined_scored.sort(key=lambda item: (-item[2], item[0]))
            ranked = [(h, s) for _i, h, s in combined_scored]

        ranked = self._maybe_crag_rescue(
            query_text,
            merged,
            ranked,
            retrieval_filter=retrieval_filter,
            cfg=cfg,
            aliases=aliases,
            plan=plan,
            en_query=en_query_out,
            on_stage=on_stage,
        )
        planned_final = self._finalize_ranked(
            ranked,
            cfg=cfg,
            canonical_grade=canonical_grade,
            en_query=en_query_out,
            caller_scope_filter=retrieval_filter.caller_scope_filter,
            comparison_target_matchers=comparison_matchers,
        )
        return self._annotate_taxonomy_result(
            planned_final,
            fallback_mode=planned_tax_mode,
            suggestions=list(taxonomy_suggestions) if planned_tax_mode else [],
        )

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
        taxonomy_terms: Sequence[str] = (),
        taxonomy_suggestions: Sequence[dict[str, Any]] = (),
        cancel_event: threading.Event | None = None,
    ) -> LiteratureSearchResult:
        if cancel_event is not None and cancel_event.is_set():
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="cancelled",
                bilingual_en_query=en_query,
            )
        zh_vec = precomputed_vector
        en_vec = precomputed_en_vector
        if cfg.use_dense:
            to_embed: list[str] = []
            if zh_vec is None:
                to_embed.append(query_text)
            if en_vec is None:
                to_embed.append(en_query)
            if to_embed:
                embedded = self._embed_batch(to_embed, cancel_event=cancel_event)
                if zh_vec is None:
                    zh_vec = embedded.get(query_text)
                if en_vec is None:
                    en_vec = embedded.get(en_query)

        accepts_conf = _search_accepts_out_confidence(self._search)
        accepts_cancel = _callable_accepts_kwarg(self._search, "cancel_event")

        def _recall_one(
            q_text: str,
            q_vec: Sequence[float] | None,
            branch_cancel: threading.Event | None = None,
        ) -> tuple[list[SearchHit], list[SearchHit], float | None]:
            if (branch_cancel is not None and branch_cancel.is_set()) or (
                cancel_event is not None and cancel_event.is_set()
            ):
                return [], [], None
            is_unified = self._supports_unified_rerank()
            conf_box: list[float | None] = []
            search_kwargs: dict[str, Any] = {
                "top_k": cfg.pre_rerank_limit if is_unified else None,
                "query_vector": q_vec,
            }
            if accepts_conf:
                search_kwargs["out_confidence"] = conf_box
            if accepts_cancel and branch_cancel is not None:
                search_kwargs["cancel_event"] = branch_cancel
            raw_hits = self._search(
                q_text,
                retrieval_filter,
                cfg,
                aliases,
                **search_kwargs,
            )
            if raw_hits and cfg.filter_literature_noise:
                if is_unified:
                    clean_hits = [hit for hit in raw_hits if not is_literature_noise_hit(hit)]
                else:
                    clean_hits = self._filter_literature_noise(
                        q_text,
                        retrieval_filter,
                        cfg,
                        aliases,
                        raw_hits,
                        query_vector=q_vec,
                        allow_unfiltered_fallback=False,
                        cancel_event=branch_cancel,
                    )
            else:
                clean_hits = raw_hits
            raw_conf = conf_box[0] if conf_box else None
            return clean_hits, raw_hits, raw_conf

        zh_clean: list[SearchHit] = []
        zh_raw: list[SearchHit] = []
        zh_conf: float | None = None
        en_clean: list[SearchHit] = []
        en_raw: list[SearchHit] = []
        en_conf: float | None = None
        zh_err: Exception | None = None
        en_err: Exception | None = None
        zh_timed_out = False
        en_timed_out = False

        use_threads = getattr(self.index_store, "_conn", None) is None
        if use_threads:
            zh_cancel = threading.Event()
            en_cancel = threading.Event()
            zh_future = _submit_with_context(
                _BILINGUAL_RECALL_POOL, _recall_one, query_text, zh_vec, zh_cancel
            )
            en_future = _submit_with_context(
                _BILINGUAL_RECALL_POOL, _recall_one, en_query, en_vec, en_cancel
            )
            zh_future.add_done_callback(_swallow_detached)
            en_future.add_done_callback(_swallow_detached)
            recall_deadline = time.monotonic() + BILINGUAL_RECALL_TIMEOUT_S
            try:
                zh_clean, zh_raw, zh_conf = zh_future.result(
                    timeout=_remaining_timeout(recall_deadline)
                )
            except (CacheMissInOfflineModeError, NonZeroTemperatureError):
                _cancel_event_and_future(zh_cancel, zh_future)
                _cancel_event_and_future(en_cancel, en_future)
                raise
            except FuturesTimeoutError:
                zh_timed_out = True
                _cancel_event_and_future(zh_cancel, zh_future)
                logger.warning(
                    "bilingual ZH recall branch timed out after %.2fs",
                    BILINGUAL_RECALL_TIMEOUT_S,
                )
            except Exception as exc:  # noqa: BLE001 - degrade to surviving branch
                zh_err = exc
                logger.warning("bilingual ZH recall branch failed: %s", exc)
            try:
                en_clean, en_raw, en_conf = en_future.result(
                    timeout=_remaining_timeout(recall_deadline)
                )
            except (CacheMissInOfflineModeError, NonZeroTemperatureError):
                _cancel_event_and_future(en_cancel, en_future)
                raise
            except FuturesTimeoutError:
                en_timed_out = True
                _cancel_event_and_future(en_cancel, en_future)
                logger.warning(
                    "bilingual EN recall branch timed out after %.2fs",
                    BILINGUAL_RECALL_TIMEOUT_S,
                )
            except Exception as exc:  # noqa: BLE001 - degrade to surviving branch
                en_err = exc
                logger.warning("bilingual EN recall branch failed: %s", exc)
        else:
            try:
                zh_clean, zh_raw, zh_conf = _recall_one(query_text, zh_vec, cancel_event)
            except (CacheMissInOfflineModeError, NonZeroTemperatureError):
                raise
            except Exception as exc:  # noqa: BLE001 - degrade to surviving branch
                zh_err = exc
                logger.warning("bilingual ZH recall branch failed: %s", exc)
            try:
                en_clean, en_raw, en_conf = _recall_one(en_query, en_vec, cancel_event)
            except (CacheMissInOfflineModeError, NonZeroTemperatureError):
                raise
            except Exception as exc:  # noqa: BLE001 - degrade to surviving branch
                en_err = exc
                logger.warning("bilingual EN recall branch failed: %s", exc)

        if (
            (zh_err is not None or en_err is not None)
            and not zh_clean
            and not en_clean
            and not zh_raw
            and not en_raw
        ):
            raise zh_err or en_err  # type: ignore[misc]
        if (
            (zh_timed_out or en_timed_out)
            and not zh_clean
            and not en_clean
            and not zh_raw
            and not en_raw
        ):
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="timeout",
                bilingual_en_query=en_query,
            )

        if not zh_clean and not en_clean:
            zh_hits = zh_raw[: cfg.recall_k]
            en_hits = en_raw[: cfg.recall_k]
        else:
            zh_hits = zh_clean
            en_hits = en_clean

        trgm_hint_hits = self._recall_trgm_grade_hints(
            query_text,
            retrieval_filter=retrieval_filter,
            cfg=cfg,
            aliases=aliases,
            canonical_grade=canonical_grade,
        )
        is_unified = self._supports_unified_rerank()
        if is_unified:
            confs = [zh_conf, en_conf]
            merged = merge_cross_lingual_hits(
                [zh_hits, en_hits],
                secondary_weight=cfg.cross_lingual_secondary_weight,
                pre_rerank_doc_cap=cfg.pre_rerank_doc_cap,
                min_branch_score_floor=cfg.cross_lingual_min_branch_confidence,
                branch_confidences=confs if any(c is not None for c in confs) else None,
                limit=cfg.pre_rerank_limit,
            )
            if trgm_hint_hits:
                merged = self._merge_trgm_hint_hits(
                    merged,
                    trgm_hint_hits,
                    limit=cfg.pre_rerank_limit,
                )
        else:
            merged = self._rrf_merge_hits(
                zh_hits,
                en_hits,
                rrf_k=cfg.rrf_k,
                limit=max(cfg.recall_k, 24),
            )
            if trgm_hint_hits:
                merged = self._merge_trgm_hint_hits(
                    merged,
                    trgm_hint_hits,
                    limit=max(cfg.recall_k, 24),
                )
        bi_tax_mode: str | None = None
        if taxonomy_terms and not (cancel_event is not None and cancel_event.is_set()):
            merged = self._taxonomy_weak_expand_hits(
                query_text,
                taxonomy_terms,
                merged,
                retrieval_filter=retrieval_filter,
                cfg=cfg,
                aliases=aliases,
                cancel_event=cancel_event,
            )
            bi_tax_mode = "taxonomy_analogy"
        if not merged:
            return self._annotate_taxonomy_result(
                LiteratureSearchResult(
                    items=[],
                    abstained=True,
                    abstention_reason="no_evidence",
                    bilingual_en_query=en_query,
                ),
                fallback_mode=bi_tax_mode,
                suggestions=list(taxonomy_suggestions) if bi_tax_mode else [],
            )
        if not cfg.use_rerank:
            deduped_merged = [
                h for h, _s in _dedup_child_chunks_by_block_id([(h, h.score) for h in merged])
            ]
            items = [_evidence(hit) for hit in deduped_merged[: cfg.top_k]]
            if cfg.enable_adjacent_context and (self.conn is not None or self.database_url):
                items = _expand_adjacent_context(
                    items,
                    conn=self.conn,
                    database_url=self.database_url,
                    scope_tag=retrieval_filter.caller_scope_filter,
                )
            return self._annotate_taxonomy_result(
                LiteratureSearchResult(
                    items=items,
                    abstained=False,
                    abstention_reason=None,
                    bilingual_en_query=en_query,
                ),
                fallback_mode=bi_tax_mode,
                suggestions=list(taxonomy_suggestions) if bi_tax_mode else [],
            )
        if self.rerank_fn is None:
            raise RuntimeError(_RERANK_REQUIRED)
        _emit_stage(on_stage, "reranking", {"candidates": len(merged)})

        if is_unified:
            # Single unified cross-lingual rerank call across the mixed ZH/EN Top-50 pool.
            ranked = rerank_hits(
                query_text,
                merged,
                rerank_fn=self.rerank_fn,
                top_k=len(merged),
            )
            ranked = self._maybe_crag_rescue(
                query_text,
                merged,
                ranked,
                retrieval_filter=retrieval_filter,
                cfg=cfg,
                aliases=aliases,
                plan=None,
                en_query=en_query,
                on_stage=on_stage,
            )
            bi_unified_final = self._finalize_ranked(
                ranked,
                cfg=cfg,
                canonical_grade=canonical_grade,
                en_query=en_query,
                caller_scope_filter=retrieval_filter.caller_scope_filter,
            )
            return self._annotate_taxonomy_result(
                bi_unified_final,
                fallback_mode=bi_tax_mode,
                suggestions=list(taxonomy_suggestions) if bi_tax_mode else [],
            )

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
            bucket_cancel: threading.Event | None = None,
        ) -> list[tuple[int, SearchHit, float]]:
            if not indexed:
                return []
            if (bucket_cancel is not None and bucket_cancel.is_set()) or (
                cancel_event is not None and cancel_event.is_set()
            ):
                return []
            bucket_hits = [hit for _idx, hit in indexed]
            idx_by_chunk = {hit.chunk_id: idx for idx, hit in indexed}
            base_rerank_fn = self.rerank_fn
            rerank_callable: Any = base_rerank_fn
            if bucket_cancel is not None and _callable_accepts_kwarg(
                base_rerank_fn, "cancel_event"
            ):
                def _cancellable_rerank(
                    q: str,
                    docs: Sequence[str],
                    top_k: int,
                ) -> Any:
                    return base_rerank_fn(  # type: ignore[misc]
                        q, docs, top_k, cancel_event=bucket_cancel
                    )

                rerank_callable = _cancellable_rerank
            scored = rerank_hits(
                q_text,
                bucket_hits,
                rerank_fn=rerank_callable,  # type: ignore[arg-type]
                top_k=len(bucket_hits),
            )
            return [
                (idx_by_chunk[hit.chunk_id], hit, score)
                for hit, score in scored
                if hit.chunk_id in idx_by_chunk
            ]

        if zh_indexed and en_indexed:
            zh_rerank_cancel = threading.Event()
            en_rerank_cancel = threading.Event()
            zh_rerank_future = _submit_with_context(
                _BILINGUAL_RERANK_POOL,
                _rerank_bucket,
                query_text,
                zh_indexed,
                zh_rerank_cancel,
            )
            en_rerank_future = _submit_with_context(
                _BILINGUAL_RERANK_POOL,
                _rerank_bucket,
                en_query,
                en_indexed,
                en_rerank_cancel,
            )
            zh_rerank_future.add_done_callback(_swallow_detached)
            en_rerank_future.add_done_callback(_swallow_detached)
            zh_scored: list[tuple[int, SearchHit, float]] = []
            en_scored: list[tuple[int, SearchHit, float]] = []
            zh_rerank_err: Exception | None = None
            en_rerank_err: Exception | None = None
            zh_rerank_timed_out = False
            en_rerank_timed_out = False
            rerank_deadline = time.monotonic() + BILINGUAL_RERANK_TIMEOUT_S
            try:
                zh_scored = zh_rerank_future.result(
                    timeout=_remaining_timeout(rerank_deadline)
                )
            except (CacheMissInOfflineModeError, NonZeroTemperatureError):
                _cancel_event_and_future(zh_rerank_cancel, zh_rerank_future)
                _cancel_event_and_future(en_rerank_cancel, en_rerank_future)
                raise
            except FuturesTimeoutError:
                zh_rerank_timed_out = True
                _cancel_event_and_future(zh_rerank_cancel, zh_rerank_future)
                logger.warning(
                    "bilingual ZH rerank bucket timed out after %.2fs",
                    BILINGUAL_RERANK_TIMEOUT_S,
                )
            except Exception as exc:  # noqa: BLE001 - degrade to surviving rerank bucket
                zh_rerank_err = exc
                logger.warning("bilingual ZH rerank bucket failed: %s", exc)
            try:
                en_scored = en_rerank_future.result(
                    timeout=_remaining_timeout(rerank_deadline)
                )
            except (CacheMissInOfflineModeError, NonZeroTemperatureError):
                _cancel_event_and_future(en_rerank_cancel, en_rerank_future)
                raise
            except FuturesTimeoutError:
                en_rerank_timed_out = True
                _cancel_event_and_future(en_rerank_cancel, en_rerank_future)
                logger.warning(
                    "bilingual EN rerank bucket timed out after %.2fs",
                    BILINGUAL_RERANK_TIMEOUT_S,
                )
            except Exception as exc:  # noqa: BLE001 - degrade to surviving rerank bucket
                en_rerank_err = exc
                logger.warning("bilingual EN rerank bucket failed: %s", exc)
            if zh_rerank_err is not None and en_rerank_err is not None:
                raise zh_rerank_err
            if (
                (zh_rerank_timed_out or en_rerank_timed_out)
                and not zh_scored
                and not en_scored
            ):
                return LiteratureSearchResult(
                    items=[],
                    abstained=True,
                    abstention_reason="timeout",
                    bilingual_en_query=en_query,
                )
            combined_scored = zh_scored + en_scored
        elif zh_indexed:
            combined_scored = _rerank_bucket(query_text, zh_indexed, cancel_event)
        else:
            combined_scored = _rerank_bucket(en_query, en_indexed, cancel_event)

        if not combined_scored:
            return self._annotate_taxonomy_result(
                LiteratureSearchResult(
                    items=[],
                    abstained=True,
                    abstention_reason="no_evidence",
                    bilingual_en_query=en_query,
                ),
                fallback_mode=bi_tax_mode,
                suggestions=list(taxonomy_suggestions) if bi_tax_mode else [],
            )
        combined_scored.sort(key=lambda item: (-item[2], item[0]))
        ranked: list[tuple[SearchHit, float]] = _dedup_child_chunks_by_block_id(
            [(hit, score) for _idx, hit, score in combined_scored]
        )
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
            return self._annotate_taxonomy_result(
                LiteratureSearchResult(
                    items=[],
                    abstained=True,
                    abstention_reason="low_relevance",
                    bilingual_en_query=en_query,
                ),
                fallback_mode=bi_tax_mode,
                suggestions=list(taxonomy_suggestions) if bi_tax_mode else [],
            )
        return self._annotate_taxonomy_result(
            LiteratureSearchResult(
                items=[_evidence(hit, rerank_score=score) for hit, score in ranked],
                abstained=False,
                abstention_reason=None,
                bilingual_en_query=en_query,
            ),
            fallback_mode=bi_tax_mode,
            suggestions=list(taxonomy_suggestions) if bi_tax_mode else [],
        )

    def _taxonomy_weak_expand_hits(
        self,
        query_text: str,
        taxonomy_terms: Sequence[str],
        base_hits: list[SearchHit],
        *,
        retrieval_filter: RetrievalFilter,
        cfg: RetrievalConfig,
        aliases: Mapping[str, Any] | None,
        cancel_event: threading.Event | None = None,
    ) -> list[SearchHit]:
        """Weak dense/BM25 taxonomy expansion with ``use_exact=False`` (zero exact-token pollution)."""

        if not taxonomy_terms or (cancel_event is not None and cancel_event.is_set()):
            return base_hits
        expanded_query = f"{query_text} {' '.join(taxonomy_terms)}"
        weak_cfg = replace(cfg, use_exact=False)
        expanded_vector = (
            self._embed_query(expanded_query, cancel_event=cancel_event)
            if weak_cfg.use_dense
            else None
        )
        weak_hits = self._search(
            expanded_query,
            retrieval_filter,
            weak_cfg,
            aliases,
            query_vector=expanded_vector,
            cancel_event=cancel_event,
        )
        if not weak_hits:
            return base_hits
        limit = max(cfg.recall_k, cfg.pre_rerank_limit)
        merged = list(base_hits)
        seen_ids = {hit.chunk_id for hit in merged}
        for hit in weak_hits:
            if hit.chunk_id in seen_ids:
                continue
            seen_ids.add(hit.chunk_id)
            merged.append(hit)
            if len(merged) >= limit:
                break
        return merged

    def _annotate_taxonomy_result(
        self,
        result: LiteratureSearchResult,
        *,
        fallback_mode: str | None,
        suggestions: list[dict[str, Any]],
    ) -> LiteratureSearchResult:
        if not fallback_mode and not suggestions:
            return result
        return replace(
            result,
            fallback_mode=fallback_mode,
            analogy_suggestions=list(suggestions),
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
        allow_taxonomy_analogy: bool = False,
        on_stage: StageCallback | None = None,
        emit_retrieving: bool = True,
        precomputed_vector: Sequence[float] | None = None,
        precomputed_en_query: str | None = None,
        precomputed_en_vector: Sequence[float] | None = None,
        bilingual_already_attempted: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> LiteratureSearchResult:
        if cancel_event is not None and cancel_event.is_set():
            return LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="cancelled",
            )
        cfg = config if config is not None else (self.config or RetrievalConfig())
        if emit_retrieving:
            _emit_stage(on_stage, "retrieving", {"mode": "B", "trigger_reasons": []})
        taxonomy_terms: tuple[str, ...] = ()
        taxonomy_suggestions: list[dict[str, Any]] = []
        taxonomy_fallback_mode: str | None = None
        if allow_taxonomy_analogy:
            taxonomy_terms = expand_taxonomy_terms(query_text)
            taxonomy_suggestions = resolve_taxonomy_analogies(query_text)
        aliases = self._resolve_aliases(alias_registry, scope_tag=caller_scope_filter)
        kinds = ("parsed_chunk", "property_card") if cfg.include_property_cards else ("parsed_chunk",)
        retrieval_filter = RetrievalFilter(
            is_searchable=True,
            caller_scope_filter=caller_scope_filter,
            chunk_kinds=kinds,
            polymer_family=polymer_family,
            doc_type=doc_type,
            canonical_grade=canonical_grade,
        )
        if cfg.enable_bilingual_retrieval and self.query_planner is not None:
            plan = self._resolve_plan(query_text)
            if plan is not None:
                return self._search_planned_literature(
                    query_text,
                    plan,
                    retrieval_filter=retrieval_filter,
                    cfg=cfg,
                    aliases=aliases,
                    canonical_grade=canonical_grade,
                    on_stage=on_stage,
                    precomputed_vector=precomputed_vector,
                    taxonomy_terms=taxonomy_terms,
                    taxonomy_suggestions=taxonomy_suggestions,
                    cancel_event=cancel_event,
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
                    taxonomy_terms=taxonomy_terms,
                    taxonomy_suggestions=taxonomy_suggestions,
                    cancel_event=cancel_event,
                )
        if cfg.use_dense:
            query_vector = (
                precomputed_vector
                if precomputed_vector is not None
                else self._embed_query(query_text, cancel_event=cancel_event)
            )
        else:
            query_vector = None
        hits = self._search(
            query_text,
            retrieval_filter,
            cfg,
            aliases,
            query_vector=query_vector,
            cancel_event=cancel_event,
        )
        if allow_taxonomy_analogy and taxonomy_terms and not (
            cancel_event is not None and cancel_event.is_set()
        ):
            hits = self._taxonomy_weak_expand_hits(
                query_text,
                taxonomy_terms,
                hits,
                retrieval_filter=retrieval_filter,
                cfg=cfg,
                aliases=aliases,
                cancel_event=cancel_event,
            )
            taxonomy_fallback_mode = "taxonomy_analogy"
        trgm_hint_hits = self._recall_trgm_grade_hints(
            query_text,
            retrieval_filter=retrieval_filter,
            cfg=cfg,
            aliases=aliases,
            canonical_grade=canonical_grade,
        )
        if trgm_hint_hits:
            hits = self._merge_trgm_hint_hits(hits, trgm_hint_hits, limit=max(cfg.recall_k, cfg.pre_rerank_limit))
        if not hits:
            return self._annotate_taxonomy_result(
                LiteratureSearchResult(
                    items=[],
                    abstained=True,
                    abstention_reason="no_evidence",
                ),
                fallback_mode=taxonomy_fallback_mode,
                suggestions=taxonomy_suggestions,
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
            return self._annotate_taxonomy_result(
                LiteratureSearchResult(
                    items=[],
                    abstained=True,
                    abstention_reason="no_evidence",
                ),
                fallback_mode=taxonomy_fallback_mode,
                suggestions=taxonomy_suggestions,
            )
        if not cfg.use_rerank:
            deduped_hits = [
                h for h, _s in _dedup_child_chunks_by_block_id([(h, h.score) for h in hits])
            ]
            items = [_evidence(hit) for hit in deduped_hits[: cfg.top_k]]
            if cfg.enable_adjacent_context and (self.conn is not None or self.database_url):
                items = _expand_adjacent_context(
                    items,
                    conn=self.conn,
                    database_url=self.database_url,
                    scope_tag=caller_scope_filter,
                )
            return self._annotate_taxonomy_result(
                LiteratureSearchResult(
                    items=items,
                    abstained=False,
                    abstention_reason=None,
                ),
                fallback_mode=taxonomy_fallback_mode,
                suggestions=taxonomy_suggestions,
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
        if diversity_active or self._supports_unified_rerank() or cfg.enforce_per_item_floor:
            ranked = rerank_hits(query_text, hits, rerank_fn=self.rerank_fn, top_k=len(hits))
        else:
            ranked = rerank_hits(query_text, hits, rerank_fn=self.rerank_fn, top_k=cfg.top_k)
        if not ranked:
            return self._annotate_taxonomy_result(
                LiteratureSearchResult(
                    items=[],
                    abstained=True,
                    abstention_reason="no_evidence",
                ),
                fallback_mode=taxonomy_fallback_mode,
                suggestions=taxonomy_suggestions,
            )
        ranked = self._maybe_crag_rescue(
            query_text,
            hits,
            ranked,
            retrieval_filter=retrieval_filter,
            cfg=cfg,
            aliases=aliases,
            plan=None,
            en_query=None,
            on_stage=on_stage,
        )
        final_res = self._finalize_ranked(
            ranked,
            cfg=cfg,
            canonical_grade=canonical_grade,
            en_query=None,
            caller_scope_filter=caller_scope_filter,
        )
        return self._annotate_taxonomy_result(
            final_res,
            fallback_mode=taxonomy_fallback_mode,
            suggestions=taxonomy_suggestions,
        )

    def _resolve_nl_trgm_grade_hints(
        self,
        query_text: str,
        *,
        caller_scope_filter: str,
        canonical_grade: str | None = None,
    ) -> tuple[str, ...]:
        """Resolve typo/OCR commercial grades via scoped ``pg_trgm`` without mutating ``query_text``."""

        if canonical_grade is not None:
            return ()
        if self.conn is None and not self.database_url:
            return ()
        resolved = resolve_natural_language_grades(
            query_text,
            conn=self.conn,
            database_url=self.database_url,
            scope_tag=caller_scope_filter,
            limit=3,
            min_similarity=0.45,
        )
        grades: list[str] = []
        seen: set[str] = set()
        for row in resolved:
            canonical = str(row.get("canonical_grade") or "").strip()
            if not canonical:
                continue
            key = canonical.casefold()
            if key in seen:
                continue
            seen.add(key)
            grades.append(canonical)
        return tuple(grades)

    def _recall_trgm_grade_hints(
        self,
        query_text: str,
        *,
        retrieval_filter: RetrievalFilter,
        cfg: RetrievalConfig,
        aliases: Mapping[str, Any] | None,
        canonical_grade: str | None,
    ) -> list[SearchHit]:
        """Fetch additive lexical/exact recall clues for safely resolved ``pg_trgm`` grades."""

        if not (cfg.use_exact or cfg.use_bm25):
            return []
        hints = self._resolve_nl_trgm_grade_hints(
            query_text,
            caller_scope_filter=retrieval_filter.caller_scope_filter,
            canonical_grade=canonical_grade,
        )
        if not hints:
            return []
        hint_cfg = replace(cfg, use_dense=False)
        out: list[SearchHit] = []
        seen_ids: set[str] = set()
        for grade in hints:
            try:
                found = self._search(
                    grade,
                    retrieval_filter,
                    hint_cfg,
                    aliases,
                    top_k=min(10, max(cfg.recall_k, 5)),
                    query_vector=None,
                )
            except (CacheMissInOfflineModeError, NonZeroTemperatureError):
                raise
            except Exception as exc:  # noqa: BLE001 - trgm recall clue must never break retrieval
                logger.debug("trgm hint recall skipped for %r: %s", grade, exc)
                continue
            for hit in found:
                if cfg.filter_literature_noise and is_literature_noise_hit(hit):
                    continue
                if hit.chunk_id in seen_ids:
                    continue
                seen_ids.add(hit.chunk_id)
                out.append(hit)
        return out

    @staticmethod
    def _merge_trgm_hint_hits(
        primary_hits: list[SearchHit],
        hint_hits: list[SearchHit],
        *,
        limit: int,
    ) -> list[SearchHit]:
        """Append unique ``pg_trgm`` grade-hint hits at strictly lower priority.

        Never adds raw score bonuses onto ``primary_hits`` and never mixes raw
        BM25/exact scores with RRF or DBSF scores, so primary Rank-1..K order
        is always preserved (including when ``use_rerank=False``). When
        ``primary_hits`` already fills ``limit``, at most a small tail quota
        (``min(3, max(1, limit // 5))``) is yielded so unique canonical-grade
        candidates can still reach the reranker.
        """

        if limit <= 0:
            return []
        if not hint_hits:
            return primary_hits[:limit]
        if not primary_hits:
            return hint_hits[:limit]

        primary_ids = {h.chunk_id for h in primary_hits}
        unique_hints: list[SearchHit] = []
        seen_hints: set[str] = set()
        for h in hint_hits:
            if h.chunk_id in primary_ids or h.chunk_id in seen_hints:
                continue
            seen_hints.add(h.chunk_id)
            unique_hints.append(h)

        if not unique_hints:
            return primary_hits[:limit]

        # Keep primary ordering completely intact; reserve at most a small tail quota if full.
        max_tail_hints = min(len(unique_hints), min(3, max(1, limit // 5)))
        kept_primary = primary_hits[:limit]
        avail = limit - len(kept_primary)
        if avail > 0:
            to_append = unique_hints[:avail]
        else:
            reserve = min(max_tail_hints, max(0, len(kept_primary) - 1))
            if reserve <= 0:
                return kept_primary
            kept_primary = kept_primary[: limit - reserve]
            to_append = unique_hints[:reserve]

        min_primary_score = min(float(h.score) for h in kept_primary)
        tail_hits = [
            replace(h, score=min_primary_score - 1e-4 * (idx + 1))
            for idx, h in enumerate(to_append)
        ]
        return kept_primary + tail_hits

    def _resolve_aliases(
        self,
        alias_registry: Mapping[str, Any] | None,
        *,
        scope_tag: str | None = None,
    ) -> Mapping[str, Any] | None:
        if alias_registry is not None:
            return alias_registry
        cache_key = scope_tag if scope_tag is not None else "public"
        if self.conn is not None:
            return self._call_load_aliases(self.conn, scope_tag=cache_key)
        if not self.database_url:
            return None
        if self.alias_cache_ttl_s <= 0:
            return self._load_aliases_from_database(scope_tag=cache_key)
        now = time.monotonic()
        with self._alias_lock:
            if not isinstance(self._alias_cache, dict):
                self._alias_cache = {}
            cached = self._alias_cache.get(cache_key)
            if cached is not None and now < cached[0]:
                # Refresh LRU recency order.
                self._alias_cache.pop(cache_key, None)
                self._alias_cache[cache_key] = cached
                return cached[1]
        loaded = self._load_aliases_from_database(scope_tag=cache_key)
        expires_at = time.monotonic() + self.alias_cache_ttl_s
        with self._alias_lock:
            if not isinstance(self._alias_cache, dict):
                self._alias_cache = {}
            cached = self._alias_cache.get(cache_key)
            now = time.monotonic()
            if cached is not None and now < cached[0]:
                self._alias_cache.pop(cache_key, None)
                self._alias_cache[cache_key] = cached
                return cached[1]
            self._alias_cache.pop(cache_key, None)
            max_entries = max(1, int(self.alias_cache_max_entries))
            if len(self._alias_cache) >= max_entries:
                expired_keys = [
                    k for k, (exp, _val) in self._alias_cache.items() if now >= exp
                ]
                for k in expired_keys:
                    self._alias_cache.pop(k, None)
                while len(self._alias_cache) >= max_entries:
                    oldest_key = next(iter(self._alias_cache))
                    self._alias_cache.pop(oldest_key, None)
            self._alias_cache[cache_key] = (expires_at, loaded)
            return loaded

    def _call_load_aliases(
        self,
        conn: Any,
        *,
        scope_tag: str | None = None,
    ) -> dict[str, list[str]]:
        fn = load_approved_alias_registry
        if scope_tag is not None:
            try:
                sig = inspect.signature(fn)
                params = sig.parameters
                if "scope_tag" in params or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                ):
                    return fn(conn, scope_tag=scope_tag)
            except (TypeError, ValueError):
                pass
        return fn(conn)

    def _load_aliases_from_database(
        self,
        *,
        scope_tag: str | None = None,
    ) -> dict[str, list[str]]:
        with connect(self.database_url) as conn:
            return self._call_load_aliases(conn, scope_tag=scope_tag)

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
        cancel_event: threading.Event | None = None,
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
            if cancel_event is not None and cancel_event.is_set():
                return clean[: cfg.recall_k] if clean else (page[: cfg.recall_k] if allow_unfiltered_fallback else [])
            wider = self._search(
                query_text,
                retrieval_filter,
                cfg,
                alias_registry,
                top_k=fetch_k,
                query_vector=query_vector,
                cancel_event=cancel_event,
            )
            if wider:
                page = wider
                clean = [hit for hit in page if not is_literature_noise_hit(hit)]
        if clean:
            return clean[: cfg.recall_k]
        if allow_unfiltered_fallback:
            return page[: cfg.recall_k]
        return []

    def _embed_query(
        self,
        query_text: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> Sequence[float]:
        if cancel_event is not None and _callable_accepts_kwarg(self.embed_fn, "cancel_event"):
            vectors = self.embed_fn([query_text], cancel_event=cancel_event)  # type: ignore[call-arg]
        else:
            vectors = self.embed_fn([query_text])
        if isinstance(vectors, str) or not vectors:
            raise RuntimeError("embed_fn returned no vector")
        return vectors[0]

    def _embed_batch(
        self,
        texts: Sequence[str],
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Sequence[float]]:
        unique_texts = [text for text in dict.fromkeys(texts) if text]
        if not unique_texts:
            return {}
        if cancel_event is not None and _callable_accepts_kwarg(self.embed_fn, "cancel_event"):
            raw_vectors = self.embed_fn(unique_texts, cancel_event=cancel_event)  # type: ignore[call-arg]
        else:
            raw_vectors = self.embed_fn(unique_texts)
        if isinstance(raw_vectors, str):
            return {
                text: self._embed_query(text, cancel_event=cancel_event)
                for text in unique_texts
            }
        vectors = list(raw_vectors)
        if len(vectors) == len(unique_texts):
            return dict(zip(unique_texts, vectors, strict=True))
        return {
            text: self._embed_query(text, cancel_event=cancel_event)
            for text in unique_texts
        }

    def _search(
        self,
        query_text: str,
        retrieval_filter: RetrievalFilter,
        cfg: RetrievalConfig,
        alias_registry: Mapping[str, Any] | None,
        top_k: int | None = None,
        query_vector: Sequence[float] | None = None,
        soft_families: Sequence[str] = (),
        out_confidence: list[float | None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[SearchHit]:
        if cancel_event is not None and cancel_event.is_set():
            return []
        vector = None
        if cfg.use_dense:
            vector = (
                query_vector
                if query_vector is not None
                else self._embed_query(query_text, cancel_event=cancel_event)
            )
        eff_top_k = cfg.recall_k if top_k is None else top_k
        channel_fn = getattr(self.index_store, "channel_search", None)
        if (
            callable(channel_fn)
            and cfg.experiment_id not in ("E0", "E1")
        ):
            extra_kwargs: dict[str, Any] = {}
            if cfg.filter_literature_noise and hasattr(self.index_store, "is_v2_schema"):
                ensure_ready = getattr(self.index_store, "ensure_ready", None)
                if (
                    callable(ensure_ready)
                    and not bool(getattr(self.index_store, "is_v2_schema", False))
                    and not bool(getattr(self.index_store, "_ready", False))
                ):
                    ensure_ready()
            if bool(getattr(self.index_store, "is_v2_schema", False)):
                extra_kwargs["exclude_noise"] = cfg.filter_literature_noise
            if cancel_event is not None and _callable_accepts_kwarg(channel_fn, "cancel_event"):
                extra_kwargs["cancel_event"] = cancel_event
            ch_results = channel_fn(
                query_text,
                query_vector=vector,
                retrieval_filter=retrieval_filter,
                dense_limit=max(40, cfg.pre_rerank_limit, eff_top_k),
                bm25_limit=max(40, cfg.pre_rerank_limit, eff_top_k),
                exact_limit=20,
                use_dense=cfg.use_dense,
                use_bm25=cfg.use_bm25,
                use_exact=cfg.use_exact,
                alias_registry=alias_registry,
                **extra_kwargs,
            )
            if out_confidence is not None:
                out_confidence.append(_raw_branch_peak_confidence(ch_results))
            return fuse_channel_hits(
                ch_results,
                weights=_channel_weights(query_text),
                rrf_k=25,
                dbsf_min_hits=8,
                soft_families=soft_families,
                soft_family_boost=cfg.soft_family_boost,
                limit=eff_top_k,
            )
        hybrid_kwargs: dict[str, Any] = {
            "query_vector": vector,
            "retrieval_filter": retrieval_filter,
            "top_k": eff_top_k,
            "use_dense": cfg.use_dense,
            "use_bm25": cfg.use_bm25,
            "use_exact": cfg.use_exact,
            "rrf_k": cfg.rrf_k,
            "alias_registry": alias_registry,
        }
        if cancel_event is not None and _callable_accepts_kwarg(
            self.index_store.hybrid_search, "cancel_event"
        ):
            hybrid_kwargs["cancel_event"] = cancel_event
        return list(
            self.index_store.hybrid_search(
                query_text,
                **hybrid_kwargs,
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
        allow_taxonomy_analogy: bool = False,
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
            allow_taxonomy_analogy=allow_taxonomy_analogy,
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
                fallback_mode=literature.fallback_mode,
                analogy_suggestions=literature.analogy_suggestions,
            )
        return _response(
            query=query_text,
            route=decision,
            config=config,
            mechanism=literature.items,
            bilingual_en_query=literature.bilingual_en_query,
            fallback_mode=literature.fallback_mode,
            analogy_suggestions=literature.analogy_suggestions,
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
        include_conflicts: bool = False,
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
                if include_conflicts:
                    parsed = parsed.model_copy(update={"include_conflicts": True})
            else:
                updates: dict[str, Any] = {
                    "caller_scope_filter": caller_scope_filter,
                    "allow_cross_doc_join": allow_cross_doc_join,
                    "min_trust_level": min_trust_level,
                }
                if include_conflicts:
                    updates["include_conflicts"] = True
                if structured_query.caller_scope_filter != caller_scope_filter:
                    updates["extra_scope_filters"] = None
                parsed = structured_query.model_copy(update=updates)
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
        gate_kwargs: dict[str, Any] = {
            "conn": self.conn,
            "database_url": self.database_url,
        }
        if _callable_accepts_kwarg(execute_pg_gate, "raw_query"):
            gate_kwargs["raw_query"] = query_text
        gated = execute_pg_gate(parsed, **gate_kwargs)
        if gated.abstained:
            return _response(
                query=query_text,
                route=decision,
                config=config,
                abstained=True,
                reason="empty_intersection",
                gated=gated,
                fallback_mode=getattr(gated, "fallback_mode", None),
                analogy_suggestions=list(getattr(gated, "analogy_suggestions", None) or []),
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
        include_conflicts: bool = False,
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
            include_conflicts=include_conflicts,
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
    fallback_mode: str | None = None,
    analogy_suggestions: list[dict[str, Any]] | None = None,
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
        fallback_mode=fallback_mode,
        analogy_suggestions=list(analogy_suggestions or []),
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
    "fuse_channel_hits",
    "is_literature_noise_hit",
    "merge_cross_lingual_hits",
    "select_diverse_ranked_hits",
]
