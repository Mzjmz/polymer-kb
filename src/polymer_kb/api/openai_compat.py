"""OpenAI-compatible REST adapter over ``PolymerKBService``.

Provides ``GET /v1/models`` and ``POST /v1/chat/completions`` (non-streaming
and SSE streaming) without polluting the core ``/api/v1/*`` OpenAPI schema.
This module performs zero IO on import and never calls ``get_settings()``.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import suppress
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from polymer_kb.api.metrics import (
    GatewayMetricsRegistry,
    estimate_token_count,
    get_metrics_registry,
)
from polymer_kb.api.schemas import AnswerRequest, AnswerResponse
from polymer_kb.api.service import PolymerKBService
from polymer_kb.query.answerer import render_gated_facts_answer
from polymer_kb.query.retriever import ExperimentId
from polymer_kb.runtime import redact_secrets

_audit_logger = logging.getLogger("polymer_kb.gateway.audit")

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


class OpenAIStreamOptions(BaseModel):
    """OpenAI streaming options payload."""

    model_config = ConfigDict(extra="ignore")

    include_usage: bool = False


class OpenAIChatCompletionRequest(BaseModel):
    """Validated request body for ``POST /v1/chat/completions``."""

    model_config = ConfigDict(extra="ignore")

    model: str | None = "polymer-kb"
    messages: list[OpenAIChatMessage] = Field(..., min_length=1)
    stream: bool = False
    stream_options: OpenAIStreamOptions | None = None
    caller_scope_filter: str = "public"
    experiment_id: ExperimentId | None = None
    top_k: int = Field(default=5, ge=1, le=50)
    allow_cross_doc_join: bool = False
    verify_answer: bool | None = None


def _messages_to_prompt_text(messages: Sequence[OpenAIChatMessage]) -> str:
    parts: list[str] = []
    for msg in messages:
        if isinstance(msg.content, str):
            if msg.content.strip():
                parts.append(msg.content.strip())
        elif isinstance(msg.content, list):
            for item in msg.content:
                if (
                    isinstance(item, dict)
                    and item.get("type") == "text"
                    and isinstance(item.get("text"), str)
                    and item["text"].strip()
                ):
                    parts.append(item["text"].strip())
    return "\n".join(parts)


def _compute_token_usage(
    messages: Sequence[OpenAIChatMessage],
    answer: AnswerResponse | None,
    completion_text: str,
    *,
    metrics_registry: GatewayMetricsRegistry | None = None,
    endpoint: str = "/v1/chat/completions",
) -> dict[str, int]:
    """Compute real or deterministically estimated token usage and record metrics."""

    raw_usage: Any = None
    if answer is not None:
        raw_usage = getattr(answer, "usage", None)
        if raw_usage is None and isinstance(getattr(answer, "model_extra", None), dict):
            raw_usage = answer.model_extra.get("usage")

    prompt_tokens = 0
    completion_tokens = 0
    if isinstance(raw_usage, dict):
        p_val = raw_usage.get("prompt_tokens")
        c_val = raw_usage.get("completion_tokens")
        if isinstance(p_val, int) and not isinstance(p_val, bool) and p_val > 0:
            prompt_tokens = p_val
        if isinstance(c_val, int) and not isinstance(c_val, bool) and c_val > 0:
            completion_tokens = c_val

    if prompt_tokens <= 0:
        prompt_text = _messages_to_prompt_text(messages)
        prompt_tokens = estimate_token_count(prompt_text)
    if completion_tokens <= 0:
        completion_tokens = estimate_token_count(completion_text)

    total_tokens = prompt_tokens + completion_tokens
    if metrics_registry is not None:
        metrics_registry.record_tokens(
            endpoint=endpoint,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
    }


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


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())


def _format_openai_footer(answer: AnswerResponse) -> str:
    sections: list[str] = []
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


def _sse_chunk(
    *,
    completion_id: str,
    created: int,
    model: str,
    delta: dict[str, Any] | None = None,
    finish_reason: str | None = None,
    choices: list[dict[str, Any]] | None = None,
    usage: dict[str, int] | None = None,
) -> str:
    resolved_choices = (
        choices
        if choices is not None
        else [
            {
                "index": 0,
                "delta": delta if delta is not None else {},
                "finish_reason": finish_reason,
            }
        ]
    )
    payload: dict[str, Any] = {
        "id": completion_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": resolved_choices,
    }
    if usage is not None:
        payload["usage"] = usage
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _iter_completion_sse(
    *,
    completion_id: str,
    created: int,
    model: str,
    content: str,
    include_usage: bool = False,
    usage: dict[str, int] | None = None,
) -> Iterator[str]:
    yield _sse_chunk(
        completion_id=completion_id,
        created=created,
        model=model,
        delta={"role": "assistant", "content": ""},
        finish_reason=None,
    )
    for start in range(0, len(content), _STREAM_CHUNK_SIZE):
        yield _sse_chunk(
            completion_id=completion_id,
            created=created,
            model=model,
            delta={"content": content[start : start + _STREAM_CHUNK_SIZE]},
            finish_reason=None,
        )
    yield _sse_chunk(
        completion_id=completion_id,
        created=created,
        model=model,
        delta={},
        finish_reason="stop",
    )
    if include_usage and usage is not None:
        yield _sse_chunk(
            completion_id=completion_id,
            created=created,
            model=model,
            choices=[],
            usage=usage,
        )
    yield "data: [DONE]\n\n"


def _stream_live_completion(
    *,
    service: PolymerKBService,
    answer_request: AnswerRequest,
    messages: Sequence[OpenAIChatMessage],
    request: Request,
    completion_id: str,
    created: int,
    model: str,
    include_usage: bool = False,
    metrics_registry: GatewayMetricsRegistry | None = None,
    keepalive_interval_s: float = 10.0,
) -> AsyncIterator[str]:
    async def _gen() -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, Any] | None] = asyncio.Queue()
        cancel_event = threading.Event()
        release_llm_slot: Callable[[], None] | None = None
        answer_fn = service.answer_query
        supports_stage = _accepts_kwarg(answer_fn, "on_stage")
        supports_structured = _accepts_kwarg(answer_fn, "on_structured")
        supports_token = _accepts_kwarg(answer_fn, "on_token")
        supports_cancel = _accepts_kwarg(answer_fn, "cancel_event")

        def _push(kind: str, payload: Any) -> None:
            if cancel_event.is_set():
                return
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(queue.put_nowait, (kind, payload))

        def _on_stage(stage: str, detail: dict[str, Any] | None = None) -> None:
            if cancel_event.is_set() or not isinstance(detail, dict):
                return
            mode_val = detail.get("mode")
            if isinstance(mode_val, str) and mode_val in ("A", "B", "C"):
                _push("mode", mode_val)

        def _on_structured(route: Any, gated: Any) -> None:
            if cancel_event.is_set():
                return
            structured_text, _cits, _warns = render_gated_facts_answer(gated)
            _push("structured", (str(route.mode), structured_text.strip()))

        def _on_token(delta: str) -> None:
            if cancel_event.is_set() or not delta:
                return
            _push("token", delta)

        def _worker() -> None:
            try:
                if cancel_event.is_set():
                    return
                kwargs: dict[str, Any] = {}
                if supports_stage:
                    kwargs["on_stage"] = _on_stage
                if supports_structured:
                    kwargs["on_structured"] = _on_structured
                if supports_token:
                    kwargs["on_token"] = _on_token
                if supports_cancel:
                    kwargs["cancel_event"] = cancel_event
                result = answer_fn(answer_request, **kwargs)
                if cancel_event.is_set():
                    return
                _push("done", result)
            except Exception as exc:  # noqa: BLE001 - stream fails safely without secret leak
                _audit_logger.error(
                    "Unhandled OpenAI streaming error error=%s",
                    redact_secrets(f"{type(exc).__name__}: {exc}"),
                )
                _push("error", "Internal server error.")
            finally:
                if release_llm_slot is not None:
                    release_llm_slot()

        yield _sse_chunk(
            completion_id=completion_id,
            created=created,
            model=model,
            delta={"role": "assistant", "content": ""},
            finish_reason=None,
        )

        worker = threading.Thread(
            target=_worker,
            name="polymer-kb-openai-sse",
            daemon=True,
        )
        claim_fn = request.scope.get("_polymer_kb_claim_llm_slot")
        if callable(claim_fn):
            release_llm_slot = claim_fn()
        try:
            worker.start()
        except BaseException:
            if release_llm_slot is not None:
                release_llm_slot()
            raise

        detected_mode: str | None = None
        emitted_header = False
        emitted_structured = False
        emitted_mech_header = False
        streamed_tokens: list[str] = []
        emitted_parts: list[str] = []
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=keepalive_interval_s)
                except TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    break
                kind, payload = item
                if kind == "mode":
                    detected_mode = str(payload)
                elif kind == "structured":
                    mode_label, structured_text = payload
                    detected_mode = str(mode_label)
                    if structured_text and not emitted_structured:
                        prefix = (
                            f"[Mode {mode_label}]\n\n### Structured Facts\n{structured_text}"
                            if not emitted_header
                            else f"\n\n### Structured Facts\n{structured_text}"
                        )
                        emitted_header = True
                        emitted_structured = True
                        emitted_parts.append(prefix)
                        yield _sse_chunk(
                            completion_id=completion_id,
                            created=created,
                            model=model,
                            delta={"content": prefix},
                            finish_reason=None,
                        )
                elif kind == "token":
                    if not emitted_mech_header:
                        emitted_mech_header = True
                        if emitted_header:
                            lead = "\n\n"
                        elif detected_mode is not None:
                            lead = f"[Mode {detected_mode}]\n\n"
                            emitted_header = True
                        else:
                            lead = ""
                        intro = lead + (
                            "### Mechanism & Literature Context\n"
                            "> Note: Figures cited from literature context are unverified "
                            "and are not promoted as verified facts.\n\n"
                        )
                        emitted_parts.append(intro)
                        yield _sse_chunk(
                            completion_id=completion_id,
                            created=created,
                            model=model,
                            delta={"content": intro},
                            finish_reason=None,
                        )
                    streamed_tokens.append(payload)
                    emitted_parts.append(payload)
                    yield _sse_chunk(
                        completion_id=completion_id,
                        created=created,
                        model=model,
                        delta={"content": payload},
                        finish_reason=None,
                    )
                elif kind == "done":
                    answer: AnswerResponse = payload
                    if not emitted_header and not emitted_mech_header:
                        full_md = format_openai_answer_markdown(answer)
                        emitted_parts.append(full_md)
                        for start in range(0, len(full_md), _STREAM_CHUNK_SIZE):
                            yield _sse_chunk(
                                completion_id=completion_id,
                                created=created,
                                model=model,
                                delta={"content": full_md[start : start + _STREAM_CHUNK_SIZE]},
                                finish_reason=None,
                            )
                    else:
                        tail_parts: list[str] = []
                        if not emitted_header:
                            tail_parts.append(f"[Mode {answer.route.mode}]")
                            emitted_header = True
                        if answer.abstained:
                            reason = answer.abstention_reason or "unspecified"
                            streamed_text = "".join(streamed_tokens).strip()
                            if streamed_text == answer.answer_text.strip():
                                tail_parts.append(f"[Abstained: {reason}]")
                            else:
                                tail_parts.append(f"[Abstained: {reason}]\n{answer.answer_text}")
                        else:
                            final_struct = (answer.structured_answer_text or "").strip()
                            if final_struct and not emitted_structured:
                                tail_parts.append(f"### Structured Facts\n{final_struct}")
                                emitted_structured = True
                            streamed_text = "".join(streamed_tokens).strip()
                            final_mech = (answer.mechanism_answer_text or "").strip()
                            if not streamed_tokens and final_mech:
                                tail_parts.append(
                                    "### Mechanism & Literature Context\n"
                                    "> Note: Figures cited from literature context are unverified "
                                    "and are not promoted as verified facts.\n\n"
                                    f"{final_mech}"
                                )
                            elif (
                                answer.verification_status == "verified_patched"
                                and final_mech
                                and final_mech != streamed_text
                            ):
                                tail_parts.append(
                                    f"### Verified Revision (Stage-2 Fact Check)\n{final_mech}"
                                )
                        footer = _format_openai_footer(answer)
                        if footer:
                            tail_parts.append(footer)
                        if tail_parts:
                            tail_text = "\n\n" + "\n\n".join(tail_parts)
                            emitted_parts.append(tail_text)
                            for start in range(0, len(tail_text), _STREAM_CHUNK_SIZE):
                                yield _sse_chunk(
                                    completion_id=completion_id,
                                    created=created,
                                    model=model,
                                    delta={"content": tail_text[start : start + _STREAM_CHUNK_SIZE]},
                                    finish_reason=None,
                                )
                    usage = _compute_token_usage(
                        messages,
                        answer,
                        "".join(emitted_parts),
                        metrics_registry=metrics_registry,
                    )
                    yield _sse_chunk(
                        completion_id=completion_id,
                        created=created,
                        model=model,
                        delta={},
                        finish_reason="stop",
                    )
                    if include_usage:
                        yield _sse_chunk(
                            completion_id=completion_id,
                            created=created,
                            model=model,
                            choices=[],
                            usage=usage,
                        )
                    yield "data: [DONE]\n\n"
                    break
                elif kind == "error":
                    yield _sse_chunk(
                        completion_id=completion_id,
                        created=created,
                        model=model,
                        delta={"content": f"\n\n[Error: {payload}]"},
                        finish_reason="stop",
                    )
                    yield "data: [DONE]\n\n"
                    break
        finally:
            cancel_event.set()

    return _gen()


def create_openai_compat_router(
    service: PolymerKBService,
    *,
    require_authenticated: Callable[[], None],
    enforce_scope: Callable[[str], str],
    model_id: str = "polymer-kb",
    metrics_registry: GatewayMetricsRegistry | None = None,
) -> APIRouter:
    """Create the OpenAI-compatible router excluded from ``/openapi.json``."""

    router = APIRouter(include_in_schema=False)
    resolved_metrics = (
        metrics_registry if metrics_registry is not None else get_metrics_registry()
    )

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
    def chat_completions(body: OpenAIChatCompletionRequest, request: Request) -> Any:
        scope = enforce_scope(body.caller_scope_filter)
        query = extract_user_query(body.messages)
        answer_request = AnswerRequest(
            query=query,
            caller_scope_filter=scope,
            experiment_id=body.experiment_id,
            top_k=body.top_k,
            allow_cross_doc_join=body.allow_cross_doc_join,
            verify_answer=body.verify_answer,
        )
        completion_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        created = int(time.time())
        resolved_model = body.model or model_id

        include_usage = bool(body.stream_options and body.stream_options.include_usage)
        if body.stream:
            if _accepts_kwarg(service.answer_query, "on_token"):
                return StreamingResponse(
                    _stream_live_completion(
                        service=service,
                        answer_request=answer_request,
                        messages=body.messages,
                        request=request,
                        completion_id=completion_id,
                        created=created,
                        model=resolved_model,
                        include_usage=include_usage,
                        metrics_registry=resolved_metrics,
                    ),
                    media_type="text/event-stream",
                    headers=dict(_STREAM_HEADERS),
                )
            answer = service.answer_query(answer_request)
            content = format_openai_answer_markdown(answer)
            usage = _compute_token_usage(
                body.messages,
                answer,
                content,
                metrics_registry=resolved_metrics,
            )
            return StreamingResponse(
                _iter_completion_sse(
                    completion_id=completion_id,
                    created=created,
                    model=resolved_model,
                    content=content,
                    include_usage=include_usage,
                    usage=usage,
                ),
                media_type="text/event-stream",
                headers=dict(_STREAM_HEADERS),
            )

        answer = service.answer_query(answer_request)
        content = format_openai_answer_markdown(answer)
        usage = _compute_token_usage(
            body.messages,
            answer,
            content,
            metrics_registry=resolved_metrics,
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
            "usage": usage,
        }

    return router


__all__ = [
    "OpenAIChatCompletionRequest",
    "OpenAIChatMessage",
    "OpenAIStreamOptions",
    "create_openai_compat_router",
    "extract_user_query",
    "format_openai_answer_markdown",
]
