"""DashScope structured extraction for one parsed block (PRD §4.2).

Headerless tables never call the model. Every other block is extracted at
temperature 0 through :class:`DashScopeClient`, whose cache key is
``sha256([content_hash, model_id, prompt_version, schema_version])``.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.ingestion.block_builder import ParsedBlockDraft
from polymer_kb.ingestion.grade_resolver import DocumentGradeContext

_SYSTEM_PROMPT = """You extract polymer material properties from one parsed block.
Return a single JSON object {"candidates":[...]} and no markdown.
Copy raw_value_str exactly from the cited cell. Do not invent numbers.
For a table, source_row_idx and source_col_idx are 0-based indexes into
table_grid_json.cells, and they must point at the value cell, not another column.
Conditions may be copied only from that cell, its row_headers, its col_headers,
or a footnote whose marker is on that cell or on those header cells.
Do not copy a condition from an uncited footnote or from the table caption.
value_role is typical, nominal, min, max, or unspecified.
condition_state is dry, conditioned, or unspecified.
Use null for unknown numeric conditions. Never substitute 0 for unknown.
"""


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
    condition_extra_json: dict[str, Any] = Field(default_factory=dict)
    source_row_idx: int | None = None
    source_col_idx: int | None = None
    bound_col_header: str | None = None
    bound_footnote_markers: list[str] = Field(default_factory=list)
    condition_provenance_json: dict[str, Any] = Field(default_factory=dict)
    evidence_quote: str | None = None
    evidence_page: int | None = None
    llm_self_note: str | None = None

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

    @field_validator("value_role", "condition_state", mode="before")
    @classmethod
    def _optional_token(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        return text.casefold()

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


def extract_block_properties(
    block: ParsedBlockDraft,
    doc_context: DocumentGradeContext,
    dashscope_client: DashScopeClient,
    *,
    model_id: str = "qwen-plus",
    prompt_version: str = "ext-v1",
    schema_version: str = "mp-v1",
) -> BlockExtractionResult:
    """Extract property candidates for ``block``.

    A table with ``safe_deferral`` or without ``has_valid_header`` returns
    immediately with ``headerless_table_unmerged`` and does not call DashScope.
    """

    if _headerless_table(block):
        return _deferred_result(
            block,
            model_id=model_id,
            prompt_version=prompt_version,
            schema_version=schema_version,
        )
    messages = _messages(block, doc_context, schema_version)
    response = dashscope_client.extract_structured(
        content_hash=block.content_hash,
        messages=messages,
        model_id=model_id,
        prompt_version=prompt_version,
        schema_version=schema_version,
        temperature=0.0,
        response_format={"type": "json_object"},
    )
    candidates, parse_error = _parse_candidates(response.parsed_json, response.content)
    meta: dict[str, Any] = {
        "from_cache": response.from_cache,
        "cache_key": response.cache_key,
        "model_id": model_id,
        "prompt_version": prompt_version,
        "schema_version": schema_version,
        "temperature": 0,
    }
    if parse_error is not None:
        meta["parse_error"] = parse_error
    return BlockExtractionResult(
        block_id=block.block_id,
        content_hash=block.content_hash,
        candidates=candidates,
        safe_deferral=False,
        deferral_reason=None,
        from_cache=response.from_cache,
        cache_key=response.cache_key,
        extraction_meta_json=meta,
    )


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


def _messages(
    block: ParsedBlockDraft,
    doc_context: DocumentGradeContext,
    schema_version: str,
) -> list[dict[str, str]]:
    grid = block.table_grid_json or {}
    payload = {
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
        try:
            candidates.append(ExtractedPropertyCandidate.model_validate(row))
        except ValidationError:
            continue
    return candidates, None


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
