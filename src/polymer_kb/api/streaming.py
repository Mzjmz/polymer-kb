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

from polymer_kb.api.schemas import AnswerRequest
from polymer_kb.runtime import redact_secrets

_audit_logger = logging.getLogger("polymer_kb.gateway.audit")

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


def _accepts_on_stage(fn: Callable[..., Any]) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if "on_stage" in params:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())


def _apply_scope(
    body: AnswerRequest,
    enforce_scope: Callable[[str], str],
) -> AnswerRequest:
    effective_scope = enforce_scope(body.caller_scope_filter)
    updates: dict[str, Any] = {}
    if effective_scope != body.caller_scope_filter:
        updates["caller_scope_filter"] = effective_scope
    if body.structured_query is not None:
        nested_scope = enforce_scope(body.structured_query.caller_scope_filter)
        if nested_scope != body.structured_query.caller_scope_filter:
            updates["structured_query"] = body.structured_query.model_copy(
                update={"caller_scope_filter": nested_scope}
            )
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

        async def event_stream() -> AsyncIterator[str]:
            started_at = time.perf_counter()
            loop = asyncio.get_running_loop()
            queue: asyncio.Queue[tuple[str, Any] | None] = asyncio.Queue()
            cancel_event = threading.Event()
            last_stage_name: str | None = "routing"
            release_llm_slot: Callable[[], None] | None = None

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

            def _worker() -> None:
                try:
                    if cancel_event.is_set():
                        return
                    if supports_stage_callback:
                        result = answer_fn(scoped_body, on_stage=_emit)
                    else:
                        result = answer_fn(scoped_body)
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
                    elif kind == "done":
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
