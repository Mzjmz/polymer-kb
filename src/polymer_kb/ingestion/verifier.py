"""Deterministic checks 1A, 1B, 2, and 3 (PRD §4.2 / §6.1).

Check 4 (cross-row conflict closure) is intentionally not implemented here.
Auto-approved drafts satisfy ``chk_mp_state_trust_matrix`` and
``chk_mp_searchable_value_valid``. Anything else stays ``pending_review``
with ``trust_level='model_extracted'`` and ``conflict_group_id`` null.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from polymer_kb.domain.identity import extract_exact_tokens
from polymer_kb.domain.intervals import InvalidIntervalError, parse_value_expression
from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    UnknownPropertyError,
    UnsupportedUnitError,
    normalize_property_value,
)
from polymer_kb.domain.standards import normalize_test_standard
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.extractor import (
    BlockExtractionResult,
    ExtractedPropertyCandidate,
)
from polymer_kb.ingestion.grade_resolver import (
    DocumentGradeContext,
    GradeResolution,
    GradeStore,
    clean_grade_surface,
    resolve_or_create_grade_id,
)

ValueRole = Literal["typical", "nominal", "min", "max", "unspecified"]
ReviewStatus = Literal["auto_approved", "pending_review"]
ValueRelation = Literal[
    "exact",
    "range_closed",
    "gt",
    "gte",
    "lt",
    "lte",
    "approx",
    "enum",
    "plus_minus",
    "plus_minus_unsupported",
    "bounded_open_unsupported",
]
ConditionState = Literal["dry", "conditioned", "unspecified"]

_SAFE_REASONS = frozenset(
    {
        "headerless_table_unmerged",
        "table_caption_condition_deferred",
    }
)
_ROW_METADATA_COL_LABELS = frozenset(
    {
        "condition",
        "conditions",
        "test condition",
        "test conditions",
        "test method",
        "test methods",
        "test standard",
        "standard",
        "standards",
        "method",
        "methods",
        "unit",
        "units",
        "条件",
        "测试条件",
        "测试方法",
        "测试标准",
        "标准",
        "单位",
    }
)
_ROLE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("min", re.compile(r"(?i)(?<![A-Za-z])(?:min(?:imum)?|最小值)(?![A-Za-z])")),
    ("max", re.compile(r"(?i)(?<![A-Za-z])(?:max(?:imum)?|最大值)(?![A-Za-z])")),
    ("typical", re.compile(r"(?i)(?<![A-Za-z])(?:typical|typ\.?|典型值)(?![A-Za-z])")),
    ("nominal", re.compile(r"(?i)(?<![A-Za-z])(?:nominal|nom\.?|标称值)(?![A-Za-z])")),
)
# Exclude rate/duration unit tokens (e.g. "g/10min", "g/10 min", "g/10-min",
# "dg/min", "cm³/10min", "mm/min", "° C/min", "deg C/min", "K/min", "µL/min",
# "mPa/min", "psi/min", "lb/min", "kJ/min", "%/min", "kN/min") from the "min"
# statistical-role regex. Slash must be tight (no spaces around "/") and the
# numerator is case-sensitive so headers such as "Lot L / Min", "Sample K / Min",
# "Batch G / Min", "Run In / Min", "Max / 10 Min", "Max/Min", and "Typical/Min"
# are preserved verbatim.
_MIN_RATE_UNIT_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z])(?:[ckmµμun]?g|dg|cm[3³]?|dm[3³]?|cc|m[3³lL]|[µμu][lL]|n[lL]|[lL])"
    r"/\d+(?:\.\d+)?(?:\s*-\s*|\s*)min\.?"
    r"|(?<![A-Za-z])(?:[ckmµμun]?g|dg|cm[3³]?|dm[3³]?|cc|m[3³lL]|[µμu][lL]|n[lL]|[lL]|mm|cm|m|in|ft|µm|μm|um|nm|"
    r"°\s*[CF]|℃|℉|deg\s*[CF]|K|rad|deg|rev|cycles?|mol|bar|[mkMG]?Pa|psi|lb|[kM]?N|[kM]?J|vol|wt|%)"
    r"/min\.?"
    r")(?![A-Za-z])"
)
# Only strip explicit duration-context phrases; NEVER strip bare "<num> min"
# such as specification minimums "50 min", "100 min.", or "10 min. strength".
_MIN_DURATION_CONTEXT_RE = re.compile(
    r"(?i)(?:"
    r"\b(?:for|after|at|hold(?:ing)?|soak|dwell|burn(?:ing)?|immersion)\s+\d+(?:\.\d+)?\s*min(?:ute)?s?\.?"
    r"|\b\d+(?:\.\d+)?\s*min(?:ute)?s?\.?\s+(?:hold|soak|dwell|aging|cure|curing|test|immersion)\b"
    r")(?![A-Za-z])"
)
_DECLARED_ROLES = {
    "typical": "typical",
    "typ": "typical",
    "typ.": "typical",
    "nominal": "nominal",
    "nom": "nominal",
    "nom.": "nominal",
    "min": "min",
    "minimum": "min",
    "max": "max",
    "maximum": "max",
}
_DRY_RE = re.compile(
    r"(?i)(?<![A-Za-z])(?:dry(?:[\s\-]*as[\s\-]*molded)?|dam|干态|干燥)(?![A-Za-z])"
)
_COND_RE = re.compile(
    r"(?i)(?<![A-Za-z])(?:conditioned|cond\.?|湿态|调湿)(?![A-Za-z])"
)
_DRY_STATES = frozenset({"dry", "dam", "干态", "干燥"})
_COND_STATES = frozenset({"conditioned", "cond", "cond.", "wet", "湿态", "调湿"})
_PLUS_MINUS_RE = re.compile(r"±|\\pm|\+\s*/\s*-")
_OUTER_MATH_RE = re.compile(r"^\$([^$]+)\$$")
_BRACKET_INTERVAL_RE = re.compile(r"[\[\(]\s*[^,\[\]]+,\s*[^,\[\]]+[\]\)]")
_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9])([+\-−])?(\d+(?:\.\d+)?)(?!\d)")
_MEASUREMENT_RE = re.compile(
    r"(?i)(?:mpa|gpa|psi|kj\s*/\s*m|j\s*/\s*m|°\s*c|℃|deg\s*c|"
    r"(?<![A-Za-z])mm(?![A-Za-z])|(?<![A-Za-z])hz(?![A-Za-z]))"
)
_GRADE_CODE_RE = re.compile(r"(?<![A-Za-z0-9])\d+[A-Za-z][A-Za-z0-9]*")
_TEMP_RE = re.compile(r"(?i)(?:°\s*c|℃|deg\s*c|(?<![A-Za-z])c(?![A-Za-z]))")
_HUMIDITY_RE = re.compile(r"(?i)(?:%|％|(?<![A-Za-z])rh(?![A-Za-z])|湿度)")
_LOAD_RE = re.compile(r"(?i)(?:mpa|n/mm(?:2|²)?)")
_LOAD_KG_RE = re.compile(r"(?i)(?<![A-Za-z])kg(?![A-Za-z/·⋅*×-])|千克|公斤")
_LOAD_KG_EXTRACT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9.])(\d+(?:\.\d+)?)\s*(?:kg|千克|公斤)(?![A-Za-z/·⋅*×-])"
)
_THICK_RE = re.compile(r"(?i)(?<![A-Za-z])mm(?![A-Za-z])|毫米")
_ADDRESS_MD_RE = re.compile(r",\s*MD(?:\s+\d{5}(?:-\d{4})?)?\b")
_DIR_MD_RE = re.compile(
    r"(?<![A-Za-z])MD(?![A-Za-z])"
    r"|(?i:(?<![A-Za-z])(?:machine\s+direction|flow\s+direction|parallel(?:\s+to\s+flow)?)(?![A-Za-z]))"
    r"|流动方向|纵向|平行(?:于流动)?"
)
_DIR_TD_RE = re.compile(
    r"(?<![A-Za-z])TD(?![A-Za-z])"
    r"|(?i:(?<![A-Za-z])(?:transverse\s+direction|cross\s+direction|perpendicular(?:\s+to\s+flow)?)(?![A-Za-z]))"
    r"|垂直方向|横向|垂直(?:于流动)?"
)
_DIR_ISO_RE = re.compile(
    r"(?i)(?<![A-Za-z])isotropic(?![A-Za-z])|\(\s*ISO\s*\)|各向同性"
)
_DIR_IN_PLANE_RE = re.compile(
    r"(?i)(?<![A-Za-z])in[\s\-_]*plane(?![A-Za-z])|面内|平面内"
)
_DIR_THROUGH_PLANE_RE = re.compile(
    r"(?i)(?<![A-Za-z])(?:through|out[\s\-_]*of)[\s\-_]*plane(?![A-Za-z])"
    r"|贯穿(?:平面)?|面外|厚度方向|垂直(?:于)?(?:平面|面内)"
)
_VALID_DIRECTIONS = frozenset({"MD", "TD", "ISO", "IN_PLANE", "THROUGH_PLANE"})
_AMORPHOUS_POLYMER_FAMILIES = frozenset(
    {
        "PC",
        "ABS",
        "PS",
        "PMMA",
        "PEI",
        "PES",
        "PSU",
        "PPSU",
        "SAN",
        "PVC",
        "PPO",
        "COC",
        "COP",
        "MABS",
        "PAI",
    }
)
_LOI_FLUOROPOLYMER_FAMILIES = frozenset({"PTFE", "PVDF", "FEP", "PFA", "ETFE"})
_UNNOTCHED_SPECIMEN_CODES = frozenset({"1eu", "1fu", "2eu", "2fu", "1u", "2u", "u"})
_NOTCHED_SPECIMEN_CODES = frozenset({"1ea", "1fa", "2ea", "2fa", "1a", "2a", "a"})
_IMPACT_PROPERTIES = frozenset(
    {
        "notched_impact_kj_m2",
        "notched_impact_j_m",
        "unnotched_impact_kj_m2",
        "unnotched_impact_j_m",
    }
)
_REVERSE_NOTCHED_RE = re.compile(
    r"(?i)(?:"
    r"\breverse(?:d)?[\s-]*notch\w*\b"
    r"|反向缺口|反缺口"
    r"|\b(?:ASTM\s*)?D\s*-?\s*256\s*-?\s*E\b"
    r")"
)
_UNNOTCHED_POSITIVE_RE = re.compile(
    r"(?i)(?:"
    r"ISO\s*1(?:79|80)(?:\s*-\s*\d+)?\s*[-/]\s*(?:1\s*[ef]?U|2\s*[ef]?U|U)\b"
    r"|\b(?:1\s*[ef]U|2\s*[ef]U|1U|2U)\b"
    r"|\b(?:ASTM\s*)?D\s*-?\s*4812\b"
    r"|\bun-?notch\w*\b"
    r"|无缺口|非缺口"
    r")"
)
_UNNOTCHED_CONTEXT_RE = re.compile(
    r"(?i)(?:"
    r"ISO\s*1(?:79|80)(?:\s*-\s*\d+)?\s*[-/]\s*(?:1\s*[ef]?U|2\s*[ef]?U|U)\b"
    r"|\b(?:1\s*[ef]U|2\s*[ef]U|1U|2U)\b"
    r"|\b(?:ASTM\s*)?D\s*-?\s*4812\b"
    r"|\b(?:ASTM\s*)?D\s*-?\s*256\s*-?\s*E\b"
    r"|\bun-?notch\w*\b"
    r"|\breverse(?:d)?[\s-]*notch\w*\b"
    r"|无缺口|非缺口|反向缺口|反缺口"
    r")"
)
_NOTCHED_POSITIVE_RE = re.compile(
    r"(?i)(?:"
    r"\bISO\s*1(?:79|80)(?:\s*-\s*\d+)?\s*[-/]\s*(?:1\s*[ef]?A|2\s*[ef]?A|A)\b"
    r"|\b(?:1\s*[ef]A|2\s*[ef]A|1A|2A)\b"
    r"|\b(?:ASTM\s*)?D\s*-?\s*256(?:\s*-\s*[ABCD])?\b(?!\s*-?\s*E\b)(?!\s*method\s*e\b)"
    r"|(?<!un)(?<!un-)(?<!reverse\s)(?<!reverse-)(?<!reversed\s)(?<!reversed-)\bnotch(?:ed)?\b"
    r"|(?<!无)(?<!非)(?<!反)(?<!反向)缺口"
    r")"
)
_NO_BREAK_TEXT_RE = re.compile(
    r"^\s*(?:no[\s\-]*break|n\s*/\s*b|nb|不断裂|不断|未断|不折断)"
    r"(?:\s+(?:kj\s*/\s*m[2²\^]*|j\s*/\s*m[2²\^]*|mj\s*/\s*mm[2²\^]*|j\s*/\s*cm|ft[\s·*\-]*lbf?\s*/\s*in|kgf[\s·*\-]*cm\s*/\s*cm))?\s*$",
    re.IGNORECASE,
)
_NO_BREAK_N_UNIT_RE = re.compile(
    r"^\s*n\s+(?:kj\s*/\s*m[2²\^]*|kj\s*[·*]?\s*m\^?-?2|j\s*/\s*m[2²\^]*|mj\s*/\s*mm[2²\^]*|j\s*/\s*cm|ft[\s·*\-]*lbf?\s*/\s*in|kgf[\s·*\-]*cm\s*/\s*cm)\s*$",
    re.IGNORECASE,
)
_NO_BREAK_BARE_N_RE = re.compile(r"^\s*n\s*$", re.IGNORECASE)
_NO_BREAK_LATEX_CMD_PREFIX_RE = re.compile(
    r"\\(?:text|mathrm|rm|operatorname)\s*\{",
    re.IGNORECASE,
)
_BARE_OHM_TOKEN_RE = re.compile(
    r"(?<=\d)\s*(?:ohm|Ω|Ω|ω)(?=$|\s|[-–—~至到,])",
    re.IGNORECASE,
)
_IMPACT_UNIT_HINT_RE = re.compile(
    r"(?i)(?:kj\s*/\s*m[2²\^]*|j\s*/\s*m[2²\^]*|mj\s*/\s*mm[2²\^]*|j\s*/\s*cm|ft[\s·*\-]*lbf?\s*/\s*in|kgf[\s·*\-]*cm\s*/\s*cm|kj\s*m-2)"
)
_BARE_OHM_RE = re.compile(r"^\s*(?:ohm|Ω|Ω|ω)\s*$", re.IGNORECASE)
_SURFACE_RES_CONTEXT_POS_RE = re.compile(
    r"(?i)(?:IEC\s*62631-3-2|surface\s+resistivity|表面电阻率)"
)
_SURFACE_RES_CONTEXT_NEG_RE = re.compile(r"(?i)(?:volume|体积|IEC\s*62631-3-1)")
_ASTM_D256_RE = re.compile(r"(?i)\bD\s*-?\s*256\b")
_METHOD_E_RE = re.compile(r"(?i)\bmethod\s*e\b")
_LOI_EXPLICIT_STD_RE = re.compile(r"(?i)(?:D\s*-?\s*2863|\b4589\b|\b2406\b)")
_PROCESSING_MELT_TEMP_RE = re.compile(
    r"(?i)(?:"
    r"melt\s+temp(?:erature)?,?\s*range"
    r"|barrel\s+temp"
    r"|nozzle\s+temp"
    r"|processing\s+temp"
    r"|mou?lding\s+temp"
    r"|injection\s+temp"
    r"|stock\s+temp"
    r"|料筒温度|加工温度|成型温度|注塑温度|熔体温度范围"
    r")"
)
_CRYSTALLINE_TM_INDICATOR_RE = re.compile(
    r"(?i)(?:\bdsc\b|iso\s*11357|iso\s*3146|astm\s*d\s*-?\s*3418|melting\s+point|(?-i:(?<![A-Za-z])(?:T_?\{?m\}?|t_?\{?m\})(?![A-Za-z]))|熔点)"
)
_SATURATED_WATER_RE = re.compile(
    r"(?i)(?:\bsaturation\b|\bsaturated\b|\bequilibrium\b|humidity\s+absorption|饱和|平衡|50\s*%\s*rh)"
)
_WATER_24H_RE = re.compile(
    r"(?i)(?<![\d.])24\s*(?:h|hr|hrs|hour|hours|小时)(?![A-Za-z])"
)
_MANDATORY: dict[str, tuple[str, ...]] = {
    "hdt": ("condition_load_mpa",),
    "ul94_rating": ("condition_thickness_mm",),
    "dielectric_constant": ("condition_frequency_hz",),
    "dissipation_factor": ("condition_frequency_hz",),
    "dielectric_strength": ("condition_thickness_mm",),
    "melt_flow_rate": ("condition_temp_c", "condition_load_kg"),
}
_DIMENSIONLESS_PROPERTIES = frozenset({"dielectric_constant", "ul94_rating"})
_DIMENSIONLESS_UNITS = frozenset(
    {"", "-", "1", "dimensionless", "unitless", "enum", "none", "n/a"}
)
_VISCOSITY_UNIT_RE = re.compile(r"(?i)(?<![A-Za-z])(?:m?Pa\s*[.*·]\s*s|cP)(?![A-Za-z])")
_FILLER_PCT_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])\d+(?:\.\d+)?\s*(?:wt\.?|vol\.?)\s*%\s*"
    r"(?:gf|cf|glass\s*fib(?:er|re)s?|carbon\s*fib(?:er|re)s?|mineral|talc|filler|md|ptfe|fr)\b"
)
_CLAUSE_SPLIT_RE = re.compile(
    r"(?:[;。；：]|\.\s+|:\s+|\s+and\s+|\s+while\s+|\s+whereas\s+|\s+but\s+|,\s+)",
    re.IGNORECASE,
)
_SOURCE_UNIT_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    # Stress (case-sensitive bare Pa so PA66 never matches; reject Pa·s viscosity!)
    ("stress", "gpa", re.compile(r"(?i)(?<![A-Za-z])GPa(?![A-Za-z])")),
    ("stress", "mpa", re.compile(r"(?i)(?<![A-Za-z])MPa(?![A-Za-z]|\s*[.*·]\s*s\b)")),
    ("stress", "kpa", re.compile(r"(?i)(?<![A-Za-z])kPa(?![A-Za-z])")),
    ("stress", "pa", re.compile(r"(?<![A-Za-z])Pa(?![A-Za-z0-9]|\s*[.*·]\s*s\b)")),
    ("stress", "psi", re.compile(r"(?i)(?<![A-Za-z])psi(?![A-Za-z])")),
    # Area impact (match before linear impact; support slash, dot/star, or space!)
    (
        "area_impact",
        "kj/m2",
        re.compile(r"(?i)(?<![A-Za-z])kJ(?:\s*[/*]\s*|\s+)m\^?-?2(?![A-Za-z0-9])"),
    ),
    (
        "area_impact",
        "mj/mm2",
        re.compile(r"(?i)(?<![A-Za-z])mJ\s*/\s*mm\^?2(?![A-Za-z0-9])"),
    ),
    (
        "area_impact",
        "j/m2",
        re.compile(r"(?i)(?<![A-Za-z])J(?:\s*[/*]\s*|\s+)m\^?-?2(?![A-Za-z0-9])"),
    ),
    # Linear impact
    ("linear_impact", "kj/m", re.compile(r"(?i)(?<![A-Za-z])kJ\s*/\s*m(?![A-Za-z0-9\^])")),
    ("linear_impact", "j/m", re.compile(r"(?i)(?<![A-Za-z])J\s*/\s*m(?![A-Za-z0-9\^])")),
    ("linear_impact", "j/cm", re.compile(r"(?i)(?<![A-Za-z])J\s*/\s*cm(?![A-Za-z0-9\^])")),
    ("linear_impact", "ft*lb/in", re.compile(r"(?i)(?<![A-Za-z])ft[\s*\-]*lbf?\s*/\s*in(?![A-Za-z])")),
    ("linear_impact", "kgf*cm/cm", re.compile(r"(?i)(?<![A-Za-z])kgf[\s*\-·]*cm\s*/\s*cm(?![A-Za-z])")),
    # Dielectric strength (match before voltage/stress)
    (
        "dielectric_strength",
        "kv/mm",
        re.compile(r"(?i)(?<![A-Za-z])kV(?:\s*/\s*mm|\s+mm-1)(?![A-Za-z0-9])"),
    ),
    ("dielectric_strength", "mv/m", re.compile(r"(?i)(?<![A-Za-z])MV\s*/\s*m(?![A-Za-z0-9])")),
    ("dielectric_strength", "v/mil", re.compile(r"(?i)(?<![A-Za-z])V\s*/\s*mil(?![A-Za-z])")),
    ("dielectric_strength", "kv/cm", re.compile(r"(?i)(?<![A-Za-z])kV\s*/\s*cm(?![A-Za-z0-9])")),
    ("dielectric_strength", "v/mm", re.compile(r"(?i)(?<![A-Za-z])V\s*/\s*mm(?![A-Za-z0-9])")),
    # Thermal conductivity
    (
        "thermal_conductivity",
        "w/(m*k)",
        re.compile(
            r"(?i)(?<![A-Za-z])W(?:\s*/\s*\(\s*m[\s*·]*(?:K|°\s*C)\s*\)|\s*/\s*m[\s*·]*(?:K|°\s*C)|\s*m\^?-1\s*K\^?-1|[\s*·]*m\^?-1[\s*·]*K\^?-1)(?![A-Za-z0-9])"
        ),
    ),
    (
        "thermal_conductivity",
        "btu*in/(h*ft2*f)",
        re.compile(r"(?i)(?<![A-Za-z])BTU[\s*·]*in\s*/\s*\(\s*hr?[\s*·]*ft[2²][\s*·]*°?\s*F\s*\)"),
    ),
    # Shore hardness
    ("hardness", "shore_d", re.compile(r"(?i)(?<![A-Za-z])(?:Shore|Scale)[\s\-]*D(?![A-Za-z0-9])|(?-i:(?<![A-Za-z])HD(?![A-Za-z0-9]))")),
    ("hardness", "shore_a", re.compile(r"(?i)(?<![A-Za-z])(?:Shore|Scale)[\s\-]*A(?![A-Za-z0-9])|(?-i:(?<![A-Za-z])HA(?![A-Za-z0-9]))")),
    # Surface resistivity (match before volume resistivity, case-sensitive m vs M!)
    ("surface_resistivity", "tohm/sq", re.compile(r"(?<![A-Za-z])T(?:Ω|[Oo]hm)\s*/\s*(?:sq|□)(?![A-Za-z])", re.IGNORECASE)),
    ("surface_resistivity", "gohm/sq", re.compile(r"(?<![A-Za-z])G(?:Ω|[Oo]hm)\s*/\s*(?:sq|□)(?![A-Za-z])", re.IGNORECASE)),
    ("surface_resistivity", "mohm/sq", re.compile(r"(?<![A-Za-z])M(?:Ω|[Oo]hm)\s*/\s*(?:sq|□)(?![A-Za-z])")),
    ("surface_resistivity", "kohm/sq", re.compile(r"(?<![A-Za-z])[kK](?:Ω|[Oo]hm)\s*/\s*(?:sq|□)(?![A-Za-z])")),
    ("surface_resistivity", "milliohm/sq", re.compile(r"(?<![A-Za-z])m(?:Ω|[Oo]hm)\s*/\s*(?:sq|□)(?![A-Za-z])")),
    ("surface_resistivity", "ohm/sq", re.compile(r"(?i)(?<![A-Za-z])(?:Ω|ohm)\s*/\s*(?:sq|□)(?![A-Za-z])")),
    # Frequency
    ("frequency", "ghz", re.compile(r"(?i)(?<![A-Za-z])GHz(?![A-Za-z])")),
    ("frequency", "mhz", re.compile(r"(?i)(?<![A-Za-z])MHz(?![A-Za-z])")),
    ("frequency", "khz", re.compile(r"(?i)(?<![A-Za-z])kHz(?![A-Za-z])")),
    ("frequency", "hz", re.compile(r"(?i)(?<![A-Za-z])Hz(?![A-Za-z])")),
    # Density
    (
        "density",
        "g/cm3",
        re.compile(r"(?i)(?<![A-Za-z])(?:g\s*/\s*cm\^?3|g\s*/\s*cc|g\s*[·*]?\s*cm\^?-?3)(?![A-Za-z0-9])"),
    ),
    ("density", "kg/m3", re.compile(r"(?i)(?<![A-Za-z])kg\s*/\s*m\^?3(?![A-Za-z0-9])")),
    # CTE (match before temperature so /K never triggers Kelvin!)
    ("cte", "1e-6/k", re.compile(r"(?i)(?<![A-Za-z])(?:ppm|10\^-6|1e-6)\s*/\s*(?:°\s*)?[CK](?![A-Za-z])|ppm\s*/\s*deg\s*C(?![A-Za-z])")),
    ("cte", "1e-5/k", re.compile(r"(?i)(?<![A-Za-z])(?:10\^-5|1e-5)\s*/\s*(?:°\s*)?[CK](?![A-Za-z])")),
    ("cte", "1e-4/k", re.compile(r"(?i)(?<![A-Za-z])(?:10\^-4|1e-4)\s*/\s*(?:°\s*)?[CK](?![A-Za-z])")),
    # Temperature
    ("temperature", "degc", re.compile(r"(?i)(?:°\s*C|deg\s*C(?![A-Za-z]))")),
    ("temperature", "degf", re.compile(r"(?i)(?:°\s*F|deg\s*F(?![A-Za-z]))")),
    ("temperature", "k", re.compile(r"(?:°\s*K|\(\s*K\s*\)|\[\s*K\s*\]|(?<=\d)\s*K(?![A-Za-z/]))")),
    # Volume resistivity (prefixed FIRST, case-sensitive for m vs M, masked!)
    ("volume_resistivity", "tohm*cm", re.compile(r"(?<![A-Za-z])T(?:Ω|[Oo]hm)[\s*\-]*cm(?![A-Za-z])")),
    ("volume_resistivity", "gohm*cm", re.compile(r"(?<![A-Za-z])G(?:Ω|[Oo]hm)[\s*\-]*cm(?![A-Za-z])")),
    ("volume_resistivity", "mohm*cm", re.compile(r"(?<![A-Za-z])M(?:Ω|[Oo]hm)[\s*\-]*cm(?![A-Za-z])")),
    ("volume_resistivity", "kohm*cm", re.compile(r"(?<![A-Za-z])[kK](?:Ω|[Oo]hm)[\s*\-]*cm(?![A-Za-z])")),
    ("volume_resistivity", "milliohm*cm", re.compile(r"(?<![A-Za-z])m(?:Ω|[Oo]hm)[\s*\-]*cm(?![A-Za-z])")),
    ("volume_resistivity", "ohm*cm", re.compile(r"(?i)(?<![A-Za-z])(?:Ω|ohm)[\s*\-]*cm(?![A-Za-z])")),
    ("volume_resistivity", "tohm*m", re.compile(r"(?<![A-Za-z])T(?:Ω|[Oo]hm)[\s*\-]*m(?![A-Za-z0-9])")),
    ("volume_resistivity", "gohm*m", re.compile(r"(?<![A-Za-z])G(?:Ω|[Oo]hm)[\s*\-]*m(?![A-Za-z0-9])")),
    ("volume_resistivity", "mohm*m", re.compile(r"(?<![A-Za-z])M(?:Ω|[Oo]hm)[\s*\-]*m(?![A-Za-z0-9])")),
    ("volume_resistivity", "kohm*m", re.compile(r"(?<![A-Za-z])[kK](?:Ω|[Oo]hm)[\s*\-]*m(?![A-Za-z0-9])")),
    ("volume_resistivity", "milliohm*m", re.compile(r"(?<![A-Za-z])m(?:Ω|[Oo]hm)[\s*\-]*m(?![A-Za-z0-9])")),
    ("volume_resistivity", "ohm*m", re.compile(r"(?i)(?<![A-Za-z])(?:Ω|ohm)[\s*\-]*m(?![A-Za-z0-9])")),
    # Percentage basis (wt% vs vol%)
    ("percent_basis", "wt%", re.compile(r"(?i)(?:wt\.?\s*%|%\s*wt(?![A-Za-z]))")),
    ("percent_basis", "vol%", re.compile(r"(?i)(?:vol\.?\s*%|%\s*vol(?![A-Za-z]))")),
    # Mold shrinkage
    ("shrinkage", "mm/mm", re.compile(r"(?i)(?<![A-Za-z])mm\s*/\s*mm(?![A-Za-z])")),
)


class VerifierReport(BaseModel):
    """Serializable detail stored in ``verifier_report_json``."""

    model_config = ConfigDict(extra="ignore")

    passed: bool
    is_safe_deferral: bool
    reason_codes: list[str] = Field(default_factory=list)
    value_role: ValueRole = "typical"
    grade_id: str | None = None
    checks: dict[str, Any] = Field(default_factory=dict)


class VerifiedPropertyDraft(BaseModel):
    """One property row after checks 1A/1B/2/3, shaped for ``material_properties``."""

    model_config = ConfigDict(extra="ignore")

    doc_id: str | None = None
    block_id: str | None = None
    grade_id: str | None = None
    canonical_grade: str | None = None
    property_category: str | None = None
    property_name_std: str | None = None
    property_name_raw: str | None = None
    value_role: ValueRole = "typical"
    raw_value_str: str | None = None
    raw_unit: str | None = None
    value_relation: ValueRelation = "exact"
    si_lower: float | None = None
    si_lower_inclusive: bool = True
    si_upper: float | None = None
    si_upper_inclusive: bool = True
    is_approximate: bool = False
    si_unit: str | None = None
    enum_value_std: str | None = None
    test_standard_raw: str | None = None
    test_standard_family: str | None = None
    specimen_code: str | None = None
    condition_state: ConditionState = "unspecified"
    condition_temp_c: float | None = None
    condition_humidity_pct: float | None = None
    condition_frequency_hz: float | None = None
    condition_thickness_mm: float | None = None
    condition_load_mpa: float | None = None
    condition_load_kg: float | None = None
    condition_direction: str | None = None
    condition_extra_json: dict[str, Any] = Field(default_factory=dict)
    source_row_idx: int | None = None
    source_col_idx: int | None = None
    bound_col_header: str | None = None
    bound_footnote_markers: list[str] = Field(default_factory=list)
    condition_provenance_json: dict[str, str] = Field(default_factory=dict)
    evidence_quote: str | None = None
    evidence_page: int | None = None
    evidence_bbox: Any = None
    trust_level: Literal["model_extracted"] = "model_extracted"
    review_status: ReviewStatus = "pending_review"
    conflict_group_id: str | None = None
    is_safe_deferral: bool = False
    reason_codes: list[str] = Field(default_factory=list)
    verifier_report_json: dict[str, Any] = Field(default_factory=dict)
    llm_self_note: str | None = None
    extraction_meta_json: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Norm:
    ok: bool
    value_relation: ValueRelation
    si_lower: float | None
    si_upper: float | None
    si_lower_inclusive: bool
    si_upper_inclusive: bool
    is_approximate: bool
    si_unit: str | None
    enum_value_std: str | None
    property_category: str | None
    test_standard_family: str | None
    specimen_code: str | None
    si_mean: float | None = None
    si_sd: float | None = None


@dataclass(frozen=True, slots=True)
class _GradeChoice:
    grade_id: str | None
    canonical_grade: str | None
    reasons: tuple[str, ...]


def verify_extracted_candidate(
    candidate: ExtractedPropertyCandidate,
    block: ParsedBlockDraft,
    doc_context: DocumentGradeContext,
    grade_store: GradeStore,
    *,
    allow_auto_approve_min_max: bool = False,
    allow_paper_plus_minus: bool = False,
    doc_type: str | None = None,
) -> VerifiedPropertyDraft:
    """Run checks 1A, 1B, 2, and 3 on one candidate.

    A headerless table is a safe deferral and is not auto-approved. ``min`` and
    ``max`` stay in ``pending_review`` unless ``allow_auto_approve_min_max``.
    ``mean ± sd`` stays ``plus_minus_unsupported`` unless
    ``allow_paper_plus_minus=True`` and the document is an academic ``PAPER``.
    """

    if _is_headerless_table(block):
        return _headerless_from_candidate(candidate, block)
    return _verify_loaded(
        candidate,
        block,
        doc_context,
        grade_store,
        allow_auto_approve_min_max=allow_auto_approve_min_max,
        allow_paper_plus_minus=allow_paper_plus_minus,
        doc_type=doc_type,
    )


def verify_block_extraction(
    extraction: BlockExtractionResult,
    block: ParsedBlockDraft,
    doc_context: DocumentGradeContext,
    grade_store: GradeStore,
    *,
    allow_auto_approve_min_max: bool = False,
    allow_paper_plus_minus: bool = False,
    doc_type: str | None = None,
) -> list[VerifiedPropertyDraft]:
    """Verify every candidate. An empty headerless extraction yields one deferral."""

    headerless = _is_headerless_table(block) or extraction.safe_deferral
    if headerless and not extraction.candidates:
        return [_headerless_placeholder(block, extraction)]
    drafts: list[VerifiedPropertyDraft] = []
    for candidate in extraction.candidates:
        draft = verify_extracted_candidate(
            candidate,
            block,
            doc_context,
            grade_store,
            allow_auto_approve_min_max=allow_auto_approve_min_max,
            allow_paper_plus_minus=allow_paper_plus_minus,
            doc_type=doc_type,
        )
        if extraction.extraction_meta_json:
            draft = draft.model_copy(
                update={"extraction_meta_json": dict(extraction.extraction_meta_json)}
            )
        drafts.append(draft)
    return drafts


def _effective_allow_plus_minus(
    doc_context: DocumentGradeContext,
    *,
    allow_paper_plus_minus: bool,
    doc_type: str | None,
) -> bool:
    """Never enable ``mean ± sd`` admission for commercial TDS documents."""

    if not allow_paper_plus_minus:
        return False
    if doc_type is not None:
        return doc_type.strip().upper() == "PAPER"
    return bool(doc_context.allow_sample_codes)


def _verify_loaded(
    candidate: ExtractedPropertyCandidate,
    block: ParsedBlockDraft,
    doc_context: DocumentGradeContext,
    grade_store: GradeStore,
    *,
    allow_auto_approve_min_max: bool,
    allow_paper_plus_minus: bool,
    doc_type: str | None,
) -> VerifiedPropertyDraft:
    grid = block.table_grid_json or {}
    cell, coordinate_reasons = _locate_cell(candidate, block, grid)
    is_table = str(block.block_type).lower() == "table"
    dual_entry = (
        _dual_state_entry_for_cell(cell, grid, candidate.source_row_idx, candidate.source_col_idx)
        if (cell is not None and is_table)
        else None
    )
    dual_split = _verified_dual_state_split(candidate, dual_entry)
    value_reasons: list[str] = []
    if cell is not None and not _value_in_cell(
        candidate.raw_value_str,
        str(cell.get("text") or ""),
        dual_half_value=dual_split[1] if dual_split is not None else None,
    ):
        value_reasons.append("cell_value_mismatch")

    col_headers = _texts(cell.get("col_headers") if cell else None)
    row_headers = _texts(cell.get("row_headers") if cell else None)
    cell_text = str(cell.get("text") or "") if cell else ""
    if cell is None:
        role: ValueRole = "typical"
        role_reasons: list[str] = []
        state: ConditionState = "unspecified"
        state_reasons: list[str] = []
        grade = _GradeChoice(None, None, ())
    else:
        role, role_reasons = _resolve_role(
            col_headers,
            row_headers,
            cell_text,
            candidate.value_role,
            allow_auto_approve_min_max=allow_auto_approve_min_max,
        )
        state, state_reasons = _resolve_state(
            candidate.condition_state,
            col_headers,
            allow_dual_state_split=dual_split is not None,
        )
        if dual_entry is not None and dual_entry.get("is_ocr_suspect"):
            state_reasons.append("dual_state_ocr_suspect")
        grade = _resolve_grade(
            candidate,
            col_headers,
            row_headers,
            doc_context,
            grade_store,
            table=is_table,
        )

    resolved_load_kg, resolved_direction = _resolve_extra_conditions(
        candidate,
        cell,
        grid,
        block,
    )
    provenance, condition_reasons = _check_conditions(
        candidate,
        state,
        cell,
        grid,
        block,
        resolved_load_kg=resolved_load_kg,
        resolved_direction=resolved_direction,
    )
    effective_plus_minus = _effective_allow_plus_minus(
        doc_context,
        allow_paper_plus_minus=allow_paper_plus_minus,
        doc_type=doc_type,
    )
    resolved_family: str | None = None
    if grade.grade_id is not None and callable(getattr(grade_store, "get", None)):
        grade_record = grade_store.get(grade.grade_id)
        if grade_record is not None and getattr(grade_record, "polymer_family", None):
            resolved_family = str(grade_record.polymer_family).strip() or None
    if not resolved_family or resolved_family.upper() == "MULTI":
        doc_fam = getattr(doc_context, "polymer_family", None)
        if doc_fam and str(doc_fam).strip():
            resolved_family = str(doc_fam).strip()
    row_context, caption_context = _scientific_contexts(
        candidate,
        None,
        col_headers=col_headers,
        row_headers=row_headers,
        cell_text=cell_text,
        grid=grid,
        block=block,
    )
    norm, norm_reasons = _normalize(
        candidate,
        allow_plus_minus=effective_plus_minus,
        polymer_family=resolved_family,
        row_context=row_context,
        caption_context=caption_context,
    )
    unit_mismatch_reasons = _check_source_unit_consistency(
        candidate,
        cell,
        grid,
        block,
    )
    mandatory_reasons = _mandatory(candidate, resolved_load_kg=resolved_load_kg)
    science_reasons = _check_scientific_gates(
        candidate,
        norm,
        col_headers=col_headers,
        row_headers=row_headers,
        cell_text=cell_text,
        grid=grid,
        block=block,
        resolved_family=resolved_family,
    )
    check_1a = _dedupe(
        [*coordinate_reasons, *value_reasons, *role_reasons, *state_reasons, *grade.reasons]
    )
    check_1b = _dedupe(condition_reasons)
    check_2 = _dedupe([*norm_reasons, *unit_mismatch_reasons])
    check_3 = _dedupe(mandatory_reasons)
    science_checked = _dedupe(science_reasons)
    reasons = _dedupe([*check_1a, *check_1b, *check_2, *check_3, *science_checked])
    admits = _admits(reasons, grade.grade_id, role, norm)
    if not admits and not reasons:
        reasons = [_fallback_reason(grade.grade_id, role, norm)]
    is_safe = bool(reasons) and set(reasons) <= _SAFE_REASONS
    status: ReviewStatus = "auto_approved" if admits else "pending_review"
    report = VerifierReport(
        passed=status == "auto_approved",
        is_safe_deferral=is_safe,
        reason_codes=reasons,
        value_role=role,
        grade_id=grade.grade_id,
        checks={
            "1A": {"ok": not check_1a, "reasons": check_1a},
            "1B": {
                "ok": not check_1b,
                "reasons": check_1b,
                "provenance": provenance,
            },
            "2": {"ok": not check_2, "reasons": check_2},
            "3": {"ok": not check_3, "reasons": check_3},
            "science": {"ok": not science_checked, "reasons": science_checked},
            "allow_auto_approve_min_max": allow_auto_approve_min_max,
            "allow_paper_plus_minus": effective_plus_minus,
        },
    )
    quote = cell_text if cell is not None and str(block.block_type).lower() == "table" else None
    if not quote:
        quote = candidate.evidence_quote
    markers = (
        _exclusive_markers(grid, candidate.source_row_idx, candidate.source_col_idx)
        if cell is not None and str(block.block_type).lower() == "table"
        else []
    )
    cell_bbox = (
        cell.get("bbox")
        if cell is not None and isinstance(cell.get("bbox"), (list, dict)) and cell.get("bbox")
        else None
    )
    evidence_bbox = cell_bbox if cell_bbox is not None else (list(block.bbox) if block.bbox else None)
    header = " | ".join(col_headers) if col_headers else None
    return _draft_from_parts(
        candidate,
        block,
        grade_id=grade.grade_id,
        canonical_grade=grade.canonical_grade,
        role=role,
        state=state,
        norm=norm,
        status=status,
        is_safe=is_safe,
        reasons=reasons,
        provenance=provenance,
        evidence_quote=quote,
        evidence_bbox=evidence_bbox,
        bound_col_header=header,
        markers=markers,
        report=report,
        condition_load_kg=resolved_load_kg,
        condition_direction=resolved_direction,
    )


def _is_headerless_table(block: ParsedBlockDraft) -> bool:
    if str(block.block_type).lower() != "table":
        return False
    if block.safe_deferral:
        return True
    grid = block.table_grid_json or {}
    return not bool(grid.get("has_valid_header"))


def _headerless_from_candidate(
    candidate: ExtractedPropertyCandidate,
    block: ParsedBlockDraft,
) -> VerifiedPropertyDraft:
    report = _headerless_report()
    return VerifiedPropertyDraft(
        doc_id=block.doc_id,
        block_id=block.block_id,
        property_name_std=candidate.property_name_std or None,
        property_name_raw=candidate.property_name_raw,
        value_role="typical",
        raw_value_str=candidate.raw_value_str or None,
        raw_unit=candidate.raw_unit,
        value_relation="exact",
        condition_state="unspecified",
        source_row_idx=candidate.source_row_idx,
        source_col_idx=candidate.source_col_idx,
        evidence_page=_page(candidate, block),
        trust_level="model_extracted",
        review_status="pending_review",
        conflict_group_id=None,
        is_safe_deferral=True,
        reason_codes=["headerless_table_unmerged"],
        verifier_report_json=report.model_dump(),
        llm_self_note=candidate.llm_self_note,
    )


def _headerless_placeholder(
    block: ParsedBlockDraft,
    extraction: BlockExtractionResult,
) -> VerifiedPropertyDraft:
    report = _headerless_report()
    return VerifiedPropertyDraft(
        doc_id=block.doc_id,
        block_id=block.block_id or extraction.block_id,
        value_role="typical",
        value_relation="exact",
        evidence_page=block.page_no if block.page_no >= 1 else None,
        trust_level="model_extracted",
        review_status="pending_review",
        conflict_group_id=None,
        is_safe_deferral=True,
        reason_codes=["headerless_table_unmerged"],
        verifier_report_json=report.model_dump(),
        extraction_meta_json=dict(extraction.extraction_meta_json),
    )


def _headerless_report() -> VerifierReport:
    return VerifierReport(
        passed=False,
        is_safe_deferral=True,
        reason_codes=["headerless_table_unmerged"],
        value_role="typical",
        checks={"1A": {"ok": False, "reasons": ["headerless_table_unmerged"]}},
    )


def _locate_cell(
    candidate: ExtractedPropertyCandidate,
    block: ParsedBlockDraft,
    grid: dict[str, Any],
) -> tuple[dict[str, Any] | None, list[str]]:
    if str(block.block_type).lower() != "table":
        return {
            "text": block.content_text or "",
            "row_headers": [],
            "col_headers": [],
            "footnote_markers": [],
        }, []
    row = candidate.source_row_idx
    col = candidate.source_col_idx
    if row is None or col is None:
        return None, ["missing_cell_coordinate"]
    cells = grid.get("cells") or []
    header_count = int(grid.get("header_row_count") or 0)
    if (
        row < header_count
        or row >= len(cells)
        or col < 0
        or col >= len(cells[row])
    ):
        return None, ["invalid_cell_coordinate"]
    cell = cells[row][col]
    if not isinstance(cell, dict):
        return None, ["invalid_cell_coordinate"]
    return cell, []


def _dual_state_entry_for_cell(
    cell: dict[str, Any] | None,
    grid: dict[str, Any],
    row: int | None,
    col: int | None,
) -> dict[str, Any] | None:
    if cell is not None and isinstance(cell.get("dual_state"), dict):
        return cell["dual_state"]
    if row is None or col is None:
        return None
    for entry in grid.get("dual_state_slash_values") or ():
        if (
            isinstance(entry, dict)
            and entry.get("row_idx") == row
            and entry.get("col_idx") == col
        ):
            return entry
    return None


def _verified_dual_state_split(
    candidate: ExtractedPropertyCandidate,
    dual_entry: dict[str, Any] | None,
) -> tuple[ConditionState, str] | None:
    if dual_entry is None or dual_entry.get("is_ocr_suspect"):
        return None
    declared_split = str(getattr(candidate, "dual_state_split", None) or "").strip().casefold()
    declared_state = _canonicalize_state(candidate.condition_state)
    if declared_split not in {"dry", "conditioned"} or declared_state != declared_split:
        return None
    half_key = "dry" if declared_split == "dry" else "cond"
    expected = str(dual_entry.get(half_key) or "").strip()
    if not expected:
        return None
    if _match_text(candidate.raw_value_str) != _match_text(expected):
        return None
    return declared_split, expected  # type: ignore[return-value]


def _value_in_cell(
    raw: str,
    cell_text: str,
    *,
    dual_half_value: str | None = None,
) -> bool:
    raw_n = _match_text(raw)
    if dual_half_value is not None and raw_n and raw_n == _match_text(dual_half_value):
        return True
    cell_n = _match_text(cell_text)
    if not raw_n or not cell_n or not _bounded_contains(raw_n, cell_n):
        return False
    if _PLUS_MINUS_RE.search(cell_n) and not _PLUS_MINUS_RE.search(raw_n):
        return False
    dropped_interval = _BRACKET_INTERVAL_RE.search(cell_n) and not _BRACKET_INTERVAL_RE.search(
        raw_n
    )
    return not dropped_interval


def _match_text(text: str) -> str:
    """Normalize dashes, LaTeX ``\\pm``, ``+/-``, and whitespace around ``±``."""

    cleaned = text.replace("−", "-").replace("–", "-").replace("—", "-").replace("～", "~")
    cleaned = cleaned.replace("\\pm", "±")
    cleaned = re.sub(r"\+\s*/\s*-", "±", cleaned)
    wrapped = _OUTER_MATH_RE.fullmatch(cleaned.strip())
    if wrapped is not None:
        cleaned = wrapped.group(1)
    cleaned = " ".join(cleaned.split())
    return re.sub(r"\s*±\s*", "±", cleaned)


def _bounded_contains(needle: str, haystack: str) -> bool:
    pattern = re.escape(needle)
    if needle[0].isdigit():
        pattern = rf"(?<!\d){pattern}"
    if needle[-1].isdigit():
        pattern = rf"{pattern}(?!\d)(?!\.\d)"
    return re.search(pattern, haystack) is not None


def _resolve_role(
    col_headers: list[str],
    row_headers: list[str],
    cell_text: str,
    declared_raw: str | None,
    *,
    allow_auto_approve_min_max: bool,
) -> tuple[ValueRole, list[str]]:
    found = _roles_in(*col_headers, *row_headers, cell_text)
    declared = _DECLARED_ROLES.get((declared_raw or "").strip().casefold())
    if len(found) > 1:
        return "unspecified", ["value_role_header_contradiction"]
    if len(found) == 1:
        role = found[0]
        if declared is not None and declared != role:
            return "unspecified", ["value_role_header_contradiction"]
        if role in {"min", "max"} and not allow_auto_approve_min_max:
            return role, ["min_max_requires_review"]  # type: ignore[return-value]
        return role, []  # type: ignore[return-value]
    return "typical", []


def _roles_in(*texts: str) -> list[str]:
    found: list[str] = []
    for text in texts:
        if not text:
            continue
        cleaned_for_min = _MIN_DURATION_CONTEXT_RE.sub(
            " ",
            _MIN_RATE_UNIT_RE.sub(" ", text),
        )
        for role, pattern in _ROLE_PATTERNS:
            target = cleaned_for_min if role == "min" else text
            if role not in found and pattern.search(target):
                found.append(role)
    return found


def _resolve_state(
    raw_state: str | None,
    col_headers: list[str],
    *,
    allow_dual_state_split: bool = False,
) -> tuple[ConditionState, list[str]]:
    header_states = _header_states(col_headers)
    declared = _canonicalize_state(raw_state)
    reasons: list[str] = []
    if declared is None:
        reasons.append("invalid_condition_state")
        declared = "unspecified"
    state: ConditionState = declared
    if allow_dual_state_split and state in {"dry", "conditioned"}:
        return state, reasons
    if len(header_states) > 1:
        reasons.append("condition_state_header_mismatch")
    elif len(header_states) == 1:
        header_state = header_states[0]
        if state == "unspecified":
            state = header_state
        elif state != header_state:
            reasons.append("condition_state_header_mismatch")
    return state, reasons


def _header_states(col_headers: list[str]) -> list[ConditionState]:
    found: list[ConditionState] = []
    for text in col_headers:
        if _DRY_RE.search(text) and "dry" not in found:
            found.append("dry")
        if _COND_RE.search(text) and "conditioned" not in found:
            found.append("conditioned")
    return found


def _canonicalize_state(value: str | None) -> ConditionState | None:
    if value is None:
        return "unspecified"
    text = str(value).strip().casefold()
    if text in {"", "unspecified", "none", "null"}:
        return "unspecified"
    if text in _DRY_STATES or text.startswith("dry"):
        return "dry"
    if text in _COND_STATES:
        return "conditioned"
    return None


def _resolve_grade(
    candidate: ExtractedPropertyCandidate,
    col_headers: list[str],
    row_headers: list[str],
    doc_context: DocumentGradeContext,
    grade_store: GradeStore,
    *,
    table: bool,
) -> _GradeChoice:
    if not table:
        return _resolve_text_grade(candidate, doc_context, grade_store)
    column, column_conflict = _resolve_headers(
        _grade_authority_headers(col_headers),
        doc_context,
        grade_store,
    )
    if column_conflict:
        return _GradeChoice(None, None, ("grade_header_contradiction",))
    if _is_specific_grade(column):
        return _agree_with_header(candidate, column, doc_context, grade_store)
    row, row_conflict = _resolve_headers(
        _grade_authority_headers(row_headers),
        doc_context,
        grade_store,
    )
    if row_conflict:
        return _GradeChoice(None, None, ("grade_header_contradiction",))
    if _is_specific_grade(row):
        return _agree_with_header(candidate, row, doc_context, grade_store)
    if doc_context.is_single_grade_table:
        if column.resolved and column.grade_id is not None:
            return _agree_with_header(candidate, column, doc_context, grade_store)
        bound = resolve_or_create_grade_id(None, doc_context, grade_store)
        if bound.resolved and bound.grade_id is not None:
            return _agree_with_header(candidate, bound, doc_context, grade_store)
    return _GradeChoice(None, None, ("unresolved_grade",))


def _resolve_text_grade(
    candidate: ExtractedPropertyCandidate,
    doc_context: DocumentGradeContext,
    grade_store: GradeStore,
) -> _GradeChoice:
    if candidate.grade_raw:
        resolved = resolve_or_create_grade_id(candidate.grade_raw, doc_context, grade_store)
    elif doc_context.is_single_grade_table:
        resolved = resolve_or_create_grade_id(None, doc_context, grade_store)
    else:
        return _GradeChoice(None, None, ("unresolved_grade",))
    if not resolved.resolved or resolved.grade_id is None:
        return _GradeChoice(None, None, ("unresolved_grade",))
    return _GradeChoice(resolved.grade_id, resolved.canonical_grade, ())


def _agree_with_header(
    candidate: ExtractedPropertyCandidate,
    header: GradeResolution,
    doc_context: DocumentGradeContext,
    grade_store: GradeStore,
) -> _GradeChoice:
    reasons: list[str] = []
    if candidate.grade_raw:
        other = resolve_or_create_grade_id(candidate.grade_raw, doc_context, grade_store)
        disagrees = (other.resolved and other.grade_id != header.grade_id) or (
            not other.resolved and _looks_like_grade(candidate.grade_raw)
        )
        if disagrees:
            reasons.append("grade_header_mismatch")
    return _GradeChoice(header.grade_id, header.canonical_grade, tuple(reasons))


def _is_specific_grade(item: GradeResolution) -> bool:
    return bool(item.resolved and item.grade_id and item.match_kind != "generic_column")


def _grade_authority_headers(headers: list[str]) -> list[str]:
    """Drop measured-property headings so they cannot impersonate a grade.

    ``Tensile Strength (MPa)`` and ``UL-94 (3.2 mm)`` name a property. A grade
    code such as ``70G30HSL`` stays even when a unit is written beside it.
    """

    return [header for header in headers if not _is_measurement_header(header)]


def _is_measurement_header(header: str) -> bool:
    if _GRADE_CODE_RE.search(header):
        return False
    return _MEASUREMENT_RE.search(header) is not None


def _resolve_headers(
    col_headers: list[str],
    doc_context: DocumentGradeContext,
    grade_store: GradeStore,
) -> tuple[GradeResolution, bool]:
    cleaned = [header for header in col_headers if clean_grade_surface(header)]
    if not cleaned:
        return resolve_or_create_grade_id(None, doc_context, grade_store), False
    resolutions = [
        resolve_or_create_grade_id(header, doc_context, grade_store) for header in cleaned
    ]
    specific = [
        item
        for item in resolutions
        if item.resolved and item.match_kind != "generic_column"
    ]
    if specific:
        ids = {item.grade_id for item in specific}
        if len(ids) > 1:
            return specific[-1], True
        return specific[-1], False
    generic = [item for item in resolutions if item.resolved]
    if generic:
        return generic[-1], False
    return resolutions[-1], False


def _looks_like_grade(raw: str) -> bool:
    for token in extract_exact_tokens(clean_grade_surface(raw)):
        if any(char.isdigit() for char in token) and any(char.isalpha() for char in token):
            return True
    return False


def _extract_candidate_load_kg(candidate: ExtractedPropertyCandidate) -> float | None:
    raw = getattr(candidate, "condition_load_kg", None)
    if raw is None and isinstance(candidate.condition_extra_json, dict):
        raw = candidate.condition_extra_json.get("load_kg")
    if raw is None:
        return None
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return None
    return val if val > 0 else None


def _extract_candidate_direction(candidate: ExtractedPropertyCandidate) -> str | None:
    raw = getattr(candidate, "condition_direction", None)
    if raw is None and isinstance(candidate.condition_extra_json, dict):
        raw = candidate.condition_extra_json.get("direction")
    if raw is None:
        return None
    text = str(raw).strip().upper()
    return text if text in _VALID_DIRECTIONS else None


def _match_directions_in_text(text: str) -> set[str]:
    """Return canonical direction codes found in ``text``, excluding postal addresses like ', MD'."""

    if not text:
        return set()
    cleaned = _ADDRESS_MD_RE.sub(" ", text)
    found: set[str] = set()
    if _DIR_MD_RE.search(cleaned):
        found.add("MD")
    if _DIR_TD_RE.search(cleaned):
        found.add("TD")
    if _DIR_ISO_RE.search(cleaned):
        found.add("ISO")
    if _DIR_IN_PLANE_RE.search(cleaned):
        found.add("IN_PLANE")
    if _DIR_THROUGH_PLANE_RE.search(cleaned):
        found.add("THROUGH_PLANE")
    return found


def _resolve_extra_conditions(
    candidate: ExtractedPropertyCandidate,
    cell: dict[str, Any] | None,
    grid: dict[str, Any],
    block: ParsedBlockDraft,
) -> tuple[float | None, str | None]:
    load_kg = _extract_candidate_load_kg(candidate)
    direction = _extract_candidate_direction(candidate)
    if cell is None:
        return load_kg, direction
    table = str(block.block_type).lower() == "table"
    exclusive = (
        _exclusive_markers(grid, candidate.source_row_idx, candidate.source_col_idx)
        if table
        else []
    )
    sources = _whitelist_sources(
        cell,
        grid,
        exclusive,
        table,
        candidate.source_row_idx,
        candidate.source_col_idx,
        plaintext_kv_label_text=getattr(candidate, "plaintext_kv_label_text", None),
    )
    if load_kg is None and candidate.property_name_std == "melt_flow_rate":
        found_loads: list[float] = []
        for _label, text in sources:
            for match in _LOAD_KG_EXTRACT_RE.finditer(text):
                val = float(match.group(1))
                if val > 0 and not any(_close(val, existing) for existing in found_loads):
                    found_loads.append(val)
        if len(found_loads) == 1:
            load_kg = found_loads[0]
    if direction is None and candidate.property_name_std in {
        "mold_shrinkage",
        "thermal_conductivity",
    }:
        found_dirs: set[str] = set()
        for _label, text in sources:
            found_dirs.update(_match_directions_in_text(text))
        if len(found_dirs) == 1:
            direction = next(iter(found_dirs))
    return load_kg, direction


def _check_conditions(
    candidate: ExtractedPropertyCandidate,
    state: ConditionState,
    cell: dict[str, Any] | None,
    grid: dict[str, Any],
    block: ParsedBlockDraft,
    *,
    resolved_load_kg: float | None = None,
    resolved_direction: str | None = None,
) -> tuple[dict[str, str], list[str]]:
    if cell is None:
        return {}, []
    table = str(block.block_type).lower() == "table"
    exclusive = (
        _exclusive_markers(grid, candidate.source_row_idx, candidate.source_col_idx)
        if table
        else []
    )
    sources = _whitelist_sources(
        cell,
        grid,
        exclusive,
        table,
        candidate.source_row_idx,
        candidate.source_col_idx,
        plaintext_kv_label_text=getattr(candidate, "plaintext_kv_label_text", None),
    )
    others = _other_footnotes(grid, exclusive) if table else []
    caption = block.caption or ""
    provenance: dict[str, str] = {}
    reasons: list[str] = []
    for name, kind, value in _condition_fields(
        candidate, state, resolved_load_kg=resolved_load_kg
    ):
        label = _find_source(kind, value, sources)
        if label is not None:
            provenance[name] = label
            continue
        if _find_source(kind, value, others) is not None:
            reasons.append("unrelated_footnote_leak")
            continue
        if caption and _evidence_matches(kind, value, caption):
            reasons.append("table_caption_condition_deferred")
            continue
        reasons.append("ungrounded_condition")
    if resolved_direction is not None:
        matched_label: str | None = None
        other_dirs: set[str] = set()
        for label, text in sources:
            found = _match_directions_in_text(text)
            if resolved_direction in found and matched_label is None:
                matched_label = label
            other_dirs.update(found - {resolved_direction})
        declared = _extract_candidate_direction(candidate)
        if matched_label is not None:
            provenance["condition_direction"] = matched_label
        elif declared is not None:
            if other_dirs:
                reasons.append("condition_direction_mismatch")
            else:
                reasons.append("condition_direction_unverified")
    return provenance, reasons


def _condition_fields(
    candidate: ExtractedPropertyCandidate,
    state: ConditionState,
    *,
    resolved_load_kg: float | None = None,
) -> list[tuple[str, str, Any]]:
    fields: list[tuple[str, str, Any]] = []
    if candidate.condition_temp_c is not None:
        fields.append(("condition_temp_c", "temp", candidate.condition_temp_c))
    if candidate.condition_humidity_pct is not None:
        fields.append(("condition_humidity_pct", "humidity", candidate.condition_humidity_pct))
    if candidate.condition_load_mpa is not None:
        fields.append(("condition_load_mpa", "load", candidate.condition_load_mpa))
    if resolved_load_kg is not None:
        fields.append(("condition_load_kg", "load_kg", resolved_load_kg))
    if candidate.condition_thickness_mm is not None:
        fields.append(("condition_thickness_mm", "thickness", candidate.condition_thickness_mm))
    if candidate.condition_frequency_hz is not None:
        fields.append(("condition_frequency_hz", "frequency", candidate.condition_frequency_hz))
    if state != "unspecified":
        fields.append(("condition_state", "state", state))
    if candidate.test_standard_raw:
        fields.append(("test_standard_raw", "standard", candidate.test_standard_raw))
    return fields


def _row_metadata_cells(
    grid: dict[str, Any],
    row: int | None,
    col: int | None,
) -> list[dict[str, Any]]:
    """Same-row condition, method, standard, and unit cells. Grade columns stay out."""

    cells = grid.get("cells") or []
    if row is None or col is None or row < 0 or row >= len(cells):
        return []
    row_cells = cells[row]
    if col < 0 or col >= len(row_cells):
        return []
    found: list[dict[str, Any]] = []
    for index, sibling in enumerate(row_cells):
        if index == col or not isinstance(sibling, dict):
            continue
        labels = {
            header.strip().casefold()
            for header in _texts(sibling.get("col_headers"))
            if header.strip()
        }
        if labels & _ROW_METADATA_COL_LABELS:
            found.append(sibling)
    return found


def _adhesive_row_context_sources(
    cell: dict[str, Any],
    grid: dict[str, Any],
    row: int | None,
) -> list[tuple[str, str]]:
    """Explicitly scoped adhesive mix/cure provenance from ``adhesive_mix_cure_scope`` only."""

    ctx: dict[str, Any] | None = None
    raw_cell_ctx = cell.get("row_condition_context")
    if isinstance(raw_cell_ctx, dict) and raw_cell_ctx.get("adapter") == "adhesive_mix_cure_scope":
        ctx = raw_cell_ctx
    elif row is not None:
        for entry in grid.get("row_condition_contexts") or ():
            if (
                isinstance(entry, dict)
                and entry.get("row_idx") == row
                and entry.get("adapter") == "adhesive_mix_cure_scope"
            ):
                ctx = entry
                break
    if ctx is None:
        return []
    out: list[tuple[str, str]] = []
    mix_wt = str(ctx.get("mix_ratio_by_weight") or "").strip()
    if mix_wt:
        out.append(("adhesive_mix_ratio", f"mix ratio by weight {mix_wt}"))
    cure_sched = str(ctx.get("cure_schedule") or "").strip()
    if cure_sched:
        out.append(("adhesive_cure_schedule", f"Cure: {cure_sched}"))
    return out


def _whitelist_sources(
    cell: dict[str, Any],
    grid: dict[str, Any],
    exclusive: list[str],
    table: bool,
    row: int | None = None,
    col: int | None = None,
    *,
    plaintext_kv_label_text: str | None = None,
) -> list[tuple[str, str]]:
    sources: list[tuple[str, str]] = []
    text = str(cell.get("text") or "")
    if text:
        sources.append(("cell", text))
    row_headers = _texts(cell.get("row_headers"))
    if row_headers:
        sources.append(("row_header", "\n".join(row_headers)))
    col_headers = _texts(cell.get("col_headers"))
    if col_headers:
        sources.append(("col_header", "\n".join(col_headers)))
    if table:
        sources.extend(_footnote_sources(grid, exclusive))
        for sibling in _row_metadata_cells(grid, row, col):
            sibling_text = str(sibling.get("text") or "").strip()
            if sibling_text:
                sources.append(("row_metadata", sibling_text))
        sources.extend(_adhesive_row_context_sources(cell, grid, row))
    else:
        if text:
            sources.append(("body", text))
        if plaintext_kv_label_text and plaintext_kv_label_text.strip():
            sources.append(("plaintext_kv_label", plaintext_kv_label_text.strip()))
    return sources


def _exclusive_markers(
    grid: dict[str, Any],
    row: int | None,
    col: int | None,
) -> list[str]:
    cells = grid.get("cells") or []
    if row is None or col is None or row < 0 or row >= len(cells):
        return []
    row_cells = cells[row]
    if col < 0 or col >= len(row_cells):
        return []
    found: list[str] = []
    found.extend(_texts(row_cells[col].get("footnote_markers")))
    header_count = int(grid.get("header_row_count") or 0)
    for header_row in range(min(header_count, len(cells))):
        header_cells = cells[header_row]
        if col < len(header_cells):
            found.extend(_texts(header_cells[col].get("footnote_markers")))
    row_headers = set(_texts(row_cells[col].get("row_headers")))
    for index, sibling in enumerate(row_cells):
        if index == col or not isinstance(sibling, dict):
            continue
        if str(sibling.get("text") or "") in row_headers:
            found.extend(_texts(sibling.get("footnote_markers")))
    for sibling in _row_metadata_cells(grid, row, col):
        found.extend(_texts(sibling.get("footnote_markers")))
    return _dedupe(found)


def _footnote_sources(
    grid: dict[str, Any],
    markers: list[str],
) -> list[tuple[str, str]]:
    sources: list[tuple[str, str]] = []
    for marker in markers:
        text = _lookup_footnote(grid.get("footnote_map") or {}, marker)
        if text:
            sources.append((f"footnote:{marker}", text))
    return sources


def _other_footnotes(
    grid: dict[str, Any],
    exclusive: list[str],
) -> list[tuple[str, str]]:
    exclusive_keys = {_norm_marker(marker) for marker in exclusive}
    sources: list[tuple[str, str]] = []
    for key, value in (grid.get("footnote_map") or {}).items():
        if _norm_marker(str(key)) in exclusive_keys:
            continue
        text = str(value or "").strip()
        if text:
            sources.append((f"footnote:{key}", text))
    return sources


def _lookup_footnote(footnote_map: dict[str, Any], marker: str) -> str:
    if marker in footnote_map and str(footnote_map[marker] or "").strip():
        return str(footnote_map[marker])
    wanted = _norm_marker(marker)
    for key, value in footnote_map.items():
        if _norm_marker(str(key)) == wanted and str(value or "").strip():
            return str(value)
    return ""


def _norm_marker(marker: str) -> str:
    text = str(marker).strip().strip("[]()（）")
    return text.rstrip(".)）] ")


def _find_source(kind: str, value: Any, sources: list[tuple[str, str]]) -> str | None:
    for label, text in sources:
        if _evidence_matches(kind, value, text):
            return label
    return None


def _evidence_matches(kind: str, value: Any, text: str) -> bool:
    if not text:
        return False
    if kind == "state":
        if value == "dry":
            return _DRY_RE.search(text) is not None
        if value == "conditioned":
            return _COND_RE.search(text) is not None
        return False
    if kind == "standard":
        compact_value = re.sub(r"\s+", "", str(value)).casefold()
        compact_text = re.sub(r"\s+", "", text).casefold()
        return len(compact_value) >= 3 and compact_value in compact_text
    return _number_in_context(float(value), text, kind)


def _number_in_context(target: float, text: str, kind: str) -> bool:
    for match in _NUMBER_RE.finditer(text):
        number = _signed_number(match)
        window = text[max(0, match.start() - 12) : match.end() + 20]
        if kind == "frequency":
            scale = _frequency_scale(window)
            if scale is not None and _close(number * scale, target):
                return True
            continue
        if not _close(number, target):
            continue
        if kind == "temp" and _TEMP_RE.search(window):
            return True
        if kind == "humidity" and _HUMIDITY_RE.search(window):
            return True
        if kind == "load" and _LOAD_RE.search(window):
            return True
        if kind == "load_kg" and _LOAD_KG_RE.search(window):
            return True
        if kind == "thickness" and _THICK_RE.search(window):
            return True
    return False


def _signed_number(match: re.Match[str]) -> float:
    sign = match.group(1) or ""
    if sign == "−":
        sign = "-"
    return float(f"{sign}{match.group(2)}")


def _frequency_scale(window: str) -> float | None:
    if re.search(r"(?i)ghz", window):
        return 1e9
    if re.search(r"(?i)mhz", window):
        return 1e6
    if re.search(r"(?i)khz", window):
        return 1e3
    if re.search(r"(?i)(?<![A-Za-z])hz(?![A-Za-z])", window):
        return 1.0
    return None


def _close(left: float, right: float) -> bool:
    scale = max(abs(left), abs(right), 1.0)
    return abs(left - right) <= 1e-6 * scale + 1e-9


def _normalize_unit_text(text: str) -> str:
    """Normalize superscripts, unicode symbols, and degree markers for unit matching."""

    return (
        text.replace("℃", "°C")
        .replace("℉", "°F")
        .replace("Ω", "Ω")
        .replace("⁻", "-")
        .replace("⁺", "+")
        .replace("⁰", "0")
        .replace("¹", "1")
        .replace("²", "2")
        .replace("³", "3")
        .replace("·", "*")
        .replace("•", "*")
        .replace("⋅", "*")
        .replace("−", "-")
        .replace("–", "-")
        .replace("—", "-")
        .replace("％", "%")
    )


_CANONICAL_UNIT_ALIASES: dict[str, tuple[str, str]] = {
    "gpa": ("stress", "gpa"),
    "mpa": ("stress", "mpa"),
    "kpa": ("stress", "kpa"),
    "pa": ("stress", "pa"),
    "psi": ("stress", "psi"),
    "kj/m2": ("area_impact", "kj/m2"),
    "kj/m^2": ("area_impact", "kj/m2"),
    "kj*m-2": ("area_impact", "kj/m2"),
    "kj*m^-2": ("area_impact", "kj/m2"),
    "kjm-2": ("area_impact", "kj/m2"),
    "kjm^-2": ("area_impact", "kj/m2"),
    "j/m2": ("area_impact", "j/m2"),
    "j/m^2": ("area_impact", "j/m2"),
    "j*m-2": ("area_impact", "j/m2"),
    "j*m^-2": ("area_impact", "j/m2"),
    "jm-2": ("area_impact", "j/m2"),
    "jm^-2": ("area_impact", "j/m2"),
    "kj/m": ("linear_impact", "kj/m"),
    "j/m": ("linear_impact", "j/m"),
    "ft*lb/in": ("linear_impact", "ft*lb/in"),
    "ft-lb/in": ("linear_impact", "ft*lb/in"),
    "ftlb/in": ("linear_impact", "ft*lb/in"),
    "ft*lbf/in": ("linear_impact", "ft*lb/in"),
    "ft-lbf/in": ("linear_impact", "ft*lb/in"),
    "ftlbf/in": ("linear_impact", "ft*lb/in"),
    "ghz": ("frequency", "ghz"),
    "mhz": ("frequency", "mhz"),
    "khz": ("frequency", "khz"),
    "hz": ("frequency", "hz"),
    "g/cm3": ("density", "g/cm3"),
    "g/cm^3": ("density", "g/cm3"),
    "gcm-3": ("density", "g/cm3"),
    "g*cm-3": ("density", "g/cm3"),
    "g/cc": ("density", "g/cm3"),
    "kg/m3": ("density", "kg/m3"),
    "kg/m^3": ("density", "kg/m3"),
    "ppm/k": ("cte", "1e-6/k"),
    "ppm/°c": ("cte", "1e-6/k"),
    "ppm/degc": ("cte", "1e-6/k"),
    "ppm/c": ("cte", "1e-6/k"),
    "10^-6/k": ("cte", "1e-6/k"),
    "1e-6/k": ("cte", "1e-6/k"),
    "10^-6/°c": ("cte", "1e-6/k"),
    "1e-6/°c": ("cte", "1e-6/k"),
    "10^-5/k": ("cte", "1e-5/k"),
    "1e-5/k": ("cte", "1e-5/k"),
    "10^-5/°c": ("cte", "1e-5/k"),
    "1e-5/°c": ("cte", "1e-5/k"),
    "10^-4/k": ("cte", "1e-4/k"),
    "1e-4/k": ("cte", "1e-4/k"),
    "10^-4/°c": ("cte", "1e-4/k"),
    "1e-4/°c": ("cte", "1e-4/k"),
    "°c": ("temperature", "degc"),
    "degc": ("temperature", "degc"),
    "c": ("temperature", "degc"),
    "°f": ("temperature", "degf"),
    "degf": ("temperature", "degf"),
    "f": ("temperature", "degf"),
    "k": ("temperature", "k"),
    "°k": ("temperature", "k"),
    "ω*cm": ("volume_resistivity", "ohm*cm"),
    "ω-cm": ("volume_resistivity", "ohm*cm"),
    "ωcm": ("volume_resistivity", "ohm*cm"),
    "ohm*cm": ("volume_resistivity", "ohm*cm"),
    "ohm-cm": ("volume_resistivity", "ohm*cm"),
    "ohmcm": ("volume_resistivity", "ohm*cm"),
    "ω*m": ("volume_resistivity", "ohm*m"),
    "ω-m": ("volume_resistivity", "ohm*m"),
    "ωm": ("volume_resistivity", "ohm*m"),
    "ohm*m": ("volume_resistivity", "ohm*m"),
    "ohm-m": ("volume_resistivity", "ohm*m"),
    "ohmm": ("volume_resistivity", "ohm*m"),
    "wt%": ("percent_basis", "wt%"),
    "wt.%": ("percent_basis", "wt%"),
    "%wt": ("percent_basis", "wt%"),
    "vol%": ("percent_basis", "vol%"),
    "vol.%": ("percent_basis", "vol%"),
    "%vol": ("percent_basis", "vol%"),
    "mm/mm": ("shrinkage", "mm/mm"),
    "mj/mm2": ("area_impact", "mj/mm2"),
    "mj/mm^2": ("area_impact", "mj/mm2"),
    "j/cm": ("linear_impact", "j/cm"),
    "kgf*cm/cm": ("linear_impact", "kgf*cm/cm"),
    "kgf-cm/cm": ("linear_impact", "kgf*cm/cm"),
    "kgfcm/cm": ("linear_impact", "kgf*cm/cm"),
    "kv/mm": ("dielectric_strength", "kv/mm"),
    "kvmm-1": ("dielectric_strength", "kv/mm"),
    "mv/m": ("dielectric_strength", "mv/m"),
    "v/mil": ("dielectric_strength", "v/mil"),
    "kv/cm": ("dielectric_strength", "kv/cm"),
    "v/mm": ("dielectric_strength", "v/mm"),
    "w/(m*k)": ("thermal_conductivity", "w/(m*k)"),
    "w/(mk)": ("thermal_conductivity", "w/(m*k)"),
    "w/m*k": ("thermal_conductivity", "w/(m*k)"),
    "w/mk": ("thermal_conductivity", "w/(m*k)"),
    "wm-1k-1": ("thermal_conductivity", "w/(m*k)"),
    "w*m^-1*k^-1": ("thermal_conductivity", "w/(m*k)"),
    "w*m-1*k-1": ("thermal_conductivity", "w/(m*k)"),
    "btu*in/(h*ft2*f)": ("thermal_conductivity", "btu*in/(h*ft2*f)"),
    "btu*in/(h*ft^2*°f)": ("thermal_conductivity", "btu*in/(h*ft2*f)"),
    "btu*in/(h*ft2*°f)": ("thermal_conductivity", "btu*in/(h*ft2*f)"),
    "shored": ("hardness", "shore_d"),
    "scaled": ("hardness", "shore_d"),
    "hd": ("hardness", "shore_d"),
    "shorea": ("hardness", "shore_a"),
    "scalea": ("hardness", "shore_a"),
    "ha": ("hardness", "shore_a"),
    "ω/sq": ("surface_resistivity", "ohm/sq"),
    "ω/□": ("surface_resistivity", "ohm/sq"),
    "ohm/sq": ("surface_resistivity", "ohm/sq"),
    "ohm/□": ("surface_resistivity", "ohm/sq"),
}


_CASE_SENSITIVE_RESISTIVITY_ALIASES: dict[str, tuple[str, str]] = {
    "TΩ*cm": ("volume_resistivity", "tohm*cm"),
    "TΩ-cm": ("volume_resistivity", "tohm*cm"),
    "TΩcm": ("volume_resistivity", "tohm*cm"),
    "Tohm*cm": ("volume_resistivity", "tohm*cm"),
    "Tohm-cm": ("volume_resistivity", "tohm*cm"),
    "GΩ*cm": ("volume_resistivity", "gohm*cm"),
    "GΩ-cm": ("volume_resistivity", "gohm*cm"),
    "GΩcm": ("volume_resistivity", "gohm*cm"),
    "Gohm*cm": ("volume_resistivity", "gohm*cm"),
    "Gohm-cm": ("volume_resistivity", "gohm*cm"),
    "MΩ*cm": ("volume_resistivity", "mohm*cm"),
    "MΩ-cm": ("volume_resistivity", "mohm*cm"),
    "MΩcm": ("volume_resistivity", "mohm*cm"),
    "Mohm*cm": ("volume_resistivity", "mohm*cm"),
    "Mohm-cm": ("volume_resistivity", "mohm*cm"),
    "kΩ*cm": ("volume_resistivity", "kohm*cm"),
    "kΩ-cm": ("volume_resistivity", "kohm*cm"),
    "kΩcm": ("volume_resistivity", "kohm*cm"),
    "kohm*cm": ("volume_resistivity", "kohm*cm"),
    "kohm-cm": ("volume_resistivity", "kohm*cm"),
    "mΩ*cm": ("volume_resistivity", "milliohm*cm"),
    "mΩ-cm": ("volume_resistivity", "milliohm*cm"),
    "mΩcm": ("volume_resistivity", "milliohm*cm"),
    "mohm*cm": ("volume_resistivity", "milliohm*cm"),
    "mohm-cm": ("volume_resistivity", "milliohm*cm"),
    "TΩ*m": ("volume_resistivity", "tohm*m"),
    "TΩ-m": ("volume_resistivity", "tohm*m"),
    "TΩm": ("volume_resistivity", "tohm*m"),
    "Tohm*m": ("volume_resistivity", "tohm*m"),
    "Tohm-m": ("volume_resistivity", "tohm*m"),
    "GΩ*m": ("volume_resistivity", "gohm*m"),
    "GΩ-m": ("volume_resistivity", "gohm*m"),
    "GΩm": ("volume_resistivity", "gohm*m"),
    "Gohm*m": ("volume_resistivity", "gohm*m"),
    "Gohm-m": ("volume_resistivity", "gohm*m"),
    "MΩ*m": ("volume_resistivity", "mohm*m"),
    "MΩ-m": ("volume_resistivity", "mohm*m"),
    "MΩm": ("volume_resistivity", "mohm*m"),
    "Mohm*m": ("volume_resistivity", "mohm*m"),
    "Mohm-m": ("volume_resistivity", "mohm*m"),
    "kΩ*m": ("volume_resistivity", "kohm*m"),
    "kΩ-m": ("volume_resistivity", "kohm*m"),
    "kΩm": ("volume_resistivity", "kohm*m"),
    "kohm*m": ("volume_resistivity", "kohm*m"),
    "kohm-m": ("volume_resistivity", "kohm*m"),
    "mΩ*m": ("volume_resistivity", "milliohm*m"),
    "mΩ-m": ("volume_resistivity", "milliohm*m"),
    "mΩm": ("volume_resistivity", "milliohm*m"),
    "mohm*m": ("volume_resistivity", "milliohm*m"),
    "mohm-m": ("volume_resistivity", "milliohm*m"),
    "TΩ/sq": ("surface_resistivity", "tohm/sq"),
    "TΩ/□": ("surface_resistivity", "tohm/sq"),
    "Tohm/sq": ("surface_resistivity", "tohm/sq"),
    "TOhm/sq": ("surface_resistivity", "tohm/sq"),
    "TOhm/□": ("surface_resistivity", "tohm/sq"),
    "GΩ/sq": ("surface_resistivity", "gohm/sq"),
    "GΩ/□": ("surface_resistivity", "gohm/sq"),
    "Gohm/sq": ("surface_resistivity", "gohm/sq"),
    "GOhm/sq": ("surface_resistivity", "gohm/sq"),
    "GOhm/□": ("surface_resistivity", "gohm/sq"),
    "MΩ/sq": ("surface_resistivity", "mohm/sq"),
    "MΩ/□": ("surface_resistivity", "mohm/sq"),
    "Mohm/sq": ("surface_resistivity", "mohm/sq"),
    "MOhm/sq": ("surface_resistivity", "mohm/sq"),
    "MOhm/□": ("surface_resistivity", "mohm/sq"),
    "kΩ/sq": ("surface_resistivity", "kohm/sq"),
    "kΩ/□": ("surface_resistivity", "kohm/sq"),
    "kohm/sq": ("surface_resistivity", "kohm/sq"),
    "kOhm/sq": ("surface_resistivity", "kohm/sq"),
    "kOhm/□": ("surface_resistivity", "kohm/sq"),
    "mΩ/sq": ("surface_resistivity", "milliohm/sq"),
    "mΩ/□": ("surface_resistivity", "milliohm/sq"),
    "mohm/sq": ("surface_resistivity", "milliohm/sq"),
    "mOhm/sq": ("surface_resistivity", "milliohm/sq"),
    "mOhm/□": ("surface_resistivity", "milliohm/sq"),
}


def _canonical_unit_pair(raw_unit: str | None) -> tuple[str, str] | None:
    """Map a candidate ``raw_unit`` to ``(physical_dimension, canonical_token)``."""

    if raw_unit is None:
        return None
    stripped = raw_unit.strip()
    if not stripped or stripped.casefold() in _DIMENSIONLESS_UNITS:
        return None
    normalized = _normalize_unit_text(stripped)
    if _VISCOSITY_UNIT_RE.fullmatch(normalized.strip()):
        return None
    compact_raw = re.sub(r"\s+", "", normalized)
    sensitive = _CASE_SENSITIVE_RESISTIVITY_ALIASES.get(compact_raw)
    if sensitive is not None:
        return sensitive
    compact = compact_raw.casefold()
    direct = _CANONICAL_UNIT_ALIASES.get(compact)
    if direct is not None:
        return direct
    for dimension, canonical, pattern in _SOURCE_UNIT_PATTERNS:
        if pattern.fullmatch(normalized) or pattern.search(normalized):
            return dimension, canonical
    return None


def _extract_source_units(texts: list[str]) -> dict[str, set[str]]:
    """Extract explicit unit mentions grouped by physical dimension."""

    found: dict[str, set[str]] = {}
    for raw in texts:
        if not raw:
            continue
        masked = _VISCOSITY_UNIT_RE.sub(" ", _normalize_unit_text(raw))
        # Mask CTE, area-impact, and volume-resistivity spans so shorter units don't double-emit.
        for dimension, canonical, pattern in _SOURCE_UNIT_PATTERNS:
            if pattern.search(masked):
                found.setdefault(dimension, set()).add(canonical)
                if dimension in {
                    "cte",
                    "area_impact",
                    "surface_resistivity",
                    "volume_resistivity",
                    "dielectric_strength",
                    "thermal_conductivity",
                }:
                    masked = pattern.sub(" ", masked)
    return found


def _text_unit_window(
    content_text: str,
    evidence_quote: str | None,
    raw_value_str: str | None,
) -> str:
    """Return a tight clause-bounded snippet around the candidate value in prose."""

    anchor_pos: tuple[int, int] | None = None
    for probe in (evidence_quote, raw_value_str):
        if not probe:
            continue
        token = _match_text(probe)
        if not token:
            continue
        norm_text = content_text
        idx = norm_text.find(probe.strip())
        if idx != -1:
            anchor_pos = (idx, idx + len(probe.strip()))
            break
        pattern = re.escape(token)
        if token[0].isdigit():
            pattern = rf"(?<!\d){pattern}"
        if token[-1].isdigit():
            pattern = rf"{pattern}(?!\d)(?!\.\d)"
        match = re.search(pattern, norm_text)
        if match is not None:
            anchor_pos = (match.start(), match.end())
            break
    if anchor_pos is None:
        return content_text
    start, end = anchor_pos
    # Expand to the enclosing clause boundary within a bounded span so dual units
    # in the same clause stay visible while neighboring clauses cannot bleed in.
    left_limit = max(0, start - 60)
    right_limit = min(len(content_text), end + 60)
    left_slice = content_text[left_limit:start]
    clause_left = left_limit
    for sep in _CLAUSE_SPLIT_RE.finditer(left_slice):
        clause_left = left_limit + sep.end()
    right_slice = content_text[end:right_limit]
    clause_right = right_limit
    sep_after = _CLAUSE_SPLIT_RE.search(right_slice)
    if sep_after is not None:
        clause_right = end + sep_after.start()
    return content_text[clause_left:clause_right]


def _check_source_unit_consistency(
    candidate: ExtractedPropertyCandidate,
    cell: dict[str, Any] | None,
    grid: dict[str, Any],
    block: ParsedBlockDraft,
) -> list[str]:
    """Downgrade when source states a same-dimension unit that disagrees with ``raw_unit``."""

    if candidate.property_name_std in _DIMENSIONLESS_PROPERTIES:
        return []
    pair = _canonical_unit_pair(candidate.raw_unit)
    if pair is None:
        return []
    dimension, cand_unit = pair
    if cell is None:
        return []
    table = str(block.block_type).lower() == "table"
    texts: list[str] = []
    cell_text = str(cell.get("text") or "").strip()
    if table:
        if cell_text:
            texts.append(cell_text)
        for header in _texts(cell.get("col_headers")):
            # Strip filler reinforcement loadings like "30 wt% GF" from grade headers.
            cleaned = _FILLER_PCT_RE.sub(" ", header).strip()
            if cleaned:
                texts.append(cleaned)
        texts.extend(_texts(cell.get("row_headers")))
        exclusive = _exclusive_markers(grid, candidate.source_row_idx, candidate.source_col_idx)
        for _label, note_text in _footnote_sources(grid, exclusive):
            if note_text:
                texts.append(note_text)
        for sibling in _row_metadata_cells(grid, candidate.source_row_idx, candidate.source_col_idx):
            sibling_text = str(sibling.get("text") or "").strip()
            if sibling_text:
                texts.append(sibling_text)
        source_units = _extract_source_units(texts)
        same_dim = source_units.get(dimension)
        if not same_dim:
            caption = (block.caption or "").strip() or str(grid.get("caption") or "").strip()
            if caption:
                caption_units = _extract_source_units([caption])
                same_dim = caption_units.get(dimension)
    elif block.content_text:
        snippet = _text_unit_window(
            block.content_text,
            candidate.evidence_quote,
            candidate.raw_value_str,
        )
        source_units = _extract_source_units([snippet])
        same_dim = source_units.get(dimension)
    else:
        same_dim = None
    if not same_dim:
        return []
    if cand_unit in same_dim:
        return []
    return ["unit_mismatch_with_source"]


def _clean_no_break_latex(text: str) -> str:
    cleaned = _NO_BREAK_LATEX_CMD_PREFIX_RE.sub("", text)
    cleaned = (
        cleaned.replace("\\,", " ")
        .replace("\\ ", " ")
        .replace("~", " ")
        .replace("$", "")
        .replace("{", "")
        .replace("}", "")
    )
    return re.sub(r"\s+", " ", cleaned).strip()


def _is_no_break_qualitative(
    property_name_std: str,
    raw_value_str: str | None,
    raw_unit: str | None,
) -> bool:
    """True for qualitative NB/No Break/n/b/不断/N (+impact unit) impact values."""

    if property_name_std not in _IMPACT_PROPERTIES or not raw_value_str:
        return False
    text = raw_value_str.strip()
    if not text:
        return False
    cleaned = _clean_no_break_latex(text)
    if _NO_BREAK_TEXT_RE.fullmatch(text) or _NO_BREAK_TEXT_RE.fullmatch(cleaned):
        return True
    if _NO_BREAK_N_UNIT_RE.fullmatch(text) or _NO_BREAK_N_UNIT_RE.fullmatch(cleaned):
        return True
    cleaned_unit = _clean_no_break_latex(raw_unit) if raw_unit else ""
    return bool(
        _NO_BREAK_BARE_N_RE.fullmatch(text)
        and cleaned_unit
        and _IMPACT_UNIT_HINT_RE.search(cleaned_unit)
    )


def _is_bare_ohm_unit(raw_unit: str | None) -> bool:
    return raw_unit is not None and _BARE_OHM_RE.fullmatch(raw_unit) is not None


def _allows_bare_ohm_surface_resistivity(row_context: str, caption_context: str) -> bool:
    """Permit bare Ohm/Ω ONLY when context explicitly states surface resistivity/std and never volume."""

    if _SURFACE_RES_CONTEXT_NEG_RE.search(row_context):
        return False
    if _SURFACE_RES_CONTEXT_POS_RE.search(row_context):
        return True
    if caption_context and not _SURFACE_RES_CONTEXT_NEG_RE.search(caption_context):
        return _SURFACE_RES_CONTEXT_POS_RE.search(caption_context) is not None
    return False


def _normalize(
    candidate: ExtractedPropertyCandidate,
    *,
    allow_plus_minus: bool = False,
    polymer_family: str | None = None,
    row_context: str = "",
    caption_context: str = "",
) -> tuple[_Norm, list[str]]:
    standard = normalize_test_standard(candidate.test_standard_raw)
    family = standard.family
    specimen = standard.specimen_code
    if not candidate.property_name_std:
        return _empty_norm(family, specimen), ["missing_property_name"]
    category = _category(candidate.property_name_std)
    if not candidate.raw_value_str:
        return _empty_norm(family, specimen, category), ["empty_value"]
    if _is_no_break_qualitative(
        candidate.property_name_std,
        candidate.raw_value_str,
        candidate.raw_unit,
    ):
        return _null_norm("exact", family, specimen, category), ["no_break_qualitative"]
    effective_raw_value = candidate.raw_value_str
    effective_raw_unit = candidate.raw_unit
    if (
        candidate.property_name_std == "surface_resistivity"
        and _is_bare_ohm_unit(candidate.raw_unit)
        and _allows_bare_ohm_surface_resistivity(row_context, caption_context)
    ):
        stripped_ohm = _BARE_OHM_TOKEN_RE.sub("", candidate.raw_value_str).strip()
        if stripped_ohm:
            effective_raw_value = stripped_ohm
        effective_raw_unit = "Ohm/sq"
    try:
        result = normalize_property_value(
            candidate.property_name_std,
            effective_raw_value,
            effective_raw_unit,
            allow_plus_minus=allow_plus_minus,
            polymer_family=polymer_family,
        )
    except UnknownPropertyError:
        return _empty_norm(family, specimen), ["unknown_property"]
    except UnsupportedUnitError as exc:
        relation = _relation_or_exact(
            candidate.raw_value_str,
            allow_plus_minus=allow_plus_minus,
        )
        return (
            _null_norm(relation, family, specimen, category),
            [_unit_reason(exc)],
        )
    except InvalidIntervalError:
        return _null_norm("exact", family, specimen, category), ["invalid_interval"]
    if result.ok:
        return _from_result(result, family, specimen, category), []
    if result.failure_code == "out_of_physical_bounds":
        return _from_result(result, family, specimen, category, ok=False), [
            "out_of_physical_bounds"
        ]
    relation = _as_relation(result.value_relation)
    return _null_norm(relation, family, specimen, category), [
        result.failure_code or "normalization_failed"
    ]


def _unit_reason(exc: UnsupportedUnitError) -> str:
    if exc.property_name_std == "cte" and "scale" in str(exc).casefold():
        return "cte_scale_missing"
    return "unsupported_unit"


def _relation_or_exact(
    raw_value_str: str,
    *,
    allow_plus_minus: bool = False,
) -> ValueRelation:
    try:
        return _as_relation(
            parse_value_expression(
                raw_value_str,
                allow_plus_minus=allow_plus_minus,
            ).value_relation
        )
    except InvalidIntervalError:
        return "exact"


def _as_relation(value: str) -> ValueRelation:
    allowed: set[str] = {
        "exact",
        "range_closed",
        "gt",
        "gte",
        "lt",
        "lte",
        "approx",
        "enum",
        "plus_minus",
        "plus_minus_unsupported",
        "bounded_open_unsupported",
    }
    if value in allowed:
        return value  # type: ignore[return-value]
    return "exact"


def _category(property_name_std: str) -> str | None:
    spec = PROPERTY_VOCABULARY.get(property_name_std)
    if spec is None:
        return None
    return spec.category


def _scientific_contexts(
    candidate: ExtractedPropertyCandidate,
    norm: _Norm | None,
    *,
    col_headers: list[str],
    row_headers: list[str],
    cell_text: str,
    grid: dict[str, Any],
    block: ParsedBlockDraft,
) -> tuple[str, str]:
    cand_specimen = getattr(candidate, "specimen_code", None)
    norm_specimen = norm.specimen_code if norm is not None else None
    table = str(block.block_type).lower() == "table"
    row_parts: list[str] = []
    caption_parts: list[str] = []
    for item in (
        candidate.property_name_raw,
        candidate.test_standard_raw,
        cand_specimen,
        norm_specimen,
        candidate.evidence_quote,
    ):
        if item:
            row_parts.append(str(item))
    if table:
        row_parts.extend(col_headers)
        row_parts.extend(row_headers)
        if cell_text:
            row_parts.append(cell_text)
        for sibling in _row_metadata_cells(grid, candidate.source_row_idx, candidate.source_col_idx):
            sibling_text = str(sibling.get("text") or "").strip()
            if sibling_text:
                row_parts.append(sibling_text)
        exclusive = _exclusive_markers(
            grid, candidate.source_row_idx, candidate.source_col_idx
        )
        for _label, fn_text in _footnote_sources(grid, exclusive):
            fn_stripped = fn_text.strip()
            if fn_stripped:
                row_parts.append(fn_stripped)
        block_caption = str(block.caption or "").strip()
        if block_caption:
            caption_parts.append(block_caption)
        grid_caption = str(grid.get("caption") or "").strip() if isinstance(grid, dict) else ""
        if grid_caption and grid_caption != block_caption:
            caption_parts.append(grid_caption)
    else:
        if not candidate.evidence_quote and cell_text:
            row_parts.append(cell_text)
        kv_label = getattr(candidate, "plaintext_kv_label_text", None)
        if kv_label and str(kv_label).strip():
            row_parts.append(str(kv_label).strip())
        block_caption = str(block.caption or "").strip()
        if block_caption:
            caption_parts.append(block_caption)
    return "\n".join(row_parts), "\n".join(caption_parts)


def _check_scientific_gates(
    candidate: ExtractedPropertyCandidate,
    norm: _Norm,
    *,
    col_headers: list[str],
    row_headers: list[str],
    cell_text: str,
    grid: dict[str, Any],
    block: ParsedBlockDraft,
    resolved_family: str | None,
) -> list[str]:
    """Deterministic hard scientific gates blocking ``auto_approved``."""

    prop = candidate.property_name_std
    cand_specimen = getattr(candidate, "specimen_code", None)
    row_context, caption_context = _scientific_contexts(
        candidate,
        norm,
        col_headers=col_headers,
        row_headers=row_headers,
        cell_text=cell_text,
        grid=grid,
        block=block,
    )
    family = (resolved_family or "").strip().upper()
    reasons: list[str] = []

    if prop in {"notched_impact_kj_m2", "notched_impact_j_m"}:
        spec_keys = {
            str(s).strip().casefold()
            for s in (cand_specimen, norm.specimen_code)
            if s and str(s).strip()
        }
        has_row_unnotched = (
            bool(spec_keys & _UNNOTCHED_SPECIMEN_CODES)
            or _UNNOTCHED_CONTEXT_RE.search(row_context) is not None
            or (
                _ASTM_D256_RE.search(row_context) is not None
                and _METHOD_E_RE.search(row_context) is not None
            )
        )
        has_row_notched = _NOTCHED_POSITIVE_RE.search(row_context) is not None
        has_caption_unnotched = (
            bool(caption_context)
            and not has_row_notched
            and (
                _UNNOTCHED_CONTEXT_RE.search(caption_context) is not None
                or (
                    _ASTM_D256_RE.search(caption_context) is not None
                    and _METHOD_E_RE.search(caption_context) is not None
                )
            )
        )
        if has_row_unnotched or has_caption_unnotched:
            reasons.append("unnotched_impact_mismatch")

    if prop in {"unnotched_impact_kj_m2", "unnotched_impact_j_m"}:
        spec_keys = {
            str(s).strip().casefold()
            for s in (cand_specimen, norm.specimen_code)
            if s and str(s).strip()
        }
        has_row_reverse = (
            _REVERSE_NOTCHED_RE.search(row_context) is not None
            or (
                _ASTM_D256_RE.search(row_context) is not None
                and _METHOD_E_RE.search(row_context) is not None
            )
        )
        has_row_unnotched = (
            bool(spec_keys & _UNNOTCHED_SPECIMEN_CODES)
            or _UNNOTCHED_POSITIVE_RE.search(row_context) is not None
        )
        has_caption_reverse = (
            bool(caption_context)
            and not has_row_unnotched
            and (
                _REVERSE_NOTCHED_RE.search(caption_context) is not None
                or (
                    _ASTM_D256_RE.search(caption_context) is not None
                    and _METHOD_E_RE.search(caption_context) is not None
                )
            )
        )
        if has_row_reverse or has_caption_reverse:
            reasons.append("reverse_notched_impact_mismatch")
        else:
            has_row_notched = (
                bool(spec_keys & _NOTCHED_SPECIMEN_CODES)
                or _NOTCHED_POSITIVE_RE.search(row_context) is not None
            )
            has_caption_notched = (
                bool(caption_context)
                and not has_row_unnotched
                and _NOTCHED_POSITIVE_RE.search(caption_context) is not None
            )
            if has_row_notched or has_caption_notched:
                reasons.append("notched_impact_mismatch")

    if prop == "limiting_oxygen_index":
        endpoints = [v for v in (norm.si_lower, norm.si_upper) if v is not None]
        if endpoints:
            if any(v >= 98.0 for v in endpoints):
                reasons.append("loi_out_of_bounds")
            elif any(v > 65.0 for v in endpoints):
                std_text = " ".join(
                    s
                    for s in (candidate.test_standard_raw, norm.test_standard_family)
                    if s
                )
                if not (
                    family in _LOI_FLUOROPOLYMER_FAMILIES
                    and _LOI_EXPLICIT_STD_RE.search(std_text) is not None
                ):
                    reasons.append("loi_out_of_bounds")

    if prop == "melting_temp":
        has_row_tm = _CRYSTALLINE_TM_INDICATOR_RE.search(row_context) is not None
        row_is_proc = _PROCESSING_MELT_TEMP_RE.search(row_context) is not None and not has_row_tm
        caption_is_proc = (
            bool(caption_context)
            and not has_row_tm
            and _PROCESSING_MELT_TEMP_RE.search(caption_context) is not None
            and _CRYSTALLINE_TM_INDICATOR_RE.search(caption_context) is None
        )
        if row_is_proc or caption_is_proc:
            reasons.append("processing_temp_as_melting_temp")
        if family in _AMORPHOUS_POLYMER_FAMILIES:
            reasons.append("amorphous_polymer_melting_temp")

    if prop == "water_absorption_24h":
        has_row_24h = _WATER_24H_RE.search(row_context) is not None
        row_is_sat = _SATURATED_WATER_RE.search(row_context) is not None and not has_row_24h
        caption_is_sat = (
            bool(caption_context)
            and not has_row_24h
            and _SATURATED_WATER_RE.search(caption_context) is not None
            and _WATER_24H_RE.search(caption_context) is None
        )
        if row_is_sat or caption_is_sat:
            reasons.append("saturated_water_absorption_as_24h")

    return reasons


def _mandatory(
    candidate: ExtractedPropertyCandidate,
    *,
    resolved_load_kg: float | None = None,
) -> list[str]:
    required_fields = _MANDATORY.get(candidate.property_name_std)
    if not required_fields:
        return []
    for field_name in required_fields:
        if field_name == "condition_load_kg":
            value = resolved_load_kg if resolved_load_kg is not None else _extract_candidate_load_kg(candidate)
        else:
            value = getattr(candidate, field_name, None)
        if value is None:
            return ["missing_mandatory_condition"]
    return []


def _empty_norm(
    family: str | None,
    specimen: str | None,
    category: str | None = None,
) -> _Norm:
    return _null_norm("exact", family, specimen, category)


def _null_norm(
    relation: ValueRelation,
    family: str | None,
    specimen: str | None,
    category: str | None,
) -> _Norm:
    return _Norm(
        ok=False,
        value_relation=relation,
        si_lower=None,
        si_upper=None,
        si_lower_inclusive=False,
        si_upper_inclusive=False,
        is_approximate=False,
        si_unit=None,
        enum_value_std=None,
        property_category=category,
        test_standard_family=family,
        specimen_code=specimen,
    )


def _from_result(
    result: Any,
    family: str | None,
    specimen: str | None,
    category: str | None,
    *,
    ok: bool | None = None,
) -> _Norm:
    return _Norm(
        ok=result.ok if ok is None else ok,
        value_relation=_as_relation(result.value_relation),
        si_lower=result.si_lower,
        si_upper=result.si_upper,
        si_lower_inclusive=bool(result.si_lower_inclusive),
        si_upper_inclusive=bool(result.si_upper_inclusive),
        is_approximate=bool(result.is_approximate),
        si_unit=result.si_unit,
        enum_value_std=result.enum_value_std,
        property_category=category,
        test_standard_family=family,
        specimen_code=specimen,
        si_mean=result.si_mean,
        si_sd=result.si_sd,
    )


def _admits(
    reasons: list[str],
    grade_id: str | None,
    role: ValueRole,
    norm: _Norm,
) -> bool:
    return (
        not reasons
        and grade_id is not None
        and role != "unspecified"
        and norm.ok
        and _searchable(norm)
    )


def _searchable(norm: _Norm) -> bool:
    relation = norm.value_relation
    if relation in {"plus_minus_unsupported", "bounded_open_unsupported"}:
        return False
    lower = norm.si_lower
    upper = norm.si_upper
    if relation == "enum":
        return norm.enum_value_std is not None and lower is None and upper is None
    if relation == "exact":
        return (
            lower is not None
            and upper == lower
            and norm.si_lower_inclusive
            and norm.si_upper_inclusive
        )
    if relation == "range_closed":
        return (
            lower is not None
            and upper is not None
            and norm.si_lower_inclusive
            and norm.si_upper_inclusive
        )
    if relation == "plus_minus":
        return (
            lower is not None
            and upper is not None
            and lower <= upper
            and norm.si_lower_inclusive
            and norm.si_upper_inclusive
        )
    if relation == "gt":
        return lower is not None and not norm.si_lower_inclusive and upper is None
    if relation == "gte":
        return lower is not None and norm.si_lower_inclusive and upper is None
    if relation == "lt":
        return lower is None and upper is not None and not norm.si_upper_inclusive
    if relation == "lte":
        return lower is None and upper is not None and norm.si_upper_inclusive
    if relation == "approx":
        return lower is not None and upper == lower and norm.is_approximate
    return False


def _fallback_reason(grade_id: str | None, role: ValueRole, norm: _Norm) -> str:
    if grade_id is None:
        return "unresolved_grade"
    if role == "unspecified":
        return "value_role_header_contradiction"
    if not norm.ok:
        return "normalization_failed"
    return "searchable_value_invalid"


def _draft_from_parts(
    candidate: ExtractedPropertyCandidate,
    block: ParsedBlockDraft,
    *,
    grade_id: str | None,
    canonical_grade: str | None,
    role: ValueRole,
    state: ConditionState,
    norm: _Norm,
    status: ReviewStatus,
    is_safe: bool,
    reasons: list[str],
    provenance: dict[str, str],
    evidence_quote: str | None,
    evidence_bbox: Any = None,
    bound_col_header: str | None,
    markers: list[str],
    report: VerifierReport,
    condition_load_kg: float | None = None,
    condition_direction: str | None = None,
) -> VerifiedPropertyDraft:
    condition_extra = dict(candidate.condition_extra_json)
    if condition_load_kg is not None:
        condition_extra.setdefault("load_kg", condition_load_kg)
    if condition_direction is not None:
        condition_extra.setdefault("direction", condition_direction)
    if (
        norm.value_relation == "plus_minus"
        and norm.si_mean is not None
        and norm.si_sd is not None
    ):
        condition_extra.setdefault("stat_mean_si", norm.si_mean)
        condition_extra.setdefault("stat_sd_si", norm.si_sd)
        condition_extra.setdefault("stat_unit", norm.si_unit)
        condition_extra.setdefault("stat_basis", "mean_plus_minus_sd")
    return VerifiedPropertyDraft(
        doc_id=block.doc_id,
        block_id=block.block_id,
        grade_id=grade_id,
        canonical_grade=canonical_grade,
        property_category=norm.property_category,
        property_name_std=candidate.property_name_std or None,
        property_name_raw=candidate.property_name_raw,
        value_role=role,
        raw_value_str=candidate.raw_value_str or None,
        raw_unit=candidate.raw_unit,
        value_relation=norm.value_relation,
        si_lower=norm.si_lower,
        si_lower_inclusive=norm.si_lower_inclusive,
        si_upper=norm.si_upper,
        si_upper_inclusive=norm.si_upper_inclusive,
        is_approximate=norm.is_approximate,
        si_unit=norm.si_unit,
        enum_value_std=norm.enum_value_std,
        test_standard_raw=candidate.test_standard_raw,
        test_standard_family=norm.test_standard_family,
        specimen_code=norm.specimen_code,
        condition_state=state,
        condition_temp_c=candidate.condition_temp_c,
        condition_humidity_pct=candidate.condition_humidity_pct,
        condition_frequency_hz=candidate.condition_frequency_hz,
        condition_thickness_mm=candidate.condition_thickness_mm,
        condition_load_mpa=candidate.condition_load_mpa,
        condition_load_kg=condition_load_kg,
        condition_direction=condition_direction,
        condition_extra_json=condition_extra,
        source_row_idx=candidate.source_row_idx,
        source_col_idx=candidate.source_col_idx,
        bound_col_header=bound_col_header,
        bound_footnote_markers=markers,
        condition_provenance_json=provenance,
        evidence_quote=evidence_quote,
        evidence_page=_page(candidate, block),
        evidence_bbox=evidence_bbox,
        trust_level="model_extracted",
        review_status=status,
        conflict_group_id=None,
        is_safe_deferral=is_safe,
        reason_codes=reasons,
        verifier_report_json=report.model_dump(),
        llm_self_note=candidate.llm_self_note,
    )


def _page(candidate: ExtractedPropertyCandidate, block: ParsedBlockDraft) -> int | None:
    if candidate.evidence_page is not None and candidate.evidence_page >= 1:
        return candidate.evidence_page
    if block.page_no >= 1:
        return block.page_no
    return None


def _texts(value: Any) -> list[str]:
    if not value:
        return []
    return [str(item) for item in value if str(item).strip()]


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        unique.append(item)
    return unique
