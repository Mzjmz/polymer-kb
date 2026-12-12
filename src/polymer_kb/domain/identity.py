"""Stable block ids, parser schema fingerprint, and exact tokens (PRD §3.1 / §3.4)."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

_MARKS = ("®", "™", "©")
_STANDARD_BODIES = frozenset({"ISO", "ASTM", "IEC", "UL", "DIN", "EN", "JIS"})
_FLAME_EXACT = frozenset({"5VA", "5VB", "HB"})
_PIECE_RE = re.compile(r"[A-Z0-9]+(?:[-/][A-Z0-9]+)*")
_FLAME_V_RE = re.compile(r"V-?([012])")
_STANDARD_CLAUSE_RE = re.compile(r"\d{2,5}(?:[-/]\d+)*(?:[-/][A-Z0-9]+)?")
_LEADING_BODY_RE = re.compile(
    r"(ISO|ASTM|IEC|UL|DIN|EN|JIS)(\d{2,5}(?:[-/]\d+)*(?:[-/][A-Z0-9]+)?)"
)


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
) -> list[str]:
    """Exact grade, standard, and flame tokens shared by index and query.

    Tokens are uppercased, de-duplicated, and kept in first-seen order. The
    function never emits a truncated prefix: ``70G33`` is not derived from
    ``70G33L``. An alias hits only as a bounded phrase, and a canonical token
    that would be a truncated prefix of a source token is dropped.
    """

    prepared = _prepare_token_text(text)
    tokens = _scan_tokens(prepared)
    if not alias_registry:
        return tokens

    haystack = re.sub(r"\s+", " ", prepared).strip()
    for alias, canonicals in alias_registry.items():
        if not _alias_hits(haystack, alias):
            continue
        for phrase in _canonical_phrases(canonicals):
            for token in _tokens_from_canonical(phrase):
                if any(_is_truncated_prefix(token, existing) for existing in tokens):
                    continue
                tokens.append(token)
    return _dedupe(tokens)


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


def _scan_tokens(prepared: str) -> list[str]:
    tokens: list[str] = []
    for match in _PIECE_RE.finditer(prepared):
        tokens.extend(_tokens_from_piece(match.group(0)))
    return _dedupe(tokens)


def _tokens_from_piece(piece: str) -> list[str]:
    flame = _FLAME_V_RE.fullmatch(piece)
    if flame is not None:
        return [f"V-{flame.group(1)}"]
    if piece in _FLAME_EXACT or piece in _STANDARD_BODIES:
        return [piece]
    leading = _LEADING_BODY_RE.fullmatch(piece)
    if leading is not None:
        return [leading.group(1), *_tokens_from_piece(leading.group(2))]
    if _STANDARD_CLAUSE_RE.fullmatch(piece):
        emitted: list[str] = []
        for part in re.split(r"[-/]", piece):
            has_digit = any(char.isdigit() for char in part)
            has_alpha = any(char.isalpha() for char in part)
            if part.isdigit():
                if len(part) >= 2:
                    emitted.append(part)
            elif (has_digit and has_alpha) or part in _FLAME_EXACT or part in _STANDARD_BODIES:
                emitted.append(part)
        return emitted
    if any(char.isdigit() for char in piece) and any(char.isalpha() for char in piece):
        return [piece]
    if re.fullmatch(r"\d{2,5}", piece):
        return [piece]
    return []


def _tokens_from_canonical(phrase: str) -> list[str]:
    scanned = _scan_tokens(_prepare_token_text(phrase))
    if scanned:
        return scanned
    explicit = re.sub(r"\s+", " ", _prepare_token_text(phrase)).strip()
    if explicit and re.fullmatch(r"[A-Z0-9]+(?:[-/][A-Z0-9]+)*", explicit):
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
