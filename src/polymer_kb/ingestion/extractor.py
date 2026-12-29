"""DashScope structured extraction for one parsed block (PRD §4.2).

Headerless tables never call the model. Every other block is extracted at
temperature 0 through :class:`DashScopeClient`, whose cache key is
``sha256([content_hash, model_id, prompt_version, schema_version])``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from polymer_kb.clients.dashscope import (
    CacheMissInOfflineModeError,
    DashScopeClient,
    DashScopeConfigError,
    DashScopeError,
    NonZeroTemperatureError,
)
from polymer_kb.domain.properties import PROPERTY_VOCABULARY
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.grade_resolver import DocumentGradeContext

_CANDIDATE_FIELDS = (
    "property_name_std",
    "property_name_raw",
    "grade_raw",
    "value_role",
    "raw_value_str",
    "raw_unit",
    "test_standard_raw",
    "condition_state",
    "condition_temp_c",
    "condition_humidity_pct",
    "condition_frequency_hz",
    "condition_thickness_mm",
    "condition_load_mpa",
    "condition_load_kg",
    "condition_direction",
    "source_row_idx",
    "source_col_idx",
    "bound_col_header",
    "bound_footnote_markers",
    "evidence_quote",
    "evidence_page",
)
_ALLOWED_LLM_CANDIDATE_FIELDS: frozenset[str] = frozenset(_CANDIDATE_FIELDS) | {
    "condition_extra_json",
    "llm_self_note",
}
_SERVER_PROVENANCE_FIELDS: frozenset[str] = frozenset(
    {
        "dual_state_split",
        "plaintext_kv_label_text",
        "plaintext_kv_label_block_id",
        "condition_provenance_json",
    }
)
_MAX_SERIALIZED_PROMPT_CHARS = 18_000
_UL94_ENUM = "V-0, V-1, V-2, HB, 5VA, 5VB"
_DIRECTION_NORMALIZE_MAP: dict[str, str] = {
    "md": "MD",
    "machine": "MD",
    "machine direction": "MD",
    "flow": "MD",
    "parallel": "MD",
    "longitudinal": "MD",
    "td": "TD",
    "transverse": "TD",
    "transverse direction": "TD",
    "cross": "TD",
    "cross-flow": "TD",
    "crossflow": "TD",
    "perpendicular": "TD",
    "iso": "ISO",
    "isotropic": "ISO",
    "in_plane": "IN_PLANE",
    "in-plane": "IN_PLANE",
    "in plane": "IN_PLANE",
    "through_plane": "THROUGH_PLANE",
    "through-plane": "THROUGH_PLANE",
    "through plane": "THROUGH_PLANE",
    "out_of_plane": "THROUGH_PLANE",
    "out-of-plane": "THROUGH_PLANE",
    "out of plane": "THROUGH_PLANE",
}


def _vocabulary_clause() -> str:
    """Spell all standard names and the units the verifier will accept."""

    vocab_count = len(PROPERTY_VOCABULARY)
    lines = [
        f"property_name_std must be copied exactly from this {vocab_count}-name vocabulary.",
        "Do not invent synonyms, translations, abbreviations, or camelCase.",
    ]
    for name, spec in PROPERTY_VOCABULARY.items():
        if spec.is_enum:
            lines.append(
                f"- {name}: enum only, one of {_UL94_ENUM}. raw_unit is null."
            )
            continue
        allowed = ", ".join(spec.allowed_units)
        rejected = ""
        if spec.rejected_units:
            rejected = " Rejected units: " + ", ".join(spec.rejected_units) + "."
        lines.append(
            f"- {name}: si_unit {spec.si_unit}. Allowed source units: {allowed}.{rejected}"
        )
    lines.extend(
        [
            "notched_impact_kj_m2 is area impact in kJ/m2.",
            "Never put J/m or ft·lb/in on notched_impact_kj_m2;",
            "those units belong only to notched_impact_j_m.",
            "notched_impact_j_m is linear impact in J/m.",
            "Never put kJ/m² or J/m² on notched_impact_j_m;",
            "those units belong only to notched_impact_kj_m2.",
            "Never map unnotched impact (ISO 179/1eU, 1fU, 2eU, 2fU, ISO 180/1U, 2U,",
            "ASTM D4812, Unnotched) or reverse-notched impact (Reverse Notched,",
            "ASTM D256-E) into notched_impact_kj_m2 or notched_impact_j_m.",
            "Instead route unnotched impact measurements to unnotched_impact_kj_m2",
            "(area units kJ/m2, mJ/mm2) or unnotched_impact_j_m (linear units J/m, J/cm,",
            "ft-lb/in, kgf·cm/cm). Never put Reverse Notched / ASTM D256-E into either",
            "notched_impact_* or unnotched_impact_*.",
            "For qualitative no-break impact entries (NB, No Break, n/b, 不断, N kJ/m2),",
            "copy raw_value_str verbatim and NEVER fabricate numeric placeholders like 0 or 999.",
            "Distinguish shore_hardness_d (Shore D, HD, Scale D) from shore_hardness_a",
            "(Shore A, HA, Scale A); never mix Shore A/D or map Shore OO / Rockwell.",
            "cte requires a scale. Use ppm/K, ppm/°C, 10^-6/K, 10^-5/K,",
            "or 10^-4/K. A bare /K, /°C, or 1/K is invalid.",
            f"ul94_rating is only the enum {{{_UL94_ENUM}}}.",
            "When the source states them, hdt needs condition_load_mpa,",
            "ul94_rating and dielectric_strength need condition_thickness_mm,",
            "and dielectric_constant / dissipation_factor need condition_frequency_hz.",
            "Leave a missing condition null.",
            "For melt_flow_rate record optional condition_load_kg (e.g. 2.16 or 5.0)",
            "when stated; for mold_shrinkage record optional condition_direction as",
            "MD, TD, or ISO when stated; for thermal_conductivity record optional",
            "condition_direction as IN_PLANE or THROUGH_PLANE when stated.",
            "Strictly reject volume flow rate MVR (cm³/10min, cm3/10min, ml/10min);",
            "never map MVR into melt_flow_rate.",
        ]
    )
    return "\n".join(lines)


_SYSTEM_PROMPT = "\n".join(
    [
        "You extract polymer material properties from one parsed block.",
        'Return one JSON object {"candidates":[...]} and no markdown.',
        "Each candidate uses exactly these keys:",
        ", ".join(_CANDIDATE_FIELDS) + ".",
        "property_name_std, raw_value_str are required.",
        "Use null for unknown strings and unknown numeric conditions.",
        "Never substitute 0 for an unknown condition.",
        "Copy raw_value_str exactly from the cited cell. Do not invent numbers.",
        "Do not convert the number in raw_value_str; copy raw_unit beside it.",
        "For a table, source_row_idx and source_col_idx are 0-based indexes",
        "into table_grid_json.cells and must point at the value cell.",
        "Conditions may be copied only from that cell, its row_headers,",
        "its col_headers, or a footnote whose marker is on that cell or",
        "on those header cells.",
        "Do not copy a condition from an uncited footnote or the table caption.",
        "value_role is typical, nominal, min, max, or unspecified.",
        "condition_state is dry, conditioned, or unspecified.",
        "grade_raw is the grade token printed on that value column, or null",
        "when the table does not name a grade in the column header.",
        "For sample-per-row academic tables, where row_headers has the sample",
        "or formulation and col_headers has the property and unit, put the",
        "sample name in grade_raw and the column-header unit in raw_unit.",
        "Copy raw_value_str verbatim from the cell.",
        "bound_footnote_markers lists only markers printed on the value cell",
        "or its row and column headers.",
        "evidence_quote is the value-cell text. evidence_page is the 1-based page.",
        f"Extract only properties that genuinely match one of the {len(PROPERTY_VOCABULARY)} standard properties.",
        "This includes limiting_oxygen_index (LOI), melt_flow_rate (MFR/MFI mass flow only),",
        "comparative_tracking_index (CTI), glow_wire_ignition_temp (GWIT),",
        "glow_wire_flammability_index (GWFI), vicat_softening_temp (VST),",
        "flexural_strain, compressive_strength, dissipation_factor,",
        "unnotched_impact_kj_m2, unnotched_impact_j_m, shore_hardness_d,",
        "shore_hardness_a, surface_resistivity (Ohm/sq only, not Ohm*cm),",
        "dielectric_strength (requires condition_thickness_mm), and thermal_conductivity.",
        "Never force-map an out-of-vocabulary measurement into an unrelated property.",
        "Reject Melt Volume Rate MVR (cm³/10min, cm3/10min, ml/10min) — never map it to melt_flow_rate.",
        "Omit TGA temperatures (T5%, T10%, Tmax, Tp),",
        "char residue or char yield (Yc),",
        "cone calorimetry (PHRR, THR, TTI), and relative change columns such as",
        "Tensile strength change (%) or Young's modulus change (%).",
        _vocabulary_clause(),
    ]
)


class ExtractedPropertyCandidate(BaseModel):
    """One model-proposed property row before deterministic verification."""

    model_config = ConfigDict(extra="ignore")

    property_name_std: str
    property_name_raw: str | None = None
    grade_raw: str | None = None
    value_role: str | None = None
    raw_value_str: str
    raw_unit: str | None = None
    test_standard_raw: str | None = None
    condition_state: str | None = None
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
    condition_provenance_json: dict[str, Any] = Field(default_factory=dict)
    evidence_quote: str | None = None
    evidence_page: int | None = None
    llm_self_note: str | None = None
    dual_state_split: str | None = None
    plaintext_kv_label_text: str | None = None
    plaintext_kv_label_block_id: str | None = None

    @field_validator("property_name_std", "raw_value_str", mode="before")
    @classmethod
    def _require_text(cls, value: object) -> str:
        if value is None:
            raise ValueError("required")
        return str(value).strip()

    @field_validator(
        "property_name_raw",
        "grade_raw",
        "raw_unit",
        "test_standard_raw",
        "bound_col_header",
        "evidence_quote",
        "llm_self_note",
        mode="before",
    )
    @classmethod
    def _optional_text(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @field_validator("dual_state_split", mode="before")
    @classmethod
    def _optional_dual_state_split(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip().casefold()
        if text in {"dry", "conditioned"}:
            return text
        return None

    @field_validator("value_role", "condition_state", mode="before")
    @classmethod
    def _optional_token(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        return text.casefold()

    @field_validator("condition_load_kg", mode="before")
    @classmethod
    def _optional_load_kg(cls, value: object) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            return float(value)
        text = str(value).strip().lower()
        if not text:
            return None
        if text.endswith("kg"):
            text = text[:-2].strip()
        try:
            return float(text)
        except ValueError:
            return None

    @field_validator("condition_direction", mode="before")
    @classmethod
    def _optional_direction(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip().casefold()
        if not text:
            return None
        return _DIRECTION_NORMALIZE_MAP.get(text)

    @field_validator("bound_footnote_markers", mode="before")
    @classmethod
    def _markers(cls, value: object) -> list[str]:
        if value is None or value == "":
            return []
        if isinstance(value, str):
            return [value]
        return [str(item) for item in value if str(item).strip()]

    @field_validator("condition_extra_json", "condition_provenance_json", mode="before")
    @classmethod
    def _objects(cls, value: object) -> dict[str, Any]:
        if isinstance(value, dict):
            return value
        return {}

    @model_validator(mode="after")
    def _fallback_extra_conditions(self) -> ExtractedPropertyCandidate:
        if self.condition_load_kg is None and self.condition_extra_json:
            raw_load = self.condition_extra_json.get("load_kg")
            parsed = self._optional_load_kg(raw_load)
            if parsed is not None and parsed > 0:
                self.condition_load_kg = parsed
        if self.condition_direction is None and self.condition_extra_json:
            raw_dir = self.condition_extra_json.get("direction")
            self.condition_direction = self._optional_direction(raw_dir)
        return self


class BlockExtractionResult(BaseModel):
    """Structured extraction for one block, including cache audit fields."""

    model_config = ConfigDict(extra="ignore")

    block_id: str
    content_hash: str
    candidates: list[ExtractedPropertyCandidate] = Field(default_factory=list)
    safe_deferral: bool = False
    deferral_reason: str | None = None
    from_cache: bool = False
    cache_key: str | None = None
    extraction_meta_json: dict[str, Any] = Field(default_factory=dict)
    parse_failed: bool = False
    error_reason: str | None = None


def extract_block_properties(
    block: ParsedBlockDraft,
    doc_context: DocumentGradeContext,
    dashscope_client: DashScopeClient,
    *,
    model_id: str = "qwen-plus",
    prompt_version: str = "ext-v2",
    schema_version: str = "mp-v2",
    max_table_rows_per_call: int = 10,
    max_cells_per_call: int = 30,
) -> BlockExtractionResult:
    """Extract property candidates for ``block``.

    A table with ``safe_deferral`` or without ``has_valid_header`` returns
    immediately with ``headerless_table_unmerged`` and does not call DashScope.
    Tables with five or more columns shrink each batch toward ``max_cells_per_call``.
    A transient chunk failure is kept when at least one other chunk of the same table succeeds.
    """

    if _headerless_table(block):
        return _deferred_result(
            block,
            model_id=model_id,
            prompt_version=prompt_version,
            schema_version=schema_version,
        )
    plan = _row_chunk_plan(block, max_table_rows_per_call, max_cells_per_call)
    if plan is None:
        single = _extract_call(
            block,
            doc_context,
            dashscope_client,
            content_hash=block.content_hash,
            model_id=model_id,
            prompt_version=prompt_version,
            schema_version=schema_version,
            max_tokens=None,
            row_chunks=None,
        )
        split_single = _split_dual_state_candidates(single.candidates, block)
        if split_single is not single.candidates:
            return single.model_copy(update={"candidates": split_single})
        return single
    header_rows, data_rows, effective_rows = plan
    batches = _row_batches(data_rows, effective_rows)
    merged: list[ExtractedPropertyCandidate] = []
    metas: list[dict[str, Any]] = []
    cache_flags: list[bool] = []
    cache_key: str | None = None
    failed_chunks: list[dict[str, Any]] = []
    parse_failed = False
    error_reason: str | None = None
    last_error: DashScopeError | None = None
    succeeded = 0
    for batch_idx, orig_data_rows in enumerate(batches):
        order = [*header_rows, *orig_data_rows]
        chunk_block = _chunk_block(block, order, len(header_rows))
        chunk_hash = hashlib.sha256(
            f"{block.content_hash}:rows:{orig_data_rows[0]}:{orig_data_rows[-1]}".encode()
        ).hexdigest()
        try:
            result = _extract_call(
                chunk_block,
                doc_context,
                dashscope_client,
                content_hash=chunk_hash,
                model_id=model_id,
                prompt_version=prompt_version,
                schema_version=schema_version,
                max_tokens=4096,
                row_chunks=None,
            )
        except (CacheMissInOfflineModeError, DashScopeConfigError, NonZeroTemperatureError):
            raise
        except DashScopeError as exc:
            failed_chunks.append(
                {
                    "batch_idx": batch_idx,
                    "rows": [orig_data_rows[0], orig_data_rows[-1]],
                    "error": type(exc).__name__,
                }
            )
            last_error = exc
            continue
        succeeded += 1
        merged.extend(_remap_source_rows(result.candidates, order))
        metas.append(result.extraction_meta_json)
        cache_flags.append(result.from_cache)
        if result.parse_failed:
            parse_failed = True
            if error_reason is None:
                error_reason = result.error_reason or "llm_json_parse_failed"
        if cache_key is None:
            cache_key = result.cache_key
    if succeeded == 0:
        if last_error is None:
            raise DashScopeError("all table row chunks failed")
        raise last_error
    meta = {
        "from_cache": all(cache_flags) if cache_flags else False,
        "cache_key": cache_key,
        "model_id": model_id,
        "prompt_version": prompt_version,
        "schema_version": schema_version,
        "temperature": 0,
        "effective_rows_per_call": effective_rows,
        "row_chunks": len(batches),
    }
    if failed_chunks:
        meta["failed_chunks"] = failed_chunks
        parse_failed = True
        if error_reason is None:
            error_reason = "partial_chunk_failure"
    errors = [item.get("parse_error") for item in metas if item.get("parse_error")]
    if errors:
        meta["parse_error"] = errors[0]
    safe_deferral = bool(failed_chunks)
    deferral_reason = "partial_table_chunk_failed" if failed_chunks else None
    merged = _split_dual_state_candidates(merged, block)
    return BlockExtractionResult(
        block_id=block.block_id,
        content_hash=block.content_hash,
        candidates=merged,
        safe_deferral=safe_deferral,
        deferral_reason=deferral_reason,
        from_cache=bool(meta["from_cache"]),
        cache_key=cache_key,
        extraction_meta_json=meta,
        parse_failed=parse_failed,
        error_reason=error_reason,
    )


def _extract_call(
    block: ParsedBlockDraft,
    doc_context: DocumentGradeContext,
    dashscope_client: DashScopeClient,
    *,
    content_hash: str,
    model_id: str,
    prompt_version: str,
    schema_version: str,
    max_tokens: int | None,
    row_chunks: int | None,
) -> BlockExtractionResult:
    messages = _messages(block, doc_context, schema_version)
    kwargs: dict[str, Any] = {
        "content_hash": content_hash,
        "messages": messages,
        "model_id": model_id,
        "prompt_version": prompt_version,
        "schema_version": schema_version,
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }
    if max_tokens is not None:
        kwargs["max_tokens"] = max_tokens
    response = dashscope_client.extract_structured(**kwargs)
    candidates, parse_error = _parse_candidates(response.parsed_json, response.content)
    parse_failed = parse_error is not None
    error_reason: str | None = None
    if parse_failed:
        if _detect_truncation(response, response.content):
            error_reason = "llm_output_truncated"
        else:
            error_reason = "llm_json_parse_failed"
    meta: dict[str, Any] = {
        "from_cache": response.from_cache,
        "cache_key": response.cache_key,
        "model_id": model_id,
        "prompt_version": prompt_version,
        "schema_version": schema_version,
        "temperature": 0,
    }
    if row_chunks is not None:
        meta["row_chunks"] = row_chunks
    if parse_error is not None:
        meta["parse_error"] = parse_error
    return BlockExtractionResult(
        block_id=block.block_id,
        content_hash=content_hash if row_chunks is None else block.content_hash,
        candidates=candidates,
        safe_deferral=False,
        deferral_reason=None,
        from_cache=response.from_cache,
        cache_key=response.cache_key,
        extraction_meta_json=meta,
        parse_failed=parse_failed,
        error_reason=error_reason,
    )


def _effective_rows_per_call(
    cells: Sequence[Any],
    max_table_rows_per_call: int,
    max_cells_per_call: int,
) -> int:
    """Row batch size. Narrow tables stay at the historical row cap."""

    num_cols = max((len(row) for row in cells if isinstance(row, list)), default=1)
    num_cols = max(num_cols, 1)
    if num_cols <= 4 or max_cells_per_call < 1:
        return max_table_rows_per_call
    return min(max_table_rows_per_call, max(2, max_cells_per_call // num_cols))


def _row_chunk_plan(
    block: ParsedBlockDraft,
    max_table_rows_per_call: int,
    max_cells_per_call: int,
) -> tuple[list[int], list[int], int] | None:
    if str(block.block_type).lower() != "table" or max_table_rows_per_call < 1:
        return None
    grid = block.table_grid_json or {}
    cells = grid.get("cells")
    if not isinstance(cells, list) or not cells:
        return None
    header_rows = _header_row_indices(grid, len(cells))
    covered = set(header_rows)
    data_rows = [index for index in range(len(cells)) if index not in covered]
    effective_rows = _effective_rows_per_call(cells, max_table_rows_per_call, max_cells_per_call)
    if effective_rows < 1 or len(data_rows) <= 1:
        return None
    if len(data_rows) <= effective_rows:
        # Measure data rows alone so fixed overhead (caption, footnotes, headers,
        # static prompt keys) never triggers unnecessary chunking on small tables.
        data_payload_len = len(
            json.dumps(
                [cells[index] for index in data_rows],
                ensure_ascii=False,
                separators=(",", ":"),
            )
        )
        if data_payload_len <= _MAX_SERIALIZED_PROMPT_CHARS:
            return None
        ratio = _MAX_SERIALIZED_PROMPT_CHARS / max(data_payload_len, 1)
        shrunk = max(1, int(len(data_rows) * ratio))
        effective_rows = min(shrunk, len(data_rows) - 1)
    return header_rows, data_rows, effective_rows


def _header_row_indices(grid: dict[str, Any], n_rows: int) -> list[int]:
    raw = grid.get("header_row_indices")
    if isinstance(raw, list) and raw:
        indices: list[int] = []
        for item in raw:
            if isinstance(item, bool) or not isinstance(item, int):
                continue
            if 0 <= item < n_rows and item not in indices:
                indices.append(item)
        if indices:
            return indices
    count = grid.get("header_row_count")
    if isinstance(count, int) and not isinstance(count, bool) and count > 0:
        return list(range(min(count, n_rows)))
    if n_rows:
        return [0]
    return []


def _row_batches(data_rows: list[int], size: int) -> list[list[int]]:
    return [data_rows[start : start + size] for start in range(0, len(data_rows), size)]


def _chunk_block(
    block: ParsedBlockDraft,
    order: list[int],
    header_count: int,
) -> ParsedBlockDraft:
    grid = dict(block.table_grid_json or {})
    cells = list(grid.get("cells") or [])
    chosen = [cells[index] for index in order]
    grid["cells"] = chosen
    grid["num_rows"] = len(chosen)
    grid["header_row_count"] = header_count
    grid["header_row_indices"] = list(range(header_count))
    grid["has_valid_header"] = header_count > 0
    grid["num_cols"] = max((len(row) for row in chosen if isinstance(row, list)), default=0)
    raw_row_ctxs = grid.get("row_condition_contexts")
    if isinstance(raw_row_ctxs, list):
        row_index_map = {orig_idx: new_idx for new_idx, orig_idx in enumerate(order)}
        remapped_ctxs: list[dict[str, Any]] = []
        for ctx_entry in raw_row_ctxs:
            if not isinstance(ctx_entry, dict):
                continue
            orig_r = ctx_entry.get("row_idx")
            if (
                isinstance(orig_r, int)
                and not isinstance(orig_r, bool)
                and orig_r in row_index_map
            ):
                updated = dict(ctx_entry)
                updated["row_idx"] = row_index_map[orig_r]
                remapped_ctxs.append(updated)
        grid["row_condition_contexts"] = remapped_ctxs
    return replace(
        block,
        content_text=_rows_text(chosen),
        table_grid_json=grid,
    )


def _rows_text(rows: list[Any]) -> str:
    lines: list[str] = []
    for row in rows:
        if not isinstance(row, list):
            lines.append(str(row))
            continue
        parts: list[str] = []
        for cell in row:
            if isinstance(cell, dict):
                parts.append(str(cell.get("text") or ""))
            else:
                parts.append(str(cell))
        lines.append(" | ".join(parts))
    return "\n".join(lines)


def _remap_source_rows(
    candidates: list[ExtractedPropertyCandidate],
    order: list[int],
) -> list[ExtractedPropertyCandidate]:
    remapped: list[ExtractedPropertyCandidate] = []
    for candidate in candidates:
        idx = candidate.source_row_idx
        if isinstance(idx, int) and not isinstance(idx, bool) and 0 <= idx < len(order):
            candidate = candidate.model_copy(update={"source_row_idx": order[idx]})
        remapped.append(candidate)
    return remapped


def _headerless_table(block: ParsedBlockDraft) -> bool:
    if str(block.block_type).lower() != "table":
        return False
    if block.safe_deferral:
        return True
    grid = block.table_grid_json or {}
    return not bool(grid.get("has_valid_header"))


def _deferred_result(
    block: ParsedBlockDraft,
    *,
    model_id: str,
    prompt_version: str,
    schema_version: str,
) -> BlockExtractionResult:
    return BlockExtractionResult(
        block_id=block.block_id,
        content_hash=block.content_hash,
        candidates=[],
        safe_deferral=True,
        deferral_reason="headerless_table_unmerged",
        from_cache=False,
        cache_key=None,
        extraction_meta_json={
            "from_cache": False,
            "cache_key": None,
            "model_id": model_id,
            "prompt_version": prompt_version,
            "schema_version": schema_version,
            "temperature": 0,
            "skipped": "headerless_table_unmerged",
        },
    )


def _split_dual_state_candidates(
    candidates: list[ExtractedPropertyCandidate],
    block: ParsedBlockDraft,
) -> list[ExtractedPropertyCandidate]:
    """Split non-suspect ``dual_state_slash_values`` candidates into dry/conditioned rows.

    Never splits ``is_ocr_suspect=True`` cells and never keeps the merged
    ``unspecified`` row alongside split rows (preventing ``same_conflict_key``).
    """

    if not candidates or str(block.block_type).lower() != "table":
        return candidates
    grid = block.table_grid_json or {}
    dual_entries = grid.get("dual_state_slash_values")
    if not isinstance(dual_entries, list) or not dual_entries:
        return candidates
    non_suspect: dict[tuple[int, int], dict[str, Any]] = {}
    for entry in dual_entries:
        if not isinstance(entry, dict) or entry.get("is_ocr_suspect"):
            continue
        r_idx = entry.get("row_idx")
        c_idx = entry.get("col_idx")
        if isinstance(r_idx, int) and isinstance(c_idx, int):
            non_suspect[(r_idx, c_idx)] = entry
    if not non_suspect:
        return candidates

    def _has_split_digit(val: Any) -> str | None:
        text = str(val or "").strip()
        if not text or not re.search(r"\d", text):
            return None
        return text

    def _norm_dual_raw(text: str) -> str:
        cleaned = re.sub(r"\^?\{\[[^\]]+\]\}|\[[0-9A-Za-z]{1,3}\]", "", text)
        cleaned = cleaned.replace("$", "").replace("−", "-").replace("–", "-").replace("—", "-")
        return re.sub(r"\s+", "", cleaned).strip()

    out: list[ExtractedPropertyCandidate] = []
    seen_split_keys: set[tuple[int, int, str, str]] = set()
    changed = False
    for cand in candidates:
        r_idx = cand.source_row_idx
        c_idx = cand.source_col_idx
        entry = non_suspect.get((r_idx, c_idx)) if (r_idx is not None and c_idx is not None) else None
        if entry is None:
            out.append(cand)
            continue
        state_norm = (cand.condition_state or "").strip().casefold()
        raw_text = (cand.raw_value_str or "").strip()
        entry_raw = str(entry.get("raw") or "").strip()
        # Only split when raw_value_str matches the cell's full dual-state expression;
        # never overwrite a mismatched/hallucinated number just because state is unspecified.
        is_merged = bool(
            entry_raw
            and raw_text
            and _norm_dual_raw(raw_text) == _norm_dual_raw(entry_raw)
        )
        if is_merged:
            emitted_any = False
            for state_key, val_key in (("dry", "dry"), ("conditioned", "cond")):
                half_val = _has_split_digit(entry.get(val_key))
                if half_val is None:
                    continue
                dedupe_key = (int(r_idx), int(c_idx), cand.property_name_std, state_key)
                if dedupe_key in seen_split_keys:
                    emitted_any = True
                    continue
                seen_split_keys.add(dedupe_key)
                out.append(
                    cand.model_copy(
                        update={
                            "raw_value_str": half_val,
                            "condition_state": state_key,
                            "dual_state_split": state_key,
                        }
                    )
                )
                emitted_any = True
            if emitted_any:
                changed = True
                continue
            out.append(cand)
            continue
        if state_norm in {"dry", "cond", "conditioned"}:
            canon_state = "dry" if state_norm == "dry" else "conditioned"
            dedupe_key = (int(r_idx), int(c_idx), cand.property_name_std, canon_state)
            if dedupe_key in seen_split_keys:
                changed = True
                continue
            expected_val = _has_split_digit(entry.get("dry" if canon_state == "dry" else "cond"))
            if expected_val is not None and raw_text == expected_val:
                seen_split_keys.add(dedupe_key)
                if cand.dual_state_split != canon_state:
                    changed = True
                    cand = cand.model_copy(
                        update={"condition_state": canon_state, "dual_state_split": canon_state}
                    )
                out.append(cand)
                continue
        out.append(cand)
    return out if changed else candidates


def _messages(
    block: ParsedBlockDraft,
    doc_context: DocumentGradeContext,
    schema_version: str,
) -> list[dict[str, str]]:
    grid = block.table_grid_json or {}
    payload: dict[str, Any] = {
        "block_id": block.block_id,
        "block_type": block.block_type,
        "caption": block.caption,
        "content_text": block.content_text,
        "footnote_map": grid.get("footnote_map") or {},
        "is_single_grade_table": doc_context.is_single_grade_table,
        "page_no": block.page_no,
        "primary_canonical_grade": doc_context.primary_canonical_grade,
        "primary_grade_id": doc_context.primary_grade_id,
        "schema_version": schema_version,
        "table_grid_json": block.table_grid_json,
    }
    row_ctxs = grid.get("row_condition_contexts")
    if row_ctxs:
        payload["row_condition_contexts"] = row_ctxs
    user = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {"role": "user", "content": user},
    ]


def _parse_candidates(parsed: Any, content: str) -> tuple[list[ExtractedPropertyCandidate], str | None]:
    payload = parsed if parsed is not None else _load_json(content)
    if payload is None:
        return [], "response_not_json"
    rows = _candidate_dicts(payload)
    if rows is None:
        return [], "response_has_no_candidates"
    candidates: list[ExtractedPropertyCandidate] = []
    for row in rows:
        sanitized = {
            key: value
            for key, value in row.items()
            if key in _ALLOWED_LLM_CANDIDATE_FIELDS and key not in _SERVER_PROVENANCE_FIELDS
        }
        try:
            candidates.append(ExtractedPropertyCandidate.model_validate(sanitized))
        except ValidationError:
            continue
    return candidates, None


def _detect_truncation(response: Any, content: str) -> bool:
    finish_reason = getattr(response, "finish_reason", None)
    if isinstance(finish_reason, str) and finish_reason.strip().casefold() == "length":
        return True
    usage = getattr(response, "usage", None)
    if isinstance(usage, Mapping):
        usage_reason = usage.get("finish_reason")
        if isinstance(usage_reason, str) and usage_reason.strip().casefold() == "length":
            return True
    return _looks_truncated_json(content)


def _looks_truncated_json(content: str) -> bool:
    text = (content or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        newline = text.find("\n")
        if newline != -1:
            text = text[newline + 1 :]
        text = text.strip()
    if not text or text[0] not in "{[":
        return False
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if escaped:
            escaped = False
            continue
        if in_string:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            depth += 1
        elif ch in "}]":
            depth -= 1
    return in_string or depth > 0


def _load_json(content: str) -> Any | None:
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`")
        newline = text.find("\n")
        if newline != -1:
            text = text[newline + 1 :]
        text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _candidate_dicts(payload: Any) -> list[dict[str, Any]] | None:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return None
    for key in ("candidates", "properties", "extractions"):
        rows = payload.get(key)
        if isinstance(rows, list):
            return [item for item in rows if isinstance(item, dict)]
    if "property_name_std" in payload or "raw_value_str" in payload:
        return [payload]
    return []
