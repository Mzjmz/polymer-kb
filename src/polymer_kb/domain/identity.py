"""Stable block ids, parser schema fingerprint, and exact tokens (PRD §3.1 / §3.4)."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

_MARKS = ("®", "™", "©")
_STANDARD_BODIES = frozenset({"ISO", "ASTM", "IEC", "UL", "DIN", "EN", "JIS", "GB", "GB/T"})
_FLAME_EXACT_STANDALONE = frozenset({"5VA", "5VB", "HB"})
_FLAME_EXACT_COMPOUND = frozenset({"5VA", "5VB"})
_SCIENTIFIC_ACRONYMS = frozenset(
    {
        "TG",
        "TM",
        "TC",
        "HDT",
        "VICAT",
        "LOI",
        "GWIT",
        "GWFI",
        "PHRR",
        "THR",
        "CTI",
        "MFR",
        "MVR",
        "CTE",
        "DSC",
        "TGA",
        "DMA",
        "FTIR",
        "XRD",
        "SEM",
        "TEM",
        "XPS",
        "PEEK",
        "PEKK",
        "PVDF",
        "PTFE",
        "PSU",
        "PPSU",
        "PES",
        "PEI",
        "PPA",
        "PPS",
        "PBI",
        "LCP",
        "PBAT",
        "PBS",
        "PLA",
        "ABS",
        "SAN",
        "POM",
        "PBT",
        "PET",
        "PMMA",
        "PPO",
        "PPE",
        "EPDM",
        "PDMS",
        "PTMG",
        "DOPO",
        "MWCNT",
        "MWCNTS",
        "SWCNT",
        "SWCNTS",
        "CNT",
        "CNTS",
        "ADP",
        "MCA",
        "APP",
        "POSS",
        "BDP",
        "RDP",
        "IFR",
        "MAH",
        "GMA",
        "EGMA",
        "POE",
        "SEBS",
        "UHMWPE",
        "HDPE",
        "LDPE",
        "LLDPE",
        "CFRP",
        "GFRP",
        "IFSS",
        "ILSS",
    }
)
_PIECE_RE = re.compile(r"[A-Z0-9]+(?:[-/@_][A-Z0-9]+)*")
_FLAME_V_RE = re.compile(r"V-?([012])")
_STANDARD_CLAUSE_RE = re.compile(r"\d{2,5}(?:[-/]\d+)*(?:[-/][A-Z0-9]+)?")
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
_UNIT_NOISE_WORDS = frozenset(
    {
        "MPA",
        "GPA",
        "KPA",
        "PA",
        "WT",
        "VOL",
        "MM",
        "CM",
        "UM",
        "NM",
        "HZ",
        "KHZ",
        "MHZ",
        "GHZ",
        "MIN",
        "HR",
        "SEC",
        "DEG",
        "PPM",
        "BAR",
        "KG",
        "MG",
        "ML",
    }
)
_UNIT_HYPHEN_NOISE_RE = re.compile(r"^\d+(?:\.\d+)?(?:[-/]\d+(?:\.\d+)?)*-([A-Z]+)$")
_COMPOUND_UNIT_NOISE = frozenset(
    {
        "G/CM3",
        "KG/M3",
        "MG/M3",
        "G/CC",
        "G/M3",
        "G/M2",
        "G/L",
        "MG/L",
        "G/ML",
        "KG/L",
        "KG/M2",
        "KJ/M2",
        "J/M2",
        "KJ/M",
        "J/M",
        "J/G",
        "KJ/KG",
        "J/KG",
        "G/10MIN",
        "CM3/10MIN",
        "ML/10MIN",
        "M3/10MIN",
        "G/10",
        "CM3/10",
        "ML/10",
        "M3/10",
        "G/24H",
        "DG/MIN",
        "KGF/CM2",
        "LB/FT3",
        "KV/MM",
        "KV/CM",
        "V/MM",
        "V/MIL",
        "V/CM",
        "V/M",
        "MM/MIN",
        "CM/MIN",
        "M/MIN",
        "M/S",
        "MM/S",
        "CM/S",
        "MM/MM",
        "CM/CM",
        "W/MK",
        "W/M-K",
        "W/MC",
        "W/M-C",
        "W/M2K",
        "W/M2-K",
        "N/MM",
        "N/MM2",
        "N/CM",
        "N/M",
        "KN/M",
        "KN/MM",
        "KN/M2",
        "M3/H",
        "M3/HR",
        "L/MIN",
        "L/H",
        "ML/MIN",
        "CM2/S",
        "MM2/S",
        "M2/S",
        "M2/G",
        "M2/KG",
        "OHM-CM",
        "OHM-M",
        "OHM/SQ",
        "OHM/CM",
        "TOHM-CM",
        "TOHM-M",
        "GOHM-CM",
        "GOHM-M",
        "MOHM-CM",
        "MOHM-M",
        "KOHM-CM",
        "KOHM-M",
        "PA-S",
        "MPA-S",
        "KPA-S",
        "PA/S",
        "MPA/S",
        "PPM/K",
        "PPM/C",
        "J/G-K",
        "J/GK",
        "KJ/KG-K",
        "KJ/KGK",
        "FT-LB/IN",
        "FT-LBF/IN",
        "FTLB/IN",
        "FTLBF/IN",
        "LB/IN2",
        "LB/IN3",
        "LBF/IN2",
        "J/CM",
        "J/CM2",
        "J/CM3",
        "KJ/CM2",
        "N-M",
        "N-MM",
        "N-M/M",
        "C/MIN",
        "K/MIN",
        "K/S",
        "C/S",
        "C/H",
        "K/H",
        "MG/CM2",
        "MG/DM2",
        "MOL/L",
        "MMOL/L",
        "MG/KG",
        "UG/ML",
        "MG/ML",
        "KWH/KG",
        "MJ/M2",
        "MJ/KG",
        "S/M",
        "S/CM",
        "MS/CM",
        "US/CM",
        "DB/M",
        "DB/CM",
        "DB/MM",
        "RAD/S",
        "DEG/S",
        "DEG/MIN",
        "HZ/S",
        "MPA/K",
        "GPA/K",
    }
)
_COMPOUND_UNIT_RE = re.compile(
    r"^(?:"
    r"(?:K?G|M?G|U?G|K?J|M?J|N|KN|KV|V|MV|W|KW|MW|MM[23]?|CM[23]?|M[23]?|ML|L|PA|K?PA|M?PA|GPA|"
    r"[TGMK]?OHM|PPM|MOL|MMOL|DG|DB|RAD|DEG|S|MS|US)"
    r"/"
    r"(?:10MIN|10|MIN|SEC|S|HR|H|M[23]?|CM[23]?|MM[23]?|DM[23]?|SQ|MK|M-K|M2K|M2-K|MC|M-C|"
    r"K|C|IN[23]?|MIL|CC|L|ML|G|KG|GK|G-K|KGK|KG-K)"
    r"|"
    r"(?:10-\d+|1?E[+-]?\d+|E-\d+)/(?:K|C|DEGC|S|MIN|H|HR)"
    r"|"
    r"\d+(?:\.\d+)?/(?:K|C|DEGC|S|MIN|H|HR)"
    r"|"
    r"\d+(?:\.\d+)?E-\d+"
    r")$"
)
_SCI_EXPR_RE = re.compile(
    r"(?<![A-Z0-9.])"
    r"(?:"
    r"(?:\d+(?:\.\d+)?\s*[×X*·⋅]\s*)?10(?:\^(?:\{[+-]?\d+\}|[+-]?\d+)|[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)"
    r"|\d+(?:\.\d+)?E[+-]?\d+"
    r")"
    r"(?![A-Z0-9])"
)
_STD_LETTER_RE = re.compile(r"^[A-Z]$")
_LEADING_BODY_RE = re.compile(
    r"(GB/T|ISO|ASTM|IEC|UL|DIN|EN|JIS|GB)[-/]?([A-Z]?\d{2,5}(?:[-/]\d+)*(?:[-/][A-Z0-9]+)?)"
)
_EMAIL_TLD_RE = re.compile(r"^\.[A-Z]{2,4}(?![A-Z0-9])")


class ParserSchemaContractError(AssertionError):
    """MinerU JSON key topology is missing a required field."""


def normalize_block_text(text: str) -> str:
    """Collapse internal whitespace and trim the ends."""

    return " ".join(text.split())


def quantize_bbox(
    bbox: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    grid: float = 0.02,
) -> str:
    """Quantize page-normalized boxes onto a ``grid`` lattice.

    Each box is ``{"page", "coords": [x0, y0, x1, y1], "page_size": [w, h]}``.
    Coordinates are divided by the page size, then snapped to ``grid``. A list
    of boxes is encoded in order. Missing ``page_size`` treats ``coords`` as
    already normalized to the unit page.
    """

    if grid <= 0:
        raise ValueError("bbox grid must be positive")
    boxes = _as_boxes(bbox)
    return ";".join(_quantize_box(box, grid) for box in boxes)


def compute_block_id(
    doc_id: str,
    page_no: int,
    block_type: str,
    content: str,
    bbox: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    existing_ids: set[str] | None = None,
) -> str:
    """Return ``{doc}_p{page}_{type}_{sha256(norm|'|bucket)[:12]}``.

    ``_c1``, ``_c2``, ... are appended only when that base id is already in
    ``existing_ids``. The input set is not modified.
    """

    norm_text = normalize_block_text(content)
    bbox_bucket = quantize_bbox(bbox)
    digest = hashlib.sha256(f"{norm_text}|{bbox_bucket}".encode()).hexdigest()[:12]
    base = f"{doc_id}_p{page_no}_{block_type}_{digest}"
    if existing_ids is None or base not in existing_ids:
        return base
    suffix = 1
    while True:
        candidate = f"{base}_c{suffix}"
        if candidate not in existing_ids:
            return candidate
        suffix += 1


def assign_block_ids(
    blocks: Sequence[Mapping[str, Any]],
    *,
    doc_id: str | None = None,
) -> list[str]:
    """Assign ids in order and keep the collision set for this batch."""

    seen: set[str] = set()
    assigned: list[str] = []
    for block in blocks:
        block_doc = block.get("doc_id", doc_id)
        if block_doc is None:
            raise ValueError("doc_id is required")
        content = block.get("content", block.get("content_text"))
        if content is None:
            raise ValueError("block content is required")
        block_id = compute_block_id(
            str(block_doc),
            int(block["page_no"]),
            str(block["block_type"]),
            str(content),
            block["bbox"],
            seen,
        )
        seen.add(block_id)
        assigned.append(block_id)
    return assigned


def compute_schema_signature(payload: Any) -> str:
    """SHA-256 hex of the recursive JSON key topology, ignoring leaf values."""

    canonical = json.dumps(
        _topology(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_parser_fingerprint(model_version: str, payload: Any) -> str:
    """``{model_version}:{schema_signature[:8]}``."""

    signature = compute_schema_signature(payload)
    return f"{model_version}:{signature[:8]}"


def assert_parser_schema_contract(payload: Any, expected_required_keys: Any) -> None:
    """Raise when a required key path is absent.

    ``expected_required_keys`` is either an iterable of dotted paths
    (``"pdf_info.para_blocks.type"``) or a nested mapping of required keys.
    List elements are searched one level down, so a key that lives on every
    block still satisfies the path.
    """

    missing: list[str] = []
    if isinstance(expected_required_keys, Mapping):
        _collect_missing_mapping(payload, expected_required_keys, "", missing)
    else:
        for item in expected_required_keys:
            path = str(item)
            parts = [part for part in path.split(".") if part]
            if not _path_exists(payload, parts):
                missing.append(path)
    if missing:
        joined = ", ".join(missing)
        raise ParserSchemaContractError(
            f"parser schema contract failed; missing keys: {joined}"
        )


def extract_exact_tokens(
    text: str,
    alias_registry: Mapping[str, Iterable[str]] | None = None,
    *,
    include_domain_acronyms: bool = True,
    expand_compounds: bool = True,
    allow_standalone_numbers: bool = False,
) -> list[str]:
    """Exact grade, standard, and flame tokens shared symmetrically by index and query.

    Tokens are uppercased, de-duplicated, and kept in first-seen order. The
    function never emits a truncated prefix: ``70G33`` is not derived from
    ``70G33L``. An alias hits only as a bounded phrase, and a canonical token
    that would be a truncated prefix of a source token is dropped.

    Defaults emit purified search/indexing tokens: controlled polymer/materials
    scientific acronyms are included, hyphenated/slashed compound codes are
    expanded (e.g. ``PA66-GF30`` -> ``PA66-GF30``, ``PA66``, ``GF30``), and
    standalone 2-5 digit numeric pollution (years, temps, page numbers) is
    dropped unless immediately following a standard body.

    For strict commercial grade/model code detection (used by
    ``ingestion.grade_resolver._model_tokens``), call
    :func:`extract_grade_model_tokens`.
    """

    prepared = _prepare_token_text(text)
    tokens = _scan_tokens(
        prepared,
        include_domain_acronyms=include_domain_acronyms,
        expand_compounds=expand_compounds,
        allow_standalone_numbers=allow_standalone_numbers,
    )
    if not alias_registry:
        return tokens

    haystack = re.sub(r"\s+", " ", prepared).strip()
    for alias, canonicals in alias_registry.items():
        if not _alias_hits(haystack, alias):
            continue
        for phrase in _canonical_phrases(canonicals):
            for token in _tokens_from_canonical(
                phrase,
                include_domain_acronyms=include_domain_acronyms,
                expand_compounds=expand_compounds,
                allow_standalone_numbers=allow_standalone_numbers,
            ):
                if any(_is_truncated_prefix(token, existing) for existing in tokens):
                    continue
                tokens.append(token)
    return _dedupe(tokens)


def extract_search_exact_tokens(
    text: str,
    alias_registry: Mapping[str, Iterable[str]] | None = None,
) -> list[str]:
    """Alias for :func:`extract_exact_tokens` with purified search defaults."""

    return extract_exact_tokens(
        text,
        alias_registry,
        include_domain_acronyms=True,
        expand_compounds=True,
        allow_standalone_numbers=False,
    )


def extract_grade_model_tokens(
    text: str,
    alias_registry: Mapping[str, Iterable[str]] | None = None,
) -> list[str]:
    """Strict grade/model tokens for entity resolution (no acronyms or expansion)."""

    return extract_exact_tokens(
        text,
        alias_registry,
        include_domain_acronyms=False,
        expand_compounds=False,
        allow_standalone_numbers=True,
    )


def _as_boxes(
    bbox: Mapping[str, Any] | Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    if isinstance(bbox, Mapping):
        return [bbox]
    if isinstance(bbox, Sequence) and bbox and isinstance(bbox[0], Mapping):
        return list(bbox)
    raise TypeError("bbox must be a box mapping or a list of box mappings")


def _quantize_box(box: Mapping[str, Any], grid: float) -> str:
    coords = box.get("coords")
    if not isinstance(coords, Sequence) or isinstance(coords, (str, bytes)) or len(coords) != 4:
        raise ValueError("bbox coords must be [x0, y0, x1, y1]")
    x0, y0, x1, y1 = (float(coords[0]), float(coords[1]), float(coords[2]), float(coords[3]))
    page_size = box.get("page_size")
    if page_size is not None:
        if (
            not isinstance(page_size, Sequence)
            or isinstance(page_size, (str, bytes))
            or len(page_size) != 2
        ):
            raise ValueError("bbox page_size must be [width, height]")
        width = float(page_size[0])
        height = float(page_size[1])
        if width <= 0 or height <= 0:
            raise ValueError("bbox page_size must be positive")
        x0, x1 = x0 / width, x1 / width
        y0, y1 = y0 / height, y1 / height
    page = int(box.get("page", 1))
    snapped = (
        _snap(x0, grid),
        _snap(y0, grid),
        _snap(x1, grid),
        _snap(y1, grid),
    )
    return f"p{page}:{snapped[0]},{snapped[1]},{snapped[2]},{snapped[3]}"


def _snap(value: float, grid: float) -> int:
    return math.floor(value / grid + 0.5)


def _topology(payload: Any) -> Any:
    if isinstance(payload, dict):
        return {
            str(key): _topology(value)
            for key, value in sorted(payload.items(), key=lambda item: str(item[0]))
        }
    if isinstance(payload, (list, tuple)):
        unique: list[Any] = []
        seen: set[str] = set()
        for item in payload:
            topo = _topology(item)
            fingerprint = json.dumps(
                topo,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            unique.append(topo)
        unique.sort(
            key=lambda item: json.dumps(
                item,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
        )
        return unique
    return "#"


def _collect_missing_mapping(
    node: Any,
    required: Mapping[str, Any],
    prefix: str,
    missing: list[str],
) -> None:
    containers: list[Any]
    if isinstance(node, list):
        containers = list(node) or [None]
    else:
        containers = [node]
    for key, sub in required.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        found = False
        for container in containers:
            if isinstance(container, dict) and key in container:
                found = True
                if isinstance(sub, Mapping):
                    _collect_missing_mapping(container[key], sub, path, missing)
        if not found:
            missing.append(path)


def _path_exists(node: Any, parts: list[str]) -> bool:
    if not parts:
        return True
    if isinstance(node, dict):
        head, *tail = parts
        if head not in node:
            return False
        return _path_exists(node[head], tail)
    if isinstance(node, list):
        return any(_path_exists(item, parts) for item in node)
    return False


def _prepare_token_text(text: str) -> str:
    cleaned = text
    for mark in _MARKS:
        cleaned = cleaned.replace(mark, "")
    cleaned = cleaned.replace("–", "-").replace("—", "-").replace("−", "-")
    return cleaned.upper()


def _scan_tokens(
    prepared: str,
    *,
    include_domain_acronyms: bool = False,
    expand_compounds: bool = False,
    allow_standalone_numbers: bool = True,
) -> list[str]:
    tokens: list[str] = []
    sci_spans = [(m.start(), m.end()) for m in _SCI_EXPR_RE.finditer(prepared)]
    after_std_body = False
    pending_std_letter: str | None = None
    prev_end = 0
    for match in _PIECE_RE.finditer(prepared):
        if sci_spans and any(not (match.end() <= s or match.start() >= e) for s, e in sci_spans):
            after_std_body = False
            pending_std_letter = None
            prev_end = match.end()
            continue
        piece = match.group(0)
        gap = prepared[prev_end : match.start()]
        if gap and not gap.isspace():
            after_std_body = False
            pending_std_letter = None
        prev_end = match.end()

        if "@" in piece and _EMAIL_TLD_RE.match(prepared[match.end() :]) is not None:
            after_std_body = False
            pending_std_letter = None
            continue

        # Handle split standard designations like "ASTM D 638" -> ["ASTM", "D638"].
        if after_std_body and _STD_LETTER_RE.fullmatch(piece) is not None:
            pending_std_letter = piece
            after_std_body = False
            continue
        if pending_std_letter is not None and _STANDARD_CLAUSE_RE.fullmatch(piece):
            combined = f"{pending_std_letter}{piece}"
            pending_std_letter = None
            parts = re.split(r"[-/]", combined)
            # Emit letter+number (e.g. D638) and strip trailing standard year suffixes.
            head = parts[0]
            if _is_alpha_digit(head):
                tokens.append(head)
            after_std_body = False
            continue
        pending_std_letter = None

        emitted, is_std_body = _tokens_from_piece(
            piece,
            after_std_body=after_std_body,
            include_domain_acronyms=include_domain_acronyms,
            expand_compounds=expand_compounds,
            allow_standalone_numbers=allow_standalone_numbers,
        )
        tokens.extend(emitted)
        after_std_body = is_std_body
    return _dedupe(tokens)


def _is_alpha_digit(token: str) -> bool:
    return any(char.isdigit() for char in token) and any(char.isalpha() for char in token)


def _is_year_token(token: str) -> bool:
    return _YEAR_RE.fullmatch(token) is not None


def _is_unit_or_year_noise_compound(piece: str) -> bool:
    if piece in _COMPOUND_UNIT_NOISE or _COMPOUND_UNIT_RE.fullmatch(piece) is not None:
        return True
    unit_match = _UNIT_HYPHEN_NOISE_RE.fullmatch(piece)
    if unit_match is not None and unit_match.group(1) in _UNIT_NOISE_WORDS:
        return True
    parts = re.split(r"[-/]", piece)
    return len(parts) >= 2 and _is_year_token(parts[0])


def _is_valid_compound_segment(segment: str, *, include_domain_acronyms: bool) -> bool:
    if not segment or segment == "HB":
        return False
    if _FLAME_V_RE.fullmatch(segment) is not None:
        return True
    if segment in _FLAME_EXACT_COMPOUND:
        return True
    if include_domain_acronyms and segment in _SCIENTIFIC_ACRONYMS:
        return True
    return _is_alpha_digit(segment)


def _expand_compound_subsegments(
    piece: str,
    *,
    include_domain_acronyms: bool,
) -> list[str]:
    sub_tokens: list[str] = []
    # Split on '/' first so flame ratings like V-0 remain intact in PA66/V-0.
    for slash_part in piece.split("/"):
        if not slash_part or slash_part == piece:
            continue
        flame = _FLAME_V_RE.fullmatch(slash_part)
        if flame is not None:
            sub_tokens.append(f"V-{flame.group(1)}")
        elif _is_valid_compound_segment(
            slash_part, include_domain_acronyms=include_domain_acronyms
        ):
            sub_tokens.append(slash_part)
    for part in re.split(r"[-/]", piece):
        if not part or part == piece or part == "HB":
            continue
        flame = _FLAME_V_RE.fullmatch(part)
        if flame is not None:
            sub_tokens.append(f"V-{flame.group(1)}")
        elif _is_valid_compound_segment(
            part, include_domain_acronyms=include_domain_acronyms
        ):
            sub_tokens.append(part)
    return sub_tokens


def _tokens_from_piece(
    piece: str,
    *,
    after_std_body: bool = False,
    include_domain_acronyms: bool = False,
    expand_compounds: bool = False,
    allow_standalone_numbers: bool = True,
) -> tuple[list[str], bool]:
    # 1. Standalone flame ratings (V-0/V0, 5VA, 5VB, HB).
    flame = _FLAME_V_RE.fullmatch(piece)
    if flame is not None:
        return [f"V-{flame.group(1)}"], False
    if piece in _FLAME_EXACT_STANDALONE:
        return [piece], False

    # 2. Standalone standard bodies (ISO, ASTM, ..., GB, GB/T) or slashed bodies (ISO/IEC).
    if piece in _STANDARD_BODIES:
        return [piece], True
    if "/" in piece and all(part in _STANDARD_BODIES for part in piece.split("/")):
        return [part for part in piece.split("/") if part], True

    # 3. Standalone pure-alpha scientific acronyms (opt-in for search/indexing only).
    if include_domain_acronyms and piece in _SCIENTIFIC_ACRONYMS:
        return [piece], False

    # 4. Attached standard body + clause (e.g., ISO527, UL94, GB/T1040, ASTMD638, ISO-527-2).
    leading = _LEADING_BODY_RE.fullmatch(piece)
    if leading is not None:
        body = leading.group(1)
        clause = leading.group(2)
        clause_tokens, _ = _tokens_from_piece(
            clause,
            after_std_body=True,
            include_domain_acronyms=include_domain_acronyms,
            expand_compounds=expand_compounds,
            allow_standalone_numbers=allow_standalone_numbers,
        )
        return [body, *clause_tokens], False

    # 5. Pure numeric / clause tokens ONLY when immediately following a standard body.
    if after_std_body and _STANDARD_CLAUSE_RE.fullmatch(piece):
        parts = re.split(r"[-/]", piece)
        is_multi_part = len(parts) >= 2
        emitted: list[str] = []
        for idx, part in enumerate(parts):
            flame_part = _FLAME_V_RE.fullmatch(part)
            if part.isdigit():
                # Strip standard year suffixes like "-2018" from "GB/T1040-2018".
                if is_multi_part and idx == len(parts) - 1 and _is_year_token(part):
                    continue
                if len(part) >= 2:
                    emitted.append(part)
            elif flame_part is not None:
                emitted.append(f"V-{flame_part.group(1)}")
            elif (
                _is_alpha_digit(part)
                or part in _FLAME_EXACT_COMPOUND
                or part in _STANDARD_BODIES
            ):
                emitted.append(part)
        return emitted, False

    # 6. Chemical / sample identifiers containing '@' or '_' are handled atomically
    #    so compounds like "Hb-Si@MAH" never split into "HB", and "m_MC1" stays intact.
    if "@" in piece or "_" in piece:
        parts = [part for part in re.split(r"[-/@_]", piece) if part]
        if _is_alpha_digit(piece) or any(part in _SCIENTIFIC_ACRONYMS for part in parts):
            return [piece], False
        return [], False

    # 7. Hyphenated / slashed compound codes (e.g., PA66-GF30, PLA/PBAT, HB-100, low-Tg).
    if "-" in piece or "/" in piece:
        if _is_unit_or_year_noise_compound(piece):
            return [], False
        if not expand_compounds:
            return ([piece] if _is_alpha_digit(piece) else []), False
        sub_tokens = _expand_compound_subsegments(
            piece, include_domain_acronyms=include_domain_acronyms
        )
        if _is_alpha_digit(piece):
            return [piece, *sub_tokens], False
        parts = [part for part in re.split(r"[-/]", piece) if part]
        if parts and all(
            _is_valid_compound_segment(
                part, include_domain_acronyms=include_domain_acronyms
            )
            for part in parts
        ):
            return [piece, *sub_tokens], False
        return sub_tokens, False

    # 8. Atomic alphanumeric tokens (grades like 70G33L, 70G30HSL, NC010, PA66).
    if _is_alpha_digit(piece):
        return [piece], False

    # Pure standalone numbers are dropped for search indexing (P0-3) but kept
    # when allow_standalone_numbers=True for legacy grade_resolver compatibility.
    if allow_standalone_numbers and re.fullmatch(r"\d{2,5}", piece):
        return [piece], False
    return [], False


def _tokens_from_canonical(
    phrase: str,
    *,
    include_domain_acronyms: bool = False,
    expand_compounds: bool = False,
    allow_standalone_numbers: bool = True,
) -> list[str]:
    scanned = _scan_tokens(
        _prepare_token_text(phrase),
        include_domain_acronyms=include_domain_acronyms,
        expand_compounds=expand_compounds,
        allow_standalone_numbers=allow_standalone_numbers,
    )
    if scanned:
        return scanned
    explicit = re.sub(r"\s+", " ", _prepare_token_text(phrase)).strip()
    if explicit and re.fullmatch(r"[A-Z0-9]+(?:[-/@_][A-Z0-9]+)*", explicit):
        return [explicit]
    return []


def _canonical_phrases(value: Iterable[str] | str) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value]


def _alias_hits(haystack: str, alias: str) -> bool:
    alias_text = re.sub(r"\s+", " ", _prepare_token_text(alias)).strip()
    if not alias_text:
        return False
    pattern = rf"(?<![A-Z0-9]){re.escape(alias_text)}(?![A-Z0-9])"
    return re.search(pattern, haystack) is not None


def _is_truncated_prefix(shorter: str, longer: str) -> bool:
    if len(longer) <= len(shorter) or not longer.startswith(shorter):
        return False
    return longer[len(shorter)].isalnum()


def _dedupe(tokens: list[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for token in tokens:
        if token in seen:
            continue
        seen.add(token)
        unique.append(token)
    return unique
