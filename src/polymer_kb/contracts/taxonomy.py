"""Compact additive/filler/stabilizer/nucleator taxonomy DAG (zero internal deps).

Deliberately excludes polymer matrix resin families (owned by
``polymer_kb.domain.families``). Provides a 3-tier controlled hierarchy:
``commercial_or_specific -> chemical_subfamily -> functional_class``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

TaxonomyTier = Literal[
    "commercial_or_specific",
    "chemical_subfamily",
    "functional_class",
]


@dataclass(frozen=True, slots=True)
class TaxonomyNode:
    """One node in the controlled polymer-additive taxonomy DAG."""

    node_id: str
    canonical_name: str
    tier: TaxonomyTier
    parents: tuple[str, ...] = ()
    aliases: tuple[str, ...] = ()
    description: str = ""


TAXONOMY_NODES: tuple[TaxonomyNode, ...] = (
    # --- Tier 1: Functional classes (10) ---
    TaxonomyNode(
        node_id="fn_hffr",
        canonical_name="无卤阻燃剂",
        tier="functional_class",
        aliases=("halogen-free flame retardant", "HFFR", "无卤阻燃体系"),
        description="Halogen-free flame retardant systems.",
    ),
    TaxonomyNode(
        node_id="fn_hffr_phosphorus",
        canonical_name="无卤磷系阻燃剂",
        tier="functional_class",
        parents=("fn_hffr",),
        aliases=("halogen-free phosphorus flame retardant", "磷系无卤阻燃剂", "HFFR-P"),
        description="Halogen-free phosphorus-based flame retardants.",
    ),
    TaxonomyNode(
        node_id="fn_halogen_fr",
        canonical_name="卤系阻燃体系",
        tier="functional_class",
        aliases=("halogenated flame retardant", "brominated flame retardant system", "卤系阻燃剂", "溴系阻燃体系"),
        description="Halogenated flame retardant systems and synergists.",
    ),
    TaxonomyNode(
        node_id="fn_toughener_compatibilizer",
        canonical_name="增韧相容剂",
        tier="functional_class",
        aliases=("toughener", "compatibilizer", "impact modifier", "增韧剂", "相容剂"),
        description="Impact modifiers and reactive compatibilizers.",
    ),
    TaxonomyNode(
        node_id="fn_fiber_reinforcement",
        canonical_name="纤维增强填料",
        tier="functional_class",
        aliases=("fiber reinforcement", "fibrous filler", "增强纤维", "纤维填料"),
        description="Fibrous reinforcing fillers.",
    ),
    TaxonomyNode(
        node_id="fn_thermal_filler",
        canonical_name="绝缘导热填料",
        tier="functional_class",
        aliases=("thermally conductive insulating filler", "thermal filler", "导热填料", "绝缘导热填充剂"),
        description="Electrically insulating thermally conductive fillers.",
    ),
    TaxonomyNode(
        node_id="fn_mineral_filler",
        canonical_name="矿物/纳米填料",
        tier="functional_class",
        aliases=("mineral filler", "nanofiller", "无机矿物填料", "矿物填料", "纳米填料"),
        description="Mineral and layered/particulate nanofillers.",
    ),
    TaxonomyNode(
        node_id="fn_hindered_phenol",
        canonical_name="受阻酚主抗氧剂",
        tier="functional_class",
        aliases=("hindered phenol antioxidant", "primary antioxidant", "受阻酚抗氧剂", "主抗氧剂", "酚类抗氧剂"),
        description="Primary radical-scavenging hindered phenol antioxidants.",
    ),
    TaxonomyNode(
        node_id="fn_phosphite",
        canonical_name="亚磷酸酯辅抗氧剂",
        tier="functional_class",
        aliases=("phosphite antioxidant", "secondary antioxidant", "亚磷酸酯抗氧剂", "辅抗氧剂", "亚磷酸酯稳定剂"),
        description="Secondary hydroperoxide-decomposing phosphite antioxidants.",
    ),
    TaxonomyNode(
        node_id="fn_nucleating_agent",
        canonical_name="成核剂",
        tier="functional_class",
        aliases=("nucleating agent", "nucleator", "成核改性剂"),
        description="Crystallization nucleating and clarifying agents.",
    ),
    # --- Tier 2: Chemical subfamilies (8) ---
    TaxonomyNode(
        node_id="sub_alpi",
        canonical_name="AlPi (二乙基次磷酸铝/次磷酸铝盐)",
        tier="chemical_subfamily",
        parents=("fn_hffr_phosphorus",),
        aliases=(
            "AlPi",
            "DEPAL",
            "ADP",
            "二乙基次磷酸铝",
            "次磷酸铝盐",
            "次磷酸铝",
            "aluminum diethylphosphinate",
            "aluminium diethylphosphinate",
            "aluminum hypophosphite",
        ),
        description="Aluminum phosphinate/hypophosphite flame retardant salts.",
    ),
    TaxonomyNode(
        node_id="sub_organophosphorus",
        canonical_name="有机磷阻燃剂",
        tier="chemical_subfamily",
        parents=("fn_hffr_phosphorus",),
        aliases=("organophosphorus flame retardant", "OPFR", "有机磷系阻燃剂"),
        description="Organophosphorus reactive/additive flame retardants.",
    ),
    TaxonomyNode(
        node_id="sub_np_intumescent",
        canonical_name="氮磷协效/膨胀型阻燃剂",
        tier="chemical_subfamily",
        parents=("fn_hffr",),
        aliases=(
            "intumescent flame retardant",
            "IFR",
            "nitrogen-phosphorus flame retardant",
            "膨胀型阻燃剂",
            "氮磷协效阻燃剂",
            "氮系阻燃剂",
            "氮磷阻燃体系",
        ),
        description="Nitrogen-phosphorus synergistic and intumescent flame retardants.",
    ),
    TaxonomyNode(
        node_id="sub_phosphate_ester",
        canonical_name="磷酸酯阻燃剂",
        tier="chemical_subfamily",
        parents=("fn_hffr_phosphorus",),
        aliases=(
            "phosphate ester flame retardant",
            "aryl phosphate",
            "phosphoric ester",
            "磷酸酯类阻燃剂",
            "芳基磷酸酯",
            "磷酸酯",
        ),
        description="Oligomeric aryl phosphate ester flame retardants.",
    ),
    TaxonomyNode(
        node_id="sub_inorganic_hydroxide",
        canonical_name="无机氢氧化物阻燃剂",
        tier="chemical_subfamily",
        parents=("fn_hffr",),
        aliases=("inorganic hydroxide flame retardant", "metal hydroxide", "金属氢氧化物", "氢氧化物阻燃剂"),
        description="Endothermic mineral hydroxide flame retardants.",
    ),
    TaxonomyNode(
        node_id="sub_red_phosphorus_class",
        canonical_name="磷系阻燃剂",
        tier="chemical_subfamily",
        parents=("fn_hffr_phosphorus",),
        aliases=("phosphorus flame retardant", "elemental phosphorus flame retardant", "红磷系阻燃剂"),
        description="Elemental and encapsulated red phosphorus flame retardants.",
    ),
    TaxonomyNode(
        node_id="sub_bromine_antimony",
        canonical_name="溴锑协效助剂",
        tier="chemical_subfamily",
        parents=("fn_halogen_fr",),
        aliases=("antimony synergist", "bromine-antimony synergist", "溴锑协效剂", "阻燃协效剂"),
        description="Antimony-based synergists for halogenated flame retardant systems.",
    ),
    TaxonomyNode(
        node_id="sub_grafted_elastomer",
        canonical_name="马来酸酐/环氧基接枝弹性体",
        tier="chemical_subfamily",
        parents=("fn_toughener_compatibilizer",),
        aliases=(
            "MAH-grafted elastomer",
            "GMA-grafted elastomer",
            "maleic anhydride grafted elastomer",
            "接枝弹性体",
            "马来酸酐接枝弹性体",
            "环氧接枝增韧剂",
            "functionalized elastomer",
        ),
        description="Maleic-anhydride or glycidyl-methacrylate grafted elastomers.",
    ),
    # --- Tier 3: Commercial or specific substances (37) ---
    # Flame retardants: AlPi
    TaxonomyNode(
        node_id="spec_exolit_op1230",
        canonical_name="Exolit OP1230",
        tier="commercial_or_specific",
        parents=("sub_alpi",),
        aliases=("OP1230", "OP 1230", "Exolit OP 1230"),
    ),
    TaxonomyNode(
        node_id="spec_exolit_op1240",
        canonical_name="Exolit OP1240",
        tier="commercial_or_specific",
        parents=("sub_alpi",),
        aliases=("OP1240", "OP 1240", "Exolit OP 1240"),
    ),
    TaxonomyNode(
        node_id="spec_exolit_op1312",
        canonical_name="Exolit OP1312",
        tier="commercial_or_specific",
        parents=("sub_alpi",),
        aliases=("OP1312", "OP 1312", "Exolit OP 1312"),
    ),
    # Flame retardants: Organophosphorus
    TaxonomyNode(
        node_id="spec_dopo",
        canonical_name="DOPO",
        tier="commercial_or_specific",
        parents=("sub_organophosphorus",),
        aliases=("9,10-dihydro-9-oxa-10-phosphaphenanthrene-10-oxide", "DOPO阻燃剂", "磷菲"),
    ),
    TaxonomyNode(
        node_id="spec_dopo_deriv",
        canonical_name="DOPO衍生物",
        tier="commercial_or_specific",
        parents=("sub_organophosphorus",),
        aliases=("DOPO derivative", "DOPO derivatives", "DOPO-HQ", "DOPO-ITA", "改性DOPO"),
    ),
    # Flame retardants: N-P / Intumescent
    TaxonomyNode(
        node_id="spec_mca",
        canonical_name="MCA",
        tier="commercial_or_specific",
        parents=("sub_np_intumescent",),
        aliases=("三聚氰胺氰尿酸盐", "melamine cyanurate", "MC阻燃剂"),
    ),
    TaxonomyNode(
        node_id="spec_mpp",
        canonical_name="MPP",
        tier="commercial_or_specific",
        parents=("sub_np_intumescent",),
        aliases=("聚磷酸三聚氰胺", "三聚氰胺聚磷酸盐", "melamine polyphosphate"),
    ),
    TaxonomyNode(
        node_id="spec_app",
        canonical_name="APP",
        tier="commercial_or_specific",
        parents=("sub_np_intumescent",),
        aliases=("聚磷酸铵", "多聚磷酸铵", "ammonium polyphosphate"),
    ),
    # Flame retardants: Phosphate esters
    TaxonomyNode(
        node_id="spec_rdp",
        canonical_name="RDP",
        tier="commercial_or_specific",
        parents=("sub_phosphate_ester",),
        aliases=("间苯二酚双(二苯基磷酸酯)", "resorcinol bis(diphenyl phosphate)", "PX-200"),
    ),
    TaxonomyNode(
        node_id="spec_bdp",
        canonical_name="BDP",
        tier="commercial_or_specific",
        parents=("sub_phosphate_ester",),
        aliases=("双酚A双(二苯基磷酸酯)", "bisphenol-A bis(diphenyl phosphate)", "bisphenol A bis(diphenyl phosphate)"),
    ),
    # Flame retardants: Inorganic hydroxides
    TaxonomyNode(
        node_id="spec_mgoh2",
        canonical_name="Mg(OH)2",
        tier="commercial_or_specific",
        parents=("sub_inorganic_hydroxide",),
        aliases=("氢氧化镁", "MDH", "magnesium hydroxide", "Mg(OH)₂"),
    ),
    TaxonomyNode(
        node_id="spec_aloh3",
        canonical_name="Al(OH)3",
        tier="commercial_or_specific",
        parents=("sub_inorganic_hydroxide",),
        aliases=("ATH", "氢氧化铝", "aluminum trihydroxide", "aluminium hydroxide", "Al(OH)₃"),
    ),
    # Flame retardants: Red phosphorus
    TaxonomyNode(
        node_id="spec_red_phosphorus",
        canonical_name="红磷",
        tier="commercial_or_specific",
        parents=("sub_red_phosphorus_class",),
        aliases=("red phosphorus", "RP阻燃剂"),
    ),
    TaxonomyNode(
        node_id="spec_encap_red_phosphorus",
        canonical_name="包覆红磷",
        tier="commercial_or_specific",
        parents=("sub_red_phosphorus_class",),
        aliases=("microencapsulated red phosphorus", "encapsulated red phosphorus", "MRP", "微胶囊红磷"),
    ),
    # Flame retardants: Halogen synergist
    TaxonomyNode(
        node_id="spec_sb2o3",
        canonical_name="Sb2O3",
        tier="commercial_or_specific",
        parents=("sub_bromine_antimony",),
        aliases=("三氧化二锑", "antimony trioxide", "Sb₂O₃"),
    ),
    # Tougheners / compatibilizers
    TaxonomyNode(
        node_id="spec_poe_g_mah",
        canonical_name="POE-g-MAH",
        tier="commercial_or_specific",
        parents=("sub_grafted_elastomer",),
        aliases=("马来酸酐接枝POE", "POE接枝马来酸酐", "maleic anhydride grafted POE", "POE-MAH"),
    ),
    TaxonomyNode(
        node_id="spec_epdm_g_mah",
        canonical_name="EPDM-g-MAH",
        tier="commercial_or_specific",
        parents=("sub_grafted_elastomer",),
        aliases=("马来酸酐接枝EPDM", "EPDM接枝马来酸酐", "maleic anhydride grafted EPDM", "EPDM-MAH"),
    ),
    TaxonomyNode(
        node_id="spec_sebs_g_mah",
        canonical_name="SEBS-g-MAH",
        tier="commercial_or_specific",
        parents=("sub_grafted_elastomer",),
        aliases=("马来酸酐接枝SEBS", "SEBS接枝马来酸酐", "maleic anhydride grafted SEBS", "SEBS-MAH"),
    ),
    TaxonomyNode(
        node_id="spec_ema_gma",
        canonical_name="EMA-GMA",
        tier="commercial_or_specific",
        parents=("sub_grafted_elastomer",),
        aliases=("乙烯-丙烯酸甲酯-甲基丙烯酸缩水甘油酯", "E-MA-GMA", "Lotader AX8900"),
    ),
    TaxonomyNode(
        node_id="spec_eba_gma",
        canonical_name="EBA-GMA",
        tier="commercial_or_specific",
        parents=("sub_grafted_elastomer",),
        aliases=("乙烯-丙烯酸丁酯-甲基丙烯酸缩水甘油酯", "E-BA-GMA", "Elvaloy PTW"),
    ),
    # Fiber reinforcements
    TaxonomyNode(
        node_id="spec_gf",
        canonical_name="玻纤 (GF)",
        tier="commercial_or_specific",
        parents=("fn_fiber_reinforcement",),
        aliases=("GF", "玻纤", "玻璃纤维", "glass fiber", "glass fibre", "short glass fiber", "SGF"),
    ),
    TaxonomyNode(
        node_id="spec_cf",
        canonical_name="碳纤 (CF)",
        tier="commercial_or_specific",
        parents=("fn_fiber_reinforcement",),
        aliases=("CF", "碳纤", "碳纤维", "carbon fiber", "carbon fibre", "short carbon fiber", "SCF"),
    ),
    TaxonomyNode(
        node_id="spec_af",
        canonical_name="芳纶纤维 (rAF/AF)",
        tier="commercial_or_specific",
        parents=("fn_fiber_reinforcement",),
        aliases=("rAF", "AF", "芳纶纤维", "再生芳纶纤维", "aramid fiber", "aramid fibre"),
    ),
    # Thermal conductive insulating fillers
    TaxonomyNode(
        node_id="spec_al2o3",
        canonical_name="Al2O3 (氧化铝)",
        tier="commercial_or_specific",
        parents=("fn_thermal_filler",),
        aliases=("Al2O3", "Al₂O₃", "氧化铝", "alumina", "aluminum oxide"),
    ),
    TaxonomyNode(
        node_id="spec_hbn",
        canonical_name="h-BN (氮化硼)",
        tier="commercial_or_specific",
        parents=("fn_thermal_filler",),
        aliases=("h-BN", "hBN", "BN", "氮化硼", "六方氮化硼", "boron nitride", "hexagonal boron nitride"),
    ),
    TaxonomyNode(
        node_id="spec_aln",
        canonical_name="AlN",
        tier="commercial_or_specific",
        parents=("fn_thermal_filler",),
        aliases=("氮化铝", "aluminum nitride", "aluminium nitride"),
    ),
    TaxonomyNode(
        node_id="spec_mgo",
        canonical_name="MgO",
        tier="commercial_or_specific",
        parents=("fn_thermal_filler",),
        aliases=("氧化镁", "magnesia", "magnesium oxide"),
    ),
    # Mineral / nano fillers
    TaxonomyNode(
        node_id="spec_talc",
        canonical_name="滑石粉 (Talc)",
        tier="commercial_or_specific",
        parents=("fn_mineral_filler",),
        aliases=("滑石粉", "Talc", "滑石", "magnesium silicate"),
    ),
    TaxonomyNode(
        node_id="spec_mica",
        canonical_name="云母",
        tier="commercial_or_specific",
        parents=("fn_mineral_filler",),
        aliases=("Mica", "云母粉", "白云母", "金云母"),
    ),
    TaxonomyNode(
        node_id="spec_sio2",
        canonical_name="SiO2",
        tier="commercial_or_specific",
        parents=("fn_mineral_filler",),
        aliases=("二氧化硅", "硅微粉", "silica", "SiO₂", "气相二氧化硅", "fumed silica"),
    ),
    TaxonomyNode(
        node_id="spec_caco3",
        canonical_name="CaCO3",
        tier="commercial_or_specific",
        parents=("fn_mineral_filler",),
        aliases=("碳酸钙", "calcium carbonate", "CaCO₃", "纳米碳酸钙"),
    ),
    TaxonomyNode(
        node_id="spec_mmt",
        canonical_name="蒙脱土 (MMT)",
        tier="commercial_or_specific",
        parents=("fn_mineral_filler",),
        aliases=("MMT", "蒙脱土", "有机蒙脱土", "OMMT", "montmorillonite"),
    ),
    # Antioxidants & nucleating agents
    TaxonomyNode(
        node_id="spec_irganox_1010",
        canonical_name="Irganox 1010",
        tier="commercial_or_specific",
        parents=("fn_hindered_phenol",),
        aliases=("抗氧剂1010", "AO-1010", "1010抗氧剂"),
    ),
    TaxonomyNode(
        node_id="spec_irganox_1098",
        canonical_name="Irganox 1098",
        tier="commercial_or_specific",
        parents=("fn_hindered_phenol",),
        aliases=("抗氧剂1098", "AO-1098", "1098抗氧剂"),
    ),
    TaxonomyNode(
        node_id="spec_irgafos_168",
        canonical_name="Irgafos 168",
        tier="commercial_or_specific",
        parents=("fn_phosphite",),
        aliases=("抗氧剂168", "AO-168", "168抗氧剂", "磷系抗氧剂168"),
    ),
    TaxonomyNode(
        node_id="spec_am_cbab",
        canonical_name="Am-CBAB",
        tier="commercial_or_specific",
        parents=("fn_nucleating_agent",),
        aliases=("AmCBAB", "成核剂Am-CBAB"),
    ),
    TaxonomyNode(
        node_id="spec_dmdbs",
        canonical_name="DMDBS",
        tier="commercial_or_specific",
        parents=("fn_nucleating_agent",),
        aliases=("二亚苄基山梨醇", "Millad 3988", "3988成核剂"),
    ),
)

_NODE_BY_ID: dict[str, TaxonomyNode] = {node.node_id: node for node in TAXONOMY_NODES}
_CHILDREN_BY_ID: dict[str, list[str]] = {node.node_id: [] for node in TAXONOMY_NODES}
for _node in TAXONOMY_NODES:
    for _parent_id in _node.parents:
        _CHILDREN_BY_ID[_parent_id].append(_node.node_id)


def _is_ascii_word_char(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("A" <= ch <= "Z") or ("0" <= ch <= "9")


def _build_term_pattern(term: str) -> re.Pattern[str]:
    prefix = r"(?<![A-Za-z0-9])" if _is_ascii_word_char(term[0]) else ""
    suffix = r"(?![A-Za-z0-9])" if _is_ascii_word_char(term[-1]) else ""
    body = re.escape(term)
    # Short pure-ASCII acronyms (<= 4 chars, e.g. GF, CF, AF, rAF, BN, APP, MCA, AlN, MgO)
    # and all-caps abbreviations up to 5 chars (e.g. DEPAL, DMDBS) stay case-sensitive
    # to avoid matching prose like "app", "af", "depal", or "dmdbs".
    is_short_ascii = term.isascii() and term.isalpha() and (
        len(term) <= 4 or (len(term) <= 5 and term.isupper())
    )
    flags = 0 if is_short_ascii else re.IGNORECASE
    return re.compile(f"{prefix}{body}{suffix}", flags)


def _node_search_terms(node: TaxonomyNode) -> tuple[str, ...]:
    seen: set[str] = set()
    terms: list[str] = []
    for raw in (node.canonical_name, *node.aliases):
        cleaned = raw.strip()
        if not cleaned:
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        terms.append(cleaned)
    return tuple(terms)


_COMPILED_TERMS: tuple[tuple[str, str, re.Pattern[str]], ...] = tuple(
    sorted(
        (
            (term, node.node_id, _build_term_pattern(term))
            for node in TAXONOMY_NODES
            for term in _node_search_terms(node)
        ),
        key=lambda item: (-len(item[0]), item[1]),
    )
)


def _match_nodes(query: str) -> list[tuple[TaxonomyNode, str]]:
    """Return matched nodes (longest non-overlapping span first)."""

    if not isinstance(query, str) or not query.strip():
        return []
    candidates: list[tuple[int, int, str, str]] = []
    for term, node_id, pattern in _COMPILED_TERMS:
        for found in pattern.finditer(query):
            candidates.append((found.start(), found.end(), node_id, found.group(0)))
    candidates.sort(key=lambda item: (-(item[1] - item[0]), item[0], item[2]))
    taken: list[tuple[int, int]] = []
    hits: list[tuple[TaxonomyNode, str]] = []
    seen_nodes: set[str] = set()
    for start, end, node_id, surface in candidates:
        if any(not (end <= s or start >= e) for s, e in taken):
            continue
        taken.append((start, end))
        if node_id in seen_nodes:
            continue
        seen_nodes.add(node_id)
        hits.append((_NODE_BY_ID[node_id], surface))
    return hits


def _ancestor_names(node: TaxonomyNode) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    queue = list(node.parents)
    while queue:
        pid = queue.pop(0)
        if pid in seen or pid not in _NODE_BY_ID:
            continue
        seen.add(pid)
        parent = _NODE_BY_ID[pid]
        result.append(parent.canonical_name)
        queue.extend(parent.parents)
    return result


def _sibling_nodes(node: TaxonomyNode) -> list[TaxonomyNode]:
    siblings: list[TaxonomyNode] = []
    seen: set[str] = {node.node_id}
    for pid in node.parents:
        for cid in _CHILDREN_BY_ID.get(pid, ()):
            if cid in seen:
                continue
            seen.add(cid)
            siblings.append(_NODE_BY_ID[cid])
    return siblings


def _child_nodes(node: TaxonomyNode) -> list[TaxonomyNode]:
    return [_NODE_BY_ID[cid] for cid in _CHILDREN_BY_ID.get(node.node_id, ())]


def resolve_taxonomy_analogies(
    query: str,
    *,
    max_results: int = 5,
) -> list[dict[str, Any]]:
    """Return non-factual taxonomy analogy suggestions for matched additive terms.

    Intended for post-abstention Mode A suggestions only; never overrides hard-gated
    factual evidence.
    """

    if max_results <= 0:
        return []
    matches = _match_nodes(query)
    if not matches:
        return []
    results: list[dict[str, Any]] = []
    for node, surface in matches[:max_results]:
        parents = _ancestor_names(node)
        siblings = _sibling_nodes(node)
        children = _child_nodes(node)
        # For non-leaf nodes (subfamily / functional class), surface concrete children
        # alongside sibling classes so suggestions include actionable commercial items.
        if node.tier != "commercial_or_specific" and children:
            seen_peers: set[str] = {node.node_id}
            peer_nodes: list[TaxonomyNode] = []
            for item in (*children, *siblings):
                if item.node_id in seen_peers:
                    continue
                seen_peers.add(item.node_id)
                peer_nodes.append(item)
        else:
            peer_nodes = siblings if siblings else children
        sibling_candidates = [item.canonical_name for item in peer_nodes]
        alias_pool: list[str] = []
        seen_alias: set[str] = set()
        for peer in peer_nodes:
            for candidate in (peer.canonical_name, *peer.aliases):
                key = candidate.casefold()
                if key in seen_alias:
                    continue
                seen_alias.add(key)
                alias_pool.append(candidate)
        parent_label = " -> ".join(parents) if parents else "顶层助剂类目"
        if siblings:
            peer_preview = "、".join(sibling_candidates[:4])
            rationale = (
                f"命中受控助剂节点「{node.canonical_name}」（归属：{parent_label}）；"
                f"同族可参考候选（非事实等价替代，需实验复核）：{peer_preview}。"
            )
        elif children:
            child_preview = "、".join(sibling_candidates[:4])
            rationale = (
                f"命中受控助剂类目「{node.canonical_name}」（归属：{parent_label}）；"
                f"下属常见具体助剂（非事实结论，仅供参考）：{child_preview}。"
            )
        else:
            rationale = (
                f"命中受控助剂节点「{node.canonical_name}」（归属：{parent_label}）。"
            )
        results.append(
            {
                "node_id": node.node_id,
                "canonical_name": node.canonical_name,
                "matched_term": surface,
                "tier": node.tier,
                "parent_categories": parents,
                "sibling_candidates": sibling_candidates,
                "sibling_aliases": alias_pool,
                "rationale": rationale,
            }
        )
    return results


def _term_present_in_query(query: str, term: str) -> bool:
    return _build_term_pattern(term).search(query) is not None


def expand_taxonomy_terms(
    query: str,
    *,
    max_terms: int = 6,
) -> tuple[str, ...]:
    """Return deduplicated parent/sibling/child terms for Mode B weak expansion.

    Excludes any term already present in ``query``.
    """

    if max_terms <= 0:
        return ()
    matches = _match_nodes(query)
    if not matches:
        return ()
    expanded: list[str] = []
    seen_cf: set[str] = set()

    def _add(term: str) -> None:
        cleaned = term.strip()
        if not cleaned:
            return
        key = cleaned.casefold()
        if key in seen_cf:
            return
        if _term_present_in_query(query, cleaned):
            return
        seen_cf.add(key)
        expanded.append(cleaned)

    for node, surface in matches:
        seen_cf.add(surface.casefold())
        # 1. Parent / ancestor canonical names (broader class recall)
        for parent_name in _ancestor_names(node):
            _add(parent_name)
            if len(expanded) >= max_terms:
                return tuple(expanded[:max_terms])
        # 2. Direct siblings (co-hyponyms) or children if a broad node matched
        for peer in _sibling_nodes(node):
            _add(peer.canonical_name)
            if len(expanded) >= max_terms:
                return tuple(expanded[:max_terms])
        for child in _child_nodes(node):
            _add(child.canonical_name)
            if len(expanded) >= max_terms:
                return tuple(expanded[:max_terms])
    return tuple(expanded[:max_terms])


__all__ = [
    "TAXONOMY_NODES",
    "TaxonomyNode",
    "TaxonomyTier",
    "expand_taxonomy_terms",
    "resolve_taxonomy_analogies",
]
