"""OpenAI-compatible REST adapter over ``PolymerKBService``.

Provides ``GET /v1/models`` and ``POST /v1/chat/completions`` (non-streaming
and SSE streaming) without polluting the core ``/api/v1/*`` OpenAPI schema.
This module performs zero IO on import and never calls ``get_settings()``.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterator, Sequence
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from polymer_kb.api.schemas import AnswerRequest, AnswerResponse
from polymer_kb.api.service import PolymerKBService
from polymer_kb.query.retriever import ExperimentId

_DEFAULT_MODEL_CREATED = 1700000000
_MAX_USER_QUERY_CHARS = 4000
_STREAM_CHUNK_SIZE = 240
_STREAM_HEADERS = {
    "Cache-Control": "no-cache",
    "X-Accel-Buffering": "no",
}


class OpenAIChatMessage(BaseModel):
    """Single chat message matching OpenAI's Chat Completions payload."""

    model_config = ConfigDict(extra="ignore")

    role: str
    content: str | list[dict[str, Any]] | None = None


class OpenAIChatCompletionRequest(BaseModel):
    """Validated request body for ``POST /v1/chat/completions``."""

    model_config = ConfigDict(extra="ignore")

    model: str | None = "polymer-kb"
    messages: list[OpenAIChatMessage] = Field(..., min_length=1)
    stream: bool = False
    caller_scope_filter: str = "public"
    experiment_id: ExperimentId | None = None
    top_k: int = Field(default=5, ge=1, le=50)
    allow_cross_doc_join: bool = False
    verify_answer: bool | None = None


def extract_user_query(messages: Sequence[OpenAIChatMessage]) -> str:
    """Extract the trimmed text from the last ``user`` message.

    Supports plain string content and OpenAI multi-part content lists
    containing ``{"type": "text", "text": "..."}`` items. Raises HTTP 422
    when no non-empty user message exists.
    """

    last_user: OpenAIChatMessage | None = None
    for message in reversed(messages):
        if message.role.strip().lower() == "user":
            last_user = message
            break

    if last_user is None or last_user.content is None:
        raise HTTPException(
            status_code=422,
            detail="At least one non-empty user message is required.",
        )

    if isinstance(last_user.content, str):
        query = last_user.content.strip()
    elif isinstance(last_user.content, list):
        parts = [
            item["text"].strip()
            for item in last_user.content
            if isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
            and item["text"].strip()
        ]
        query = " ".join(parts).strip()
    else:
        query = ""

    if not query:
        raise HTTPException(
            status_code=422,
            detail="At least one non-empty user message is required.",
        )
    if len(query) > _MAX_USER_QUERY_CHARS:
        raise HTTPException(
            status_code=422,
            detail=f"User query must be at most {_MAX_USER_QUERY_CHARS} characters.",
        )
    return query


def format_openai_answer_markdown(answer: AnswerResponse) -> str:
    """Render an ``AnswerResponse`` into Markdown while preserving trust boundaries."""

    header = f"[Mode {answer.route.mode}]"
    if answer.abstained:
        reason = answer.abstention_reason or "unspecified"
        header = f"{header} [Abstained: {reason}]"

    sections: list[str] = [header]
    if answer.abstained:
        sections.append(answer.answer_text)
    else:
        structured = (answer.structured_answer_text or "").strip()
        mechanism = (answer.mechanism_answer_text or "").strip()
        if structured:
            sections.append(f"### Structured Facts\n{structured}")
        if mechanism:
            sections.append(
                "### Mechanism & Literature Context\n"
                "> Note: Figures cited from literature context are unverified "
                "and are not promoted as verified facts.\n\n"
                f"{mechanism}"
            )
        if not structured and not mechanism:
            sections.append(answer.answer_text)

    if answer.warnings:
        warning_lines = "\n".join(f"- {warning}" for warning in answer.warnings)
        sections.append(f"### Warnings\n{warning_lines}")

    if answer.citations:
        citation_lines: list[str] = []
        for citation in answer.citations:
            label = "verified" if citation.verified else "unverified"
            name_part = f" {citation.file_name}" if citation.file_name else ""
            citation_lines.append(
                f"- [{citation.doc_id}|{citation.block_id}|p.{citation.page_no}]"
                f"{name_part} ({label})"
            )
        sections.append("### Citations\n" + "\n".join(citation_lines))

    return "\n\n".join(sections)


def _iter_completion_sse(
    *,
    completion_id: str,
    created: int,
    model: str,
    content: str,
) -> Iterator[str]:
    def _chunk(delta: dict[str, Any], finish_reason: str | None) -> str:
        payload = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": delta,
                    "finish_reason": finish_reason,
                }
            ],
        }
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    yield _chunk({"role": "assistant", "content": ""}, None)
    for start in range(0, len(content), _STREAM_CHUNK_SIZE):
        yield _chunk({"content": content[start : start + _STREAM_CHUNK_SIZE]}, None)
    yield _chunk({}, "stop")
    yield "data: [DONE]\n\n"


def create_openai_compat_router(
    service: PolymerKBService,
    *,
    require_authenticated: Callable[[], None],
    enforce_scope: Callable[[str], str],
    model_id: str = "polymer-kb",
) -> APIRouter:
    """Create the OpenAI-compatible router excluded from ``/openapi.json``."""

    router = APIRouter(include_in_schema=False)

    @router.get("/v1/models", include_in_schema=False)
    def list_models() -> dict[str, Any]:
        require_authenticated()
        return {
            "object": "list",
            "data": [
                {
                    "id": model_id,
                    "object": "model",
                    "created": _DEFAULT_MODEL_CREATED,
                    "owned_by": "polymer-kb",
                }
            ],
        }

    @router.post("/v1/chat/completions", include_in_schema=False)
    def chat_completions(body: OpenAIChatCompletionRequest) -> Any:
        scope = enforce_scope(body.caller_scope_filter)
        query = extract_user_query(body.messages)
        answer = service.answer_query(
            AnswerRequest(
                query=query,
                caller_scope_filter=scope,
                experiment_id=body.experiment_id,
                top_k=body.top_k,
                allow_cross_doc_join=body.allow_cross_doc_join,
                verify_answer=body.verify_answer,
            )
        )
        content = format_openai_answer_markdown(answer)
        completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        created = int(time.time())
        resolved_model = body.model or model_id

        if body.stream:
            return StreamingResponse(
                _iter_completion_sse(
                    completion_id=completion_id,
                    created=created,
                    model=resolved_model,
                    content=content,
                ),
                media_type="text/event-stream",
                headers=dict(_STREAM_HEADERS),
            )

        return {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": resolved_model,
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": content,
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        }

    return router


__all__ = [
    "OpenAIChatCompletionRequest",
    "OpenAIChatMessage",
    "create_openai_compat_router",
    "extract_user_query",
    "format_openai_answer_markdown",
]
