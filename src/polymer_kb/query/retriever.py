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
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Literal

from polymer_kb.db.connection import connect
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


_MODE_C_SPECULATIVE_POOL = ThreadPoolExecutor(
    max_workers=4,
    thread_name_prefix="polymer-kb-modec",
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


def _extract_mechanism_subquery_parts(query_text: str) -> tuple[str, str]:
    """Return ``(with_family_carryover, raw_clause_without_carryover)``."""

    raw = query_text.strip()
    if not raw:
        return raw, raw
    match = _MECH_CLAUSE_SPLIT_RE.search(raw)
    if match is None:
        return raw, raw
    prefix = raw[: match.start()].strip(" ，,；;。？?!")
    mech_raw = _LEADING_EN_EXPLAIN_RE.sub("", raw[match.end() :].strip()).strip()
    if mech_raw.endswith(".") and not _TRAILING_ABBREV_RE.search(mech_raw):
        mech_raw = re.sub(r"\.+$", "", mech_raw).rstrip()
    if not prefix or not mech_raw:
        return raw, raw
    if _PREFIX_MECH_RE.search(prefix) and not _PREFIX_FILTER_CUE_RE.search(prefix):
        return raw, raw
    if len(_TRIVIAL_MECH_TOKENS_RE.sub("", mech_raw)) < 4:
        return raw, raw
    with_family = mech_raw
    if not _MATERIAL_MENTION_RE.search(mech_raw):
        family = infer_polymer_family(prefix)
        if family != "MULTI":
            with_family = f"{family} {mech_raw}"
    return with_family, mech_raw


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
            batch_targets = candidates[:2] if (mech_cfg.use_dense and len(candidates) >= 2) else []
            pre_vecs = self._embed_batch(batch_targets) if batch_targets else {}
            result = LiteratureSearchResult(
                items=[],
                abstained=True,
                abstention_reason="no_evidence",
            )
            matched_candidate = mech_with_family
            for candidate in candidates:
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
    ) -> list[SearchHit]:
        """Drop literature noise, over-fetching only when the first page is full.

        The first ``hybrid_search`` always uses ``recall_k``. A second call
        with ``max(recall_k, 40)`` runs only when that page is saturated and
        too few substantive hits remain. An empty clean list falls back to
        the unfiltered page so a tiny synthetic fixture does not abstain.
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
        return page[: cfg.recall_k]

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
            )
        return _response(
            query=query_text,
            route=decision,
            config=config,
            mechanism=literature.items,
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
