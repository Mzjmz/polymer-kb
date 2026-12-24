"""SSE stage progress stream router for ``POST /api/v1/answer/stream``.

Importing this module performs no disk, database, or network IO.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import threading
import time
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from polymer_kb.api.schemas import (
    AnswerCitationPayload,
    AnswerRequest,
    RouteDecisionPayload,
)
from polymer_kb.query.answerer import render_gated_facts_answer
from polymer_kb.runtime import redact_secrets

_audit_logger = logging.getLogger("polymer_kb.gateway.audit")
_MAX_STREAM_BUFFER_CHARS = 256_000


def _read_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)

STAGE_LABELS: dict[str, str] = {
    "routing": "正在分析问题并路由模式...",
    "retrieving": "正在检索门控物性与文献证据...",
    "reranking": "正在精排高相关证据段落...",
    "synthesizing": "正在基于已验证证据生成回答...",
    "verifying": "正在执行二阶段逐句事实核验...",
}


def format_sse_event(event: str, data: Any) -> str:
    """Serialize one Server-Sent Event frame with compact UTF-8 JSON data."""

    payload = data.model_dump(mode="json") if hasattr(data, "model_dump") else data
    json_str = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {json_str}\n\n"


def _accepts_kwarg(fn: Callable[..., Any], name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())


def _accepts_on_stage(fn: Callable[..., Any]) -> bool:
    return _accepts_kwarg(fn, "on_stage")


def _apply_scope(
    body: AnswerRequest,
    enforce_scope: Callable[[str], str],
) -> AnswerRequest:
    effective_scope = enforce_scope(body.caller_scope_filter)
    updates: dict[str, Any] = {}
    if effective_scope != body.caller_scope_filter:
        updates["caller_scope_filter"] = effective_scope
    if body.structured_query is not None:
        sq = body.structured_query
        sq_updates: dict[str, Any] = {}
        nested_scope = enforce_scope(sq.caller_scope_filter)
        if nested_scope != sq.caller_scope_filter:
            sq_updates["caller_scope_filter"] = nested_scope
        if sq.extra_scope_filters:
            eff_extras = [enforce_scope(item) for item in sq.extra_scope_filters]
            if eff_extras != sq.extra_scope_filters:
                sq_updates["extra_scope_filters"] = eff_extras
        if sq_updates:
            updates["structured_query"] = sq.model_copy(update=sq_updates)
    if updates:
        return body.model_copy(update=updates)
    return body


def create_streaming_router(
    service: Any,
    *,
    enforce_scope: Callable[[str], str],
    keepalive_interval_s: float = 10.0,
) -> APIRouter:
    """Build an APIRouter exposing ``POST /api/v1/answer/stream`` (SSE)."""

    router = APIRouter()

    @router.post("/api/v1/answer/stream", include_in_schema=False)
    async def answer_stream(body: AnswerRequest, request: Request) -> StreamingResponse:
        # Enforce scope before opening the streaming response so 401/403
        # remain ordinary HTTP JSON envelopes.
        scoped_body = _apply_scope(body, enforce_scope)
        answer_fn = service.answer_query
        supports_stage_callback = _accepts_on_stage(answer_fn)
        supports_structured_callback = _accepts_kwarg(answer_fn, "on_structured")
        supports_evidence_callback = _accepts_kwarg(answer_fn, "on_evidence")
        supports_token_callback = _accepts_kwarg(answer_fn, "on_token")
        supports_cancel_event = _accepts_kwarg(answer_fn, "cancel_event")
        lookup_names_fn = getattr(service, "_lookup_doc_file_names", None)

        async def event_stream() -> AsyncIterator[str]:
            started_at = time.perf_counter()
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[tuple[str, Any] | None] = asyncio.Queue()
            cancel_event = threading.Event()
            last_stage_name: str | None = "routing"
            release_llm_slot: Callable[[], None] | None = None
            streamed_chunks: list[str] = []
            streamed_chars = 0
            streamed_truncated = False

            def _elapsed_ms() -> float:
                return round((time.perf_counter() - started_at) * 1000.0, 1)

            def _push(kind: str, payload: Any) -> None:
                if cancel_event.is_set():
                    return
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(queue.put_nowait, (kind, payload))

            def _emit(stage: str, detail: dict[str, Any] | None = None) -> None:
                if cancel_event.is_set():
                    return
                _push("stage", (stage, dict(detail) if isinstance(detail, dict) else {}))

            def _emit_structured(route: Any, gated: Any) -> None:
                if cancel_event.is_set():
                    return
                structured_text, raw_citations, warnings = render_gated_facts_answer(gated)
                doc_names: dict[str, str] = {}
                if callable(lookup_names_fn):
                    doc_ids = [c.doc_id for c in raw_citations if getattr(c, "doc_id", None)]
                    with suppress(Exception):
                        doc_names = dict(
                            lookup_names_fn(
                                doc_ids,
                                caller_scope_filter=scoped_body.caller_scope_filter,
                            )
                        )
                route_payload = RouteDecisionPayload(
                    mode=route.mode,
                    triggered_mode_a=bool(route.triggered_mode_a),
                    trigger_reasons=list(route.trigger_reasons),
                    has_mechanism_intent=bool(route.has_mechanism_intent),
                    routing_enabled=bool(route.routing_enabled),
                )
                citations_payload = [
                    AnswerCitationPayload(
                        doc_id=c.doc_id,
                        block_id=c.block_id,
                        page_no=int(c.page_no),
                        evidence_role=c.evidence_role,
                        verified=bool(c.verified),
                        file_name=doc_names.get(c.doc_id),
                    ).model_dump(mode="json")
                    for c in raw_citations
                ]
                _push(
                    "structured",
                    {
                        "route": route_payload.model_dump(mode="json"),
                        "gated_structured_facts": gated.model_dump(mode="json"),
                        "structured_answer_text": structured_text,
                        "citations": citations_payload,
                        "warnings": list(warnings),
                    },
                )

            def _emit_evidence(highlights: list[dict[str, Any]]) -> None:
                if cancel_event.is_set() or not highlights:
                    return
                _push("evidence", {"highlights": list(highlights)})

            def _emit_token(delta: str) -> None:
                nonlocal streamed_chars, streamed_truncated
                if cancel_event.is_set() or not delta:
                    return
                if not streamed_truncated:
                    if streamed_chars + len(delta) <= _MAX_STREAM_BUFFER_CHARS:
                        streamed_chunks.append(delta)
                        streamed_chars += len(delta)
                    else:
                        streamed_truncated = True
                _push("token", {"delta": delta, "stage": "synthesizing"})

            def _worker() -> None:
                try:
                    if cancel_event.is_set():
                        return
                    call_kwargs: dict[str, Any] = {}
                    if supports_stage_callback:
                        call_kwargs["on_stage"] = _emit
                    if supports_structured_callback:
                        call_kwargs["on_structured"] = _emit_structured
                    if supports_evidence_callback:
                        call_kwargs["on_evidence"] = _emit_evidence
                    if supports_token_callback:
                        call_kwargs["on_token"] = _emit_token
                    if supports_cancel_event:
                        call_kwargs["cancel_event"] = cancel_event
                    result = answer_fn(scoped_body, **call_kwargs)
                    if cancel_event.is_set():
                        return
                    _push("done", result)
                except Exception as exc:  # noqa: BLE001 - report error over SSE cleanly
                    _audit_logger.error(
                        "Unhandled streaming error error=%s",
                        redact_secrets(f"{type(exc).__name__}: {exc}"),
                    )
                    _push(
                        "error",
                        {"code": "INTERNAL_ERROR", "message": "Internal server error."},
                    )
                finally:
                    if release_llm_slot is not None:
                        release_llm_slot()

            # Emit an immediate initial stage frame so TTFT stays sub-100ms.
            yield format_sse_event(
                "stage",
                {
                    "stage": "routing",
                    "label": STAGE_LABELS["routing"],
                    "detail": {},
                    "elapsed_ms": _elapsed_ms(),
                },
            )

            worker = threading.Thread(
                target=_worker,
                name="polymer-kb-sse-answer",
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

            try:
                while True:
                    try:
                        item = await asyncio.wait_for(
                            queue.get(),
                            timeout=keepalive_interval_s,
                        )
                    except TimeoutError:
                        yield ": keepalive\n\n"
                        continue
                    if item is None:
                        break
                    kind, payload = item
                    if kind == "stage":
                        stage_name, detail = payload
                        if stage_name == last_stage_name and not detail:
                            continue
                        last_stage_name = stage_name
                        yield format_sse_event(
                            "stage",
                            {
                                "stage": stage_name,
                                "label": STAGE_LABELS.get(stage_name, stage_name),
                                "detail": detail,
                                "elapsed_ms": _elapsed_ms(),
                            },
                        )
                    elif kind == "structured":
                        yield format_sse_event(
                            "structured",
                            {**payload, "elapsed_ms": _elapsed_ms()},
                        )
                    elif kind == "evidence":
                        yield format_sse_event(
                            "evidence",
                            {**payload, "elapsed_ms": _elapsed_ms()},
                        )
                    elif kind == "token":
                        yield format_sse_event(
                            "token",
                            {**payload, "elapsed_ms": _elapsed_ms()},
                        )
                    elif kind == "done":
                        if (
                            streamed_chunks and "".join(streamed_chunks).strip()
                        ) or streamed_truncated:
                            abstained = bool(_read_field(payload, "abstained", False))
                            final_answer = str(_read_field(payload, "answer_text", "") or "")
                            mech_text = _read_field(
                                payload, "mechanism_answer_text", None
                            )
                            verification_status = _read_field(
                                payload, "verification_status", None
                            )
                            verification_patch_count = int(
                                _read_field(payload, "verification_patch_count", 0) or 0
                            )
                            if abstained:
                                yield format_sse_event(
                                    "answer_abstained",
                                    {
                                        "answer_text": final_answer,
                                        "abstention_reason": _read_field(
                                            payload, "abstention_reason", None
                                        ),
                                        "verification_status": verification_status,
                                    },
                                )
                            else:
                                route = _read_field(payload, "route", None)
                                mode = _read_field(route, "mode", None)
                                if mode == "C":
                                    final_target = (
                                        str(mech_text) if mech_text is not None else ""
                                    )
                                else:
                                    final_target = final_answer
                                streamed_text = "".join(streamed_chunks)
                                if (
                                    streamed_truncated
                                    or final_target.strip() != streamed_text.strip()
                                ):
                                    yield format_sse_event(
                                        "answer_revised",
                                        {
                                            "answer_text": final_answer,
                                            "mechanism_answer_text": mech_text,
                                            "verification_status": verification_status,
                                            "verification_patch_count": (
                                                verification_patch_count
                                            ),
                                        },
                                    )
                        yield format_sse_event("done", payload)
                        break
                    elif kind == "error":
                        yield format_sse_event("error", payload)
                        break
            finally:
                cancel_event.set()

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    return router


__all__ = [
    "STAGE_LABELS",
    "create_streaming_router",
    "format_sse_event",
]
