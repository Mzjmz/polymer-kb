"""Unified terminal entry points for the full ``polymer-kb`` lifecycle.

Query commands: ``ask``, ``chat``, ``serve``, ``status``, ``mcp``.
Lifecycle commands: ``db migrate``, ``ingest``, ``review``, ``sync worker``,
``sync reconcile``.
Experiment commands: ``exp-template``, ``exp-import``, ``exp-advise``.

Profiles select a PostgreSQL database and a vector index collection. Read
commands never write rows, never touch ``data/eval``, and redact configured
secrets before anything is printed. ``exp-import`` refuses non-dry-run writes
to the frozen ``v1`` database unless ``--allow-v1-write`` is passed explicitly.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import uvicorn

from polymer_kb.api.schemas import (
    AnswerRequest,
    AnswerResponse,
    ConversationTurnPayload,
    EvidenceSourceResponse,
)
from polymer_kb.api.service import PolymerKBService
from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.config import get_settings
from polymer_kb.query.multiturn import extract_turn_context
from polymer_kb.runtime import (
    PROFILES,
    ProfileTarget,
    build_runtime,
)
from polymer_kb.runtime import (
    redact_secrets as _runtime_redact_secrets,
)
from polymer_kb.runtime import (
    resolve_profile_target as _runtime_resolve_profile_target,
)
from polymer_kb.sync.milvus_store import MilvusIndexStore

_DEFAULT_DASHSCOPE_CLIENT = DashScopeClient
_DEFAULT_MILVUS_INDEX_STORE = MilvusIndexStore
_DEFAULT_SERVICE_CLS = PolymerKBService

_EXPERIMENTS = ("E0", "E1", "E2a", "E2b", "E3", "E4a", "E4b")
_HELP = """\
Commands:
  /help                     show this help
  /profile                  show profile, database, and collection
  /status                   show PostgreSQL, index, and outbox readiness
  /evidence <block_id>      show one in-scope source block
  /reset, /clear            clear multi-turn conversation context
  /quit, /exit              leave the chat
Any other non-empty line is a question.
"""


def _bind_api_classes() -> None:
    """Compatibility no-op shim; API schemas and service are imported at top level."""


def resolve_profile_target(
    *,
    profile: str = "v1",
    db_name: str | None = None,
    collection: str | None = None,
    database_url: str | None = None,
) -> ProfileTarget:
    """Map a profile plus optional overrides onto a database URL and collection."""

    return _runtime_resolve_profile_target(
        profile=profile,
        db_name=db_name,
        collection=collection,
        database_url=database_url,
        settings=get_settings(),
    )


def build_cli_service(
    target: ProfileTarget,
    *,
    direct: bool = False,
    enable_verification: bool = True,
) -> tuple[PolymerKBService, Callable[[], None]]:
    """Build a read-only service and a closer for the client and the store.

    ``direct`` sets ``trust_env=False`` so HTTP(S)_PROXY is ignored for
    domestic DashScope endpoints. The retriever keeps the same client for
    embedding, reranking, parsing, and Mode B synthesis.
    """

    handle = build_runtime(
        target,
        direct=direct,
        enable_verification=enable_verification,
        settings=get_settings(),
        dashscope_client_cls=(
            DashScopeClient if DashScopeClient is not _DEFAULT_DASHSCOPE_CLIENT else None
        ),
        index_store_cls=(
            MilvusIndexStore if MilvusIndexStore is not _DEFAULT_MILVUS_INDEX_STORE else None
        ),
        service_cls=PolymerKBService if PolymerKBService is not _DEFAULT_SERVICE_CLS else None,
    )
    return handle.service, handle.close


def format_answer_text(
    response: AnswerResponse,
    *,
    elapsed_ms: float | None = None,
    show_evidence_hint: bool = True,
) -> str:
    """Render one grounded answer for the terminal."""

    triggers = ",".join(response.route.trigger_reasons) or "-"
    elapsed = "-" if elapsed_ms is None else f"{elapsed_ms:.0f}ms"
    status = "abstained" if response.abstained else "answered"
    lines = [f"[Mode {response.route.mode}] {status} | triggers={triggers} | elapsed={elapsed}"]
    if response.abstained:
        reason = response.abstention_reason or "unspecified"
        lines.append(f"[ABSTAINED] reason={reason}")
        lines.append(response.answer_text)
    else:
        structured = (response.structured_answer_text or "").strip()
        mechanism = (response.mechanism_answer_text or "").strip()
        if structured:
            lines.append("Structured")
            lines.append(structured)
        if mechanism:
            lines.append("Mechanism")
            lines.append(mechanism)
        if not structured and not mechanism:
            lines.append(response.answer_text)
        verified = sum(1 for item in response.citations if item.verified)
        lines.append(f"Citations (verified/total): {verified}/{len(response.citations)}")
        for item in response.citations:
            lines.append(f"[{item.doc_id}|{item.block_id}|p.{item.page_no}]")
        if show_evidence_hint:
            lines.append("Tip: /evidence <block_id>")
    if response.warnings:
        lines.append("Warnings: " + "; ".join(response.warnings))
    return "\n".join(lines)


def format_evidence_text(evidence: EvidenceSourceResponse) -> str:
    """Render one evidence block for the terminal."""

    if evidence.property_audit is None:
        audit = "-"
    else:
        audit = json.dumps(evidence.property_audit, ensure_ascii=False, indent=2, default=str)
    lines = [
        f"found: {str(evidence.found).lower()}",
        f"reason: {_show(evidence.reason)}",
        f"block_id: {_show(evidence.block_id)}",
        f"doc_id: {_show(evidence.doc_id)}",
        f"file_name: {_show(evidence.file_name)}",
        f"block_type: {_show(evidence.block_type)}",
        f"page_no: {_show(evidence.page_no)}",
        f"section_path: {_show(evidence.section_path)}",
        "content_text:",
        _show(evidence.content_text),
        "linked_footnote_text:",
        _show(evidence.linked_footnote_text),
        "property_audit:",
        audit,
    ]
    return "\n".join(lines)


def redact_secrets(text: str) -> str:
    """Remove configured passwords, API keys, bearer tokens, and URL userinfo."""

    try:
        settings: Any = get_settings()
    except Exception:  # noqa: BLE001 - sentinel prevents a second get_settings() call
        settings = object()
    return _runtime_redact_secrets(text, settings=settings)


def create_app(
    service: PolymerKBService | None = None,
    *,
    ui_profile: str | None = None,
    ui_db_name: str | None = None,
    ui_collection_name: str | None = None,
    auth_policy: Any | None = None,
    enable_mcp_http: bool = True,
    enable_openai_compat: bool = False,
    cors_origins: Sequence[str] | None = None,
    max_concurrent_llm: int | None = None,
    llm_queue_timeout_s: float | None = None,
    max_queue_depth: int | None = None,
    llm_rate_limit_per_min: int | None = None,
    llm_rate_limit_burst: int | None = None,
    trusted_proxies: str | Sequence[str] | None = None,
    redis_url: str | None = None,
    metrics_registry: Any | None = None,
    audit_log_enabled: bool | None = None,
    audit_log_per_worker: bool | None = None,
    mcp_stateless_http: bool = True,
    web_dist_dir: Path | str | None = None,
    probe_token: str | None = None,
    probe_allow_cidrs: str | Sequence[str] | None = None,
    metrics_token: str | None = None,
    feedback_rate_limit_per_min: int | None = None,
    upload_reap_interval_s: float | None = None,
    upload_shutdown_timeout_s: float | None = None,
    outbox_bg_sync_enabled: bool | None = None,
    outbox_bg_sync_interval_s: float | None = None,
) -> Any:
    """Build the FastAPI app from Track A's factory, including UI profile hints."""

    from polymer_kb.api.app import create_app as app_factory

    return app_factory(
        service,
        ui_profile=ui_profile,
        ui_db_name=ui_db_name,
        ui_collection_name=ui_collection_name,
        auth_policy=auth_policy,
        enable_mcp_http=enable_mcp_http,
        enable_openai_compat=enable_openai_compat,
        cors_origins=cors_origins,
        max_concurrent_llm=max_concurrent_llm,
        llm_queue_timeout_s=llm_queue_timeout_s,
        max_queue_depth=max_queue_depth,
        llm_rate_limit_per_min=llm_rate_limit_per_min,
        llm_rate_limit_burst=llm_rate_limit_burst,
        trusted_proxies=trusted_proxies,
        redis_url=redis_url,
        metrics_registry=metrics_registry,
        audit_log_enabled=audit_log_enabled,
        audit_log_per_worker=audit_log_per_worker,
        mcp_stateless_http=mcp_stateless_http,
        web_dist_dir=web_dist_dir,
        probe_token=probe_token,
        probe_allow_cidrs=probe_allow_cidrs,
        metrics_token=metrics_token,
        feedback_rate_limit_per_min=feedback_rate_limit_per_min,
        upload_reap_interval_s=upload_reap_interval_s,
        upload_shutdown_timeout_s=upload_shutdown_timeout_s,
        outbox_bg_sync_enabled=outbox_bg_sync_enabled,
        outbox_bg_sync_interval_s=outbox_bg_sync_interval_s,
    )


def create_mcp_server(
    service: PolymerKBService | None = None,
    *,
    auth_policy: Any | None = None,
) -> Any:
    """Build the FastMCP server bound to ``service`` (lazy import)."""

    from polymer_kb.mcp.server import create_mcp_server as mcp_factory

    if auth_policy is not None:
        return mcp_factory(service, auth_policy=auth_policy)
    return mcp_factory(service)


def _configure_utf8_stdio() -> None:
    """Reconfigure stdio streams to UTF-8 so Unicode survives Windows GBK pipes."""

    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with suppress(OSError, ValueError, AttributeError):
                reconfigure(encoding="utf-8", errors="replace")


def main(argv: Sequence[str] | None = None) -> int:
    """Run any ``polymer-kb`` subcommand. Return a process status code."""

    _configure_utf8_stdio()
    raw_argv = list(sys.argv[1:]) if argv is None else list(argv)
    if raw_argv:
        head = raw_argv[0]
        rest = raw_argv[1:]
        try:
            if head == "ingest":
                return _dispatch_ingest(rest)
            if head == "review":
                return _dispatch_review(rest)
            if head == "sync":
                return _dispatch_sync(rest)
        except ValueError as exc:
            print(redact_secrets(str(exc)), file=sys.stderr)
            return 2
        except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
            _print_error(exc)
            return 1

    parser = _build_parser()
    try:
        args = parser.parse_args(raw_argv)
    except argparse.ArgumentError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2
    except SystemExit as exc:
        return _exit_code(exc)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help(sys.stderr)
        return 2
    try:
        return int(handler(args))
    except ValueError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        _print_error(exc)
        return 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polymer-kb",
        description="Unified polymer knowledge base CLI.",
    )
    subparsers = parser.add_subparsers(dest="command")

    ask = subparsers.add_parser("ask", help="Answer one question and exit.")
    _add_target_flags(ask)
    _add_query_flags(ask)
    ask.add_argument("--json", action="store_true", help="Print AnswerResponse JSON.")
    ask.add_argument("query", nargs="+", help="Question text. Separate words are joined.")
    ask.set_defaults(handler=_cmd_ask)

    chat = subparsers.add_parser("chat", help="Answer questions in a read-only REPL.")
    _add_target_flags(chat)
    _add_query_flags(chat)
    chat.set_defaults(handler=_cmd_chat)

    serve = subparsers.add_parser("serve", help="Serve the read-only HTTP API and Web UI.")
    _add_target_flags(serve)
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.add_argument(
        "--auth-mode",
        choices=("none", "api_key"),
        default=None,
        help="Gateway auth mode (defaults to GATEWAY_AUTH_MODE).",
    )
    serve.add_argument(
        "--no-mcp",
        action="store_true",
        help="Disable the Streamable HTTP /mcp mount.",
    )
    serve.add_argument(
        "--enable-openai-compat",
        action="store_true",
        help="Enable OpenAI-compatible /v1/models and /v1/chat/completions endpoints.",
    )
    serve.add_argument(
        "--allow-insecure-public",
        action="store_true",
        help="Allow non-loopback bind with auth_mode=none.",
    )
    serve.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Number of uvicorn worker processes (defaults to GATEWAY_WORKERS or 1).",
    )
    serve.add_argument(
        "--limit-concurrency",
        type=int,
        default=None,
        help="Uvicorn max concurrent connections (0 disables; defaults to GATEWAY_LIMIT_CONCURRENCY).",
    )
    serve.add_argument(
        "--timeout-graceful-shutdown",
        type=int,
        default=None,
        help="Graceful shutdown timeout in seconds (defaults to GATEWAY_TIMEOUT_GRACEFUL_SHUTDOWN or 30).",
    )
    serve.set_defaults(handler=_cmd_serve)

    status = subparsers.add_parser(
        "status",
        help="Check PostgreSQL, vector index, and outbox readiness.",
    )
    status.add_argument("--profile", choices=PROFILES, default="v1")
    status.add_argument("--db-name", default=None)
    status.add_argument("--collection", default=None)
    status.add_argument(
        "--direct",
        action="store_true",
        help="Ignore HTTP(S)_PROXY (trust_env=False) for domestic endpoints.",
    )
    status.add_argument("--json", action="store_true", help="Print ReadinessResponse JSON.")
    status.set_defaults(handler=_cmd_status)

    mcp_cmd = subparsers.add_parser("mcp", help="Run the FastMCP server (stdio or HTTP).")
    _add_target_flags(mcp_cmd)
    mcp_cmd.add_argument("--transport", choices=("stdio", "http"), default="stdio")
    mcp_cmd.add_argument("--host", default="127.0.0.1")
    mcp_cmd.add_argument("--port", type=int, default=8001)
    mcp_cmd.add_argument("--path", default="/mcp")
    mcp_cmd.add_argument(
        "--auth-mode",
        choices=("none", "api_key"),
        default=None,
        help="Gateway auth mode for HTTP transport (defaults to GATEWAY_AUTH_MODE).",
    )
    mcp_cmd.add_argument(
        "--allow-insecure-public",
        action="store_true",
        help="Allow non-loopback HTTP bind with auth_mode=none.",
    )
    mcp_cmd.set_defaults(handler=_cmd_mcp)

    db_cmd = subparsers.add_parser("db", help="Database maintenance commands.")
    db_sub = db_cmd.add_subparsers(dest="db_command")
    db_migrate = db_sub.add_parser(
        "migrate",
        help="Apply pending SQL migrations in sql/ to the target database.",
    )
    db_migrate.add_argument("--profile", choices=PROFILES, default="v1")
    db_migrate.add_argument("--db-name", default=None)
    db_migrate.add_argument("--database-url", default=None)
    db_migrate.set_defaults(handler=_cmd_db_migrate)
    db_cmd.set_defaults(handler=lambda _args: _print_subparser_help(db_cmd))

    # Forwarded subcommands (intercepted in main() so all underlying flags and --help work).
    subparsers.add_parser(
        "ingest",
        help="Parse and ingest one PDF document (forwards to polymer_kb.ingestion.pipeline).",
    )
    subparsers.add_parser(
        "review",
        help="Inspect or decide review-queue items (forwards to polymer_kb.ingestion.review_cli).",
    )
    sync_cmd = subparsers.add_parser(
        "sync",
        help="Run outbox sync worker or index reconciliation.",
    )
    sync_sub = sync_cmd.add_subparsers(dest="sync_command")
    sync_sub.add_parser(
        "worker",
        help="Fold milvus_sync_outbox into the hybrid index.",
    )
    sync_sub.add_parser(
        "reconcile",
        help="Compare PostgreSQL with the hybrid index and optionally repair it.",
    )

    exp_tpl = subparsers.add_parser(
        "exp-template",
        help="Generate a 7-sheet experiment workbook template (.xlsx).",
    )
    exp_tpl.add_argument("output_path", help="Destination .xlsx file path.")
    exp_tpl.add_argument(
        "--blank",
        action="store_true",
        help="Write headers only without sample PA66-GF30 demo rows.",
    )
    exp_tpl.set_defaults(handler=_cmd_exp_template)

    exp_imp = subparsers.add_parser(
        "exp-import",
        help="Validate and import a project experiment workbook (.xlsx/.json/CSV dir).",
    )
    exp_imp.add_argument("input_path", help="Path to .xlsx, .json, or CSV directory.")
    exp_imp.add_argument("--profile", choices=PROFILES, default="v1")
    exp_imp.add_argument("--db-name", default=None)
    exp_imp.add_argument("--collection", default=None)
    exp_imp.add_argument(
        "--direct",
        action="store_true",
        help="Ignore HTTP(S)_PROXY (trust_env=False) for domestic endpoints when syncing.",
    )
    exp_imp.add_argument(
        "--sync",
        action="store_true",
        help="Drain pending milvus_sync_outbox items after import.",
    )
    exp_imp.add_argument("--dry-run", action="store_true", help="Validate without writing to DB.")
    exp_imp.add_argument(
        "--no-outbox",
        action="store_true",
        help="Skip enqueueing synthetic experiment blocks into milvus_sync_outbox.",
    )
    exp_imp.add_argument(
        "--allow-v1-write",
        action="store_true",
        help="Allow non-dry-run import into the frozen v1 database.",
    )
    exp_imp.add_argument("--json", action="store_true", help="Print ImportResult JSON.")
    exp_imp.set_defaults(handler=_cmd_exp_import)

    exp_adv = subparsers.add_parser(
        "exp-advise",
        help="Analyze a project's experiment history and propose the next run (Mode D).",
    )
    exp_adv.add_argument("project_code", help="Project code (isolated scope project:<code>).")
    exp_adv.add_argument("query", nargs="+", help="Question or optimization goal.")
    exp_adv.add_argument("--profile", choices=PROFILES, default="v1")
    exp_adv.add_argument("--db-name", default=None)
    exp_adv.add_argument("--collection", default=None)
    exp_adv.add_argument(
        "--direct",
        action="store_true",
        help="Ignore HTTP(S)_PROXY (trust_env=False) for domestic endpoints.",
    )
    exp_adv.add_argument(
        "--no-literature",
        action="store_true",
        help="Skip public literature evidence retrieval.",
    )
    exp_adv.add_argument("--top-k", type=int, default=5)
    exp_adv.add_argument("--json", action="store_true", help="Print ExperimentAdviseResult JSON.")
    exp_adv.set_defaults(handler=_cmd_exp_advise)

    cache_gc = subparsers.add_parser(
        "cache-gc",
        help="Garbage-collect expired and oversized LLM disk cache entries.",
    )
    cache_gc.add_argument(
        "--cache-dir",
        default=None,
        help="Cache directory path (defaults to LLM_CACHE_DIR).",
    )
    cache_gc.add_argument(
        "--max-mb",
        type=int,
        default=None,
        help="Maximum cache size in MiB (defaults to LLM_CACHE_MAX_MB).",
    )
    cache_gc.add_argument(
        "--ttl-days",
        type=int,
        default=None,
        help="Maximum file age in days (defaults to LLM_CACHE_TTL_DAYS).",
    )
    cache_gc.add_argument(
        "--dry-run",
        action="store_true",
        help="Report candidate deletions without modifying files.",
    )
    cache_gc.add_argument("--json", action="store_true", help="Print GC summary JSON.")
    cache_gc.set_defaults(handler=_cmd_cache_gc)

    cache_migrate = subparsers.add_parser(
        "cache-migrate",
        help="Migrate legacy flat LLM disk cache files to 2-level shard directories.",
    )
    cache_migrate.add_argument(
        "--cache-dir",
        default=None,
        help="Cache directory path (defaults to LLM_CACHE_DIR).",
    )
    cache_migrate.add_argument(
        "--dry-run",
        action="store_true",
        help="Report candidate migrations without modifying files.",
    )
    cache_migrate.add_argument("--json", action="store_true", help="Print migration report JSON.")
    cache_migrate.set_defaults(handler=_cmd_cache_migrate)

    auth_cmd = subparsers.add_parser("auth", help="Authentication utility commands.")
    auth_sub = auth_cmd.add_subparsers(dest="auth_command")
    auth_hash_key = auth_sub.add_parser(
        "hash-key",
        help="Hash a plaintext API key for GATEWAY_API_KEYS_FILE / GATEWAY_API_KEYS_JSON.",
    )
    auth_hash_key.add_argument(
        "--algorithm",
        choices=("pbkdf2_sha256", "sha256"),
        default="pbkdf2_sha256",
        help="Hash algorithm (default: pbkdf2_sha256).",
    )
    auth_hash_key.add_argument(
        "--key",
        default=None,
        help="Plaintext API key (reads one line from stdin when omitted).",
    )
    auth_hash_key.set_defaults(handler=_cmd_auth_hash_key)
    auth_cmd.set_defaults(handler=lambda _args: _print_subparser_help(auth_cmd))
    return parser


def _build_sync_help_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="polymer-kb sync",
        description="Run outbox sync worker or index reconciliation.",
    )
    sub = parser.add_subparsers(dest="sync_command")
    sub.add_parser("worker", help="Fold milvus_sync_outbox into the hybrid index.")
    sub.add_parser(
        "reconcile",
        help="Compare PostgreSQL with the hybrid index and optionally repair it.",
    )
    return parser


def _add_target_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--profile", choices=PROFILES, default="v1")
    parser.add_argument("--db-name", default=None)
    parser.add_argument("--collection", default=None)
    parser.add_argument(
        "--direct",
        action="store_true",
        help="Ignore HTTP(S)_PROXY (trust_env=False) for domestic endpoints.",
    )
    parser.add_argument(
        "--no-verify",
        action="store_true",
        help="Disable Mode B stage-2 answer verification.",
    )


def _add_query_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--experiment-id", choices=_EXPERIMENTS, default="E4b")
    parser.add_argument("--scope", default="public")
    parser.add_argument("--cross-doc", action="store_true", default=False)
    parser.add_argument("--top-k", type=int, default=5)


def _cmd_ask(args: argparse.Namespace) -> int:
    query = " ".join(args.query).strip()
    if not query:
        print("query is required", file=sys.stderr)
        return 2
    if args.top_k < 1 or args.top_k > 50:
        print("top-k must be between 1 and 50", file=sys.stderr)
        return 2
    try:
        target = resolve_profile_target(
            profile=args.profile,
            db_name=args.db_name,
            collection=args.collection,
        )
    except ValueError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2
    close_all: Callable[[], None] | None = None
    try:
        service, close_all = build_cli_service(
            target,
            direct=bool(args.direct),
            enable_verification=not args.no_verify,
        )
        started = time.perf_counter()
        response = service.answer_query(_answer_request(args, query))
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        if args.json:
            print(response.model_dump_json(indent=2))
        else:
            print(format_answer_text(response, elapsed_ms=elapsed_ms, show_evidence_hint=False))
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        _print_error(exc)
        return 1
    finally:
        _close_quietly(close_all)


def _cmd_chat(args: argparse.Namespace) -> int:
    if args.top_k < 1 or args.top_k > 50:
        print("top-k must be between 1 and 50", file=sys.stderr)
        return 2
    try:
        target = resolve_profile_target(
            profile=args.profile,
            db_name=args.db_name,
            collection=args.collection,
        )
    except ValueError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2
    close_all: Callable[[], None] | None = None
    try:
        service, close_all = build_cli_service(
            target,
            direct=bool(args.direct),
            enable_verification=not args.no_verify,
        )
        _chat_loop(args, target, service)
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        _print_error(exc)
        return 1
    finally:
        _close_quietly(close_all)


def _build_serve_app_kwargs(
    target: ProfileTarget,
    settings: Any,
    *,
    auth_policy: Any,
    enable_mcp: bool,
    enable_openai: bool,
) -> dict[str, Any]:
    app_kwargs: dict[str, Any] = {
        "ui_profile": target.profile,
        "ui_db_name": target.db_name,
        "ui_collection_name": target.collection_name,
    }
    gateway_kwargs: dict[str, Any] = {
        "auth_policy": auth_policy,
        "enable_mcp_http": enable_mcp,
        "enable_openai_compat": enable_openai,
        "cors_origins": settings.cors_origins_list,
        "max_concurrent_llm": settings.gateway_max_concurrent_llm,
        "llm_queue_timeout_s": getattr(settings, "gateway_llm_queue_timeout_s", 15.0),
        "max_queue_depth": getattr(settings, "gateway_max_queue_depth", 64),
        "llm_rate_limit_per_min": getattr(settings, "gateway_llm_rate_limit_per_min", 0),
        "llm_rate_limit_burst": getattr(settings, "gateway_llm_rate_limit_burst", 0),
        "trusted_proxies": getattr(settings, "gateway_trusted_proxies", ""),
        "redis_url": getattr(settings, "gateway_redis_url", ""),
        "audit_log_enabled": settings.gateway_audit_log_enabled,
        "audit_log_per_worker": getattr(settings, "gateway_audit_log_per_worker", None),
        "mcp_stateless_http": getattr(settings, "gateway_mcp_stateless_http", True),
        "web_dist_dir": getattr(settings, "gateway_web_dist_dir", None),
        "probe_token": getattr(settings, "gateway_probe_token", None),
        "probe_allow_cidrs": getattr(settings, "gateway_probe_allow_cidrs", None),
        "metrics_token": getattr(settings, "gateway_metrics_token", None),
        "feedback_rate_limit_per_min": getattr(
            settings, "gateway_feedback_rate_limit_per_min", None
        ),
        "upload_reap_interval_s": getattr(settings, "gateway_upload_reap_interval_s", None),
        "upload_shutdown_timeout_s": getattr(
            settings, "gateway_upload_shutdown_timeout_s", None
        ),
        "outbox_bg_sync_enabled": getattr(settings, "gateway_outbox_bg_sync_enabled", None),
        "outbox_bg_sync_interval_s": getattr(
            settings, "gateway_outbox_bg_sync_interval_s", None
        ),
    }
    params = inspect.signature(create_app).parameters
    has_var_kw = any(param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values())
    for key, value in gateway_kwargs.items():
        if has_var_kw or key in params:
            app_kwargs[key] = value
    return app_kwargs


def create_serve_app_from_env() -> Any:
    """Top-level FastAPI factory used by ``uvicorn --workers N`` child processes."""

    from polymer_kb.api.auth import AuthPolicy

    settings = get_settings()
    profile = (os.environ.get("POLYMER_KB_SERVE_PROFILE") or "v1").strip() or "v1"
    db_name = _blank_or_none(os.environ.get("POLYMER_KB_SERVE_DB_NAME"))
    collection = _blank_or_none(os.environ.get("POLYMER_KB_SERVE_COLLECTION"))
    direct = os.environ.get("POLYMER_KB_SERVE_DIRECT", "").strip().lower() in {"1", "true", "yes"}
    no_verify = os.environ.get("POLYMER_KB_SERVE_NO_VERIFY", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }
    auth_mode_override = _blank_or_none(os.environ.get("POLYMER_KB_SERVE_AUTH_MODE"))
    no_mcp = os.environ.get("POLYMER_KB_SERVE_NO_MCP", "").strip().lower() in {"1", "true", "yes"}
    enable_openai_override = os.environ.get("POLYMER_KB_SERVE_ENABLE_OPENAI_COMPAT", "").strip().lower() in {
        "1",
        "true",
        "yes",
    }

    target = resolve_profile_target(
        profile=profile,
        db_name=db_name,
        collection=collection,
    )
    auth_mode = auth_mode_override or settings.gateway_auth_mode
    enable_mcp = (not no_mcp) and bool(settings.gateway_enable_mcp_http)
    enable_openai = bool(
        enable_openai_override or getattr(settings, "gateway_enable_openai_compat", False)
    )
    auth_policy = AuthPolicy.from_settings(settings, auth_mode=auth_mode)
    raw_worker_count = os.environ.get("POLYMER_KB_SERVE_WORKERS") or getattr(
        settings, "gateway_workers", 1
    )
    try:
        effective_workers = max(1, int(raw_worker_count or 1))
    except (TypeError, ValueError):
        effective_workers = 1
    if effective_workers > 1:
        from polymer_kb.api.middleware import configure_audit_logger

        worker_settings = (
            settings.model_copy(
                update={
                    "gateway_audit_log_per_worker": True,
                    "gateway_workers": effective_workers,
                }
            )
            if hasattr(settings, "model_copy")
            else settings
        )
        configure_audit_logger(worker_settings, per_worker=True)
    service, close_all = build_cli_service(
        target,
        direct=direct,
        enable_verification=not no_verify,
    )
    app_kwargs = _build_serve_app_kwargs(
        target,
        settings,
        auth_policy=auth_policy,
        enable_mcp=enable_mcp,
        enable_openai=enable_openai,
    )
    if effective_workers > 1:
        create_params = inspect.signature(create_app).parameters
        if "audit_log_per_worker" in create_params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in create_params.values()
        ):
            app_kwargs["audit_log_per_worker"] = True
    app = create_app(service, **app_kwargs)
    router = getattr(app, "router", None)
    orig_lifespan = getattr(router, "lifespan_context", None)
    if router is not None and callable(orig_lifespan):

        @asynccontextmanager
        async def _worker_lifespan(fastapi_app: Any) -> Any:
            try:
                async with orig_lifespan(fastapi_app):
                    yield
            finally:
                _close_quietly(close_all)

        router.lifespan_context = _worker_lifespan
    return app


def _cmd_serve(args: argparse.Namespace) -> int:
    from polymer_kb.api.auth import AuthPolicy, validate_public_bind_policy

    try:
        target = resolve_profile_target(
            profile=args.profile,
            db_name=args.db_name,
            collection=args.collection,
        )
    except ValueError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2

    settings = get_settings()
    auth_mode = args.auth_mode or settings.gateway_auth_mode
    allow_insecure = bool(
        args.allow_insecure_public or settings.gateway_allow_insecure_public_bind
    )
    enable_mcp = (not args.no_mcp) and bool(settings.gateway_enable_mcp_http)
    enable_openai = bool(
        args.enable_openai_compat or getattr(settings, "gateway_enable_openai_compat", False)
    )

    raw_workers = getattr(args, "workers", None)
    if raw_workers is None:
        raw_workers = getattr(settings, "gateway_workers", 1)
    workers = max(1, int(raw_workers or 1))

    raw_limit_concurrency = getattr(args, "limit_concurrency", None)
    if raw_limit_concurrency is None:
        raw_limit_concurrency = getattr(settings, "gateway_limit_concurrency", 0)
    limit_concurrency = int(raw_limit_concurrency or 0)

    raw_graceful = getattr(args, "timeout_graceful_shutdown", None)
    explicit_graceful = raw_graceful is not None
    if raw_graceful is None:
        raw_graceful = getattr(settings, "gateway_timeout_graceful_shutdown", 30)
    timeout_graceful_shutdown = max(1, int(raw_graceful or 30))

    try:
        auth_policy = AuthPolicy.from_settings(settings, auth_mode=auth_mode)
        validate_public_bind_policy(
            host=args.host,
            auth_mode=auth_mode,
            allow_insecure_public_bind=allow_insecure,
            database_url=getattr(settings, "database_url", None),
            pg_password=getattr(settings, "pg_password", None),
            deployment_profile=getattr(settings, "gateway_deployment_profile", "local_dev"),
            has_auth_credentials=bool(auth_policy.has_credentials),
            trusted_proxies=getattr(settings, "gateway_trusted_proxies", None),
            minio_secret_key=getattr(settings, "minio_secret_key", None),
            redis_url=getattr(settings, "gateway_redis_url", None),
            redis_require_tls=getattr(settings, "gateway_redis_require_tls", None),
            workers=workers,
        )
    except ValueError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2

    host = args.host
    port = args.port
    uvicorn_kwargs: dict[str, Any] = {"host": host, "port": port}
    if limit_concurrency > 0:
        uvicorn_kwargs["limit_concurrency"] = limit_concurrency
    if workers > 1 or explicit_graceful or timeout_graceful_shutdown != 30:
        uvicorn_kwargs["timeout_graceful_shutdown"] = timeout_graceful_shutdown

    if workers > 1:
        prev_serve_workers = os.environ.get("POLYMER_KB_SERVE_WORKERS")
        prev_audit_per_worker = os.environ.get("GATEWAY_AUDIT_LOG_PER_WORKER")
        os.environ["POLYMER_KB_SERVE_PROFILE"] = str(target.profile)
        os.environ["POLYMER_KB_SERVE_WORKERS"] = str(workers)
        os.environ["GATEWAY_AUDIT_LOG_PER_WORKER"] = "1"
        if args.db_name:
            os.environ["POLYMER_KB_SERVE_DB_NAME"] = str(args.db_name)
        else:
            os.environ.pop("POLYMER_KB_SERVE_DB_NAME", None)
        if args.collection:
            os.environ["POLYMER_KB_SERVE_COLLECTION"] = str(args.collection)
        else:
            os.environ.pop("POLYMER_KB_SERVE_COLLECTION", None)
        os.environ["POLYMER_KB_SERVE_DIRECT"] = "1" if args.direct else "0"
        os.environ["POLYMER_KB_SERVE_NO_VERIFY"] = "1" if args.no_verify else "0"
        if args.auth_mode:
            os.environ["POLYMER_KB_SERVE_AUTH_MODE"] = str(args.auth_mode)
        else:
            os.environ.pop("POLYMER_KB_SERVE_AUTH_MODE", None)
        os.environ["POLYMER_KB_SERVE_NO_MCP"] = "1" if args.no_mcp else "0"
        os.environ["POLYMER_KB_SERVE_ENABLE_OPENAI_COMPAT"] = (
            "1" if args.enable_openai_compat else "0"
        )
        print(f"Web UI: http://{host}:{port}/")
        print(f"Swagger: http://{host}:{port}/docs")
        if enable_mcp:
            print(f"MCP HTTP: http://{host}:{port}/mcp")
        if enable_openai:
            print(f"OpenAI Compat: http://{host}:{port}/v1")
        print(f"Auth: {auth_mode}")
        print(f"Workers: {workers}")
        print(f"Profile: {target.profile} db={target.db_name} collection={target.collection_name}")
        try:
            uvicorn.run(
                "polymer_kb.cli:create_serve_app_from_env",
                factory=True,
                workers=workers,
                **uvicorn_kwargs,
            )
            return 0
        except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
            _print_error(exc)
            return 1
        finally:
            if prev_serve_workers is None:
                os.environ.pop("POLYMER_KB_SERVE_WORKERS", None)
            else:
                os.environ["POLYMER_KB_SERVE_WORKERS"] = prev_serve_workers
            if prev_audit_per_worker is None:
                os.environ.pop("GATEWAY_AUDIT_LOG_PER_WORKER", None)
            else:
                os.environ["GATEWAY_AUDIT_LOG_PER_WORKER"] = prev_audit_per_worker

    close_all: Callable[[], None] | None = None
    try:
        service, close_all = build_cli_service(
            target,
            direct=bool(args.direct),
            enable_verification=not args.no_verify,
        )
        app_kwargs = _build_serve_app_kwargs(
            target,
            settings,
            auth_policy=auth_policy,
            enable_mcp=enable_mcp,
            enable_openai=enable_openai,
        )
        app = create_app(service, **app_kwargs)
        print(f"Web UI: http://{host}:{port}/")
        print(f"Swagger: http://{host}:{port}/docs")
        if enable_mcp:
            print(f"MCP HTTP: http://{host}:{port}/mcp")
        if enable_openai:
            print(f"OpenAI Compat: http://{host}:{port}/v1")
        print(f"Auth: {auth_mode}")
        print(f"Profile: {target.profile} db={target.db_name} collection={target.collection_name}")
        uvicorn.run(app, **uvicorn_kwargs)
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        _print_error(exc)
        return 1
    finally:
        _close_quietly(close_all)


def _cmd_status(args: argparse.Namespace) -> int:
    try:
        target = resolve_profile_target(
            profile=args.profile,
            db_name=args.db_name,
            collection=args.collection,
        )
    except ValueError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2
    close_all: Callable[[], None] | None = None
    try:
        service, close_all = build_cli_service(
            target,
            direct=bool(args.direct),
        )
        ready = service.readiness()
        if args.json:
            print(ready.model_dump_json(indent=2))
        else:
            _print_status_readiness(ready)
        return 0 if ready.status == "ready" else 1
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        _print_error(exc)
        return 1
    finally:
        _close_quietly(close_all)


def _cmd_mcp(args: argparse.Namespace) -> int:
    from polymer_kb.api.auth import AuthPolicy, validate_public_bind_policy

    try:
        target = resolve_profile_target(
            profile=args.profile,
            db_name=args.db_name,
            collection=args.collection,
        )
    except ValueError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2

    auth_policy: AuthPolicy | None = None
    settings: Any = None
    if args.transport == "http":
        settings = get_settings()
        effective_auth_mode = args.auth_mode or getattr(settings, "gateway_auth_mode", "none")
        allow_insecure = bool(
            args.allow_insecure_public
            or getattr(settings, "gateway_allow_insecure_public_bind", False)
        )
        try:
            auth_policy = AuthPolicy.from_settings(settings, auth_mode=effective_auth_mode)
            validate_public_bind_policy(
                host=args.host,
                auth_mode=effective_auth_mode,
                allow_insecure_public_bind=allow_insecure,
                database_url=getattr(settings, "database_url", None),
                pg_password=getattr(settings, "pg_password", None),
                deployment_profile=getattr(
                    settings, "gateway_deployment_profile", "local_dev"
                ),
                has_auth_credentials=bool(auth_policy.has_credentials),
                trusted_proxies=getattr(settings, "gateway_trusted_proxies", None),
                minio_secret_key=getattr(settings, "minio_secret_key", None),
                redis_url=getattr(settings, "gateway_redis_url", None),
                redis_require_tls=getattr(settings, "gateway_redis_require_tls", None),
            )
        except ValueError as exc:
            print(redact_secrets(str(exc)), file=sys.stderr)
            return 2

    close_all: Callable[[], None] | None = None
    try:
        service, close_all = build_cli_service(
            target,
            direct=bool(args.direct),
            enable_verification=not args.no_verify,
        )
        server_params = inspect.signature(create_mcp_server).parameters
        accepts_auth = "auth_policy" in server_params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in server_params.values()
        )
        if accepts_auth and auth_policy is not None:
            server = create_mcp_server(service, auth_policy=auth_policy)
        else:
            server = create_mcp_server(service)
        if args.transport == "http":
            stateless_http = bool(getattr(settings, "gateway_mcp_stateless_http", True))
            if hasattr(server, "http_app") and callable(server.http_app):
                from polymer_kb.api.middleware import GatewayGovernanceMiddleware

                http_app_kwargs: dict[str, Any] = {
                    "path": args.path,
                    "transport": "streamable-http",
                }
                http_app_params = inspect.signature(server.http_app).parameters
                if "stateless_http" in http_app_params or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in http_app_params.values()
                ):
                    http_app_kwargs["stateless_http"] = stateless_http
                http_app = server.http_app(**http_app_kwargs)

                mw_candidates: dict[str, Any] = {
                    "auth_policy": auth_policy,
                    "cors_origins": getattr(settings, "cors_origins_list", ()),
                    "max_concurrent_llm": getattr(settings, "gateway_max_concurrent_llm", 12),
                    "llm_queue_timeout_s": getattr(settings, "gateway_llm_queue_timeout_s", 15.0),
                    "max_queue_depth": getattr(settings, "gateway_max_queue_depth", 64),
                    "llm_rate_limit_per_min": getattr(
                        settings, "gateway_llm_rate_limit_per_min", 0
                    ),
                    "llm_rate_limit_burst": getattr(settings, "gateway_llm_rate_limit_burst", 0),
                    "trusted_proxies": getattr(settings, "gateway_trusted_proxies", ""),
                    "redis_url": getattr(settings, "gateway_redis_url", ""),
                    "audit_log_enabled": getattr(settings, "gateway_audit_log_enabled", True),
                }
                mw_params = inspect.signature(GatewayGovernanceMiddleware.__init__).parameters
                mw_has_var_kw = any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in mw_params.values()
                )
                mw_kwargs = {
                    key: value
                    for key, value in mw_candidates.items()
                    if mw_has_var_kw or key in mw_params
                }
                http_app.add_middleware(GatewayGovernanceMiddleware, **mw_kwargs)
                uvicorn.run(http_app, host=args.host, port=args.port)
            else:
                run_kwargs: dict[str, Any] = {
                    "transport": "streamable-http",
                    "host": args.host,
                    "port": args.port,
                    "path": args.path,
                }
                run_params = inspect.signature(server.run).parameters
                if "stateless_http" in run_params or any(
                    p.kind is inspect.Parameter.VAR_KEYWORD for p in run_params.values()
                ):
                    run_kwargs["stateless_http"] = stateless_http
                server.run(**run_kwargs)
        else:
            server.run(transport="stdio")
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        _print_error(exc)
        return 1
    finally:
        _close_quietly(close_all)


def _cmd_cache_gc(args: argparse.Namespace) -> int:
    from polymer_kb.clients.dashscope import gc_llm_cache

    settings = get_settings()
    cache_dir = Path(args.cache_dir) if args.cache_dir else settings.llm_cache_dir
    max_mb = settings.llm_cache_max_mb if args.max_mb is None else int(args.max_mb)
    ttl_days = settings.llm_cache_ttl_days if args.ttl_days is None else int(args.ttl_days)
    summary = gc_llm_cache(
        cache_dir,
        max_mb=max_mb,
        ttl_days=ttl_days,
        dry_run=bool(args.dry_run),
    )
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        mode = "dry-run" if summary["dry_run"] else "applied"
        print(
            f"cache-gc ({mode}): dir={cache_dir} "
            f"scanned={summary['scanned_files']} ({summary['scanned_bytes']}B) "
            f"expired={summary['expired_files']} evicted={summary['evicted_files']} "
            f"deleted={summary['deleted_files']} freed={summary['freed_bytes']}B "
            f"remaining={summary['remaining_files']} ({summary['remaining_bytes']}B)"
        )
    return 0


def _cmd_cache_migrate(args: argparse.Namespace) -> int:
    from polymer_kb.clients.dashscope import migrate_llm_cache_to_sharded

    settings = get_settings()
    cache_dir = Path(args.cache_dir) if args.cache_dir else settings.llm_cache_dir
    report = migrate_llm_cache_to_sharded(
        cache_dir,
        dry_run=bool(args.dry_run),
    )
    payload = report.as_dict()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        mode = "dry-run" if payload["dry_run"] else "applied"
        print(
            f"cache-migrate ({mode}): dir={cache_dir} "
            f"scanned={payload['scanned_files']} migrated={payload['migrated_files']} "
            f"deduplicated={payload['deduplicated_files']} skipped={payload['skipped_files']} "
            f"errors={len(payload['errors'])}"
        )
        for err in payload["errors"]:
            print(redact_secrets(err), file=sys.stderr)
    return 1 if payload["errors"] else 0


def _cmd_auth_hash_key(args: argparse.Namespace) -> int:
    import getpass

    from polymer_kb.api.auth import hash_api_key

    raw_key = args.key
    if raw_key is None:
        raw_key = getpass.getpass("API key: ") if sys.stdin.isatty() else sys.stdin.readline()
    cleaned = raw_key.strip()
    if not cleaned:
        print("API key must be non-empty.", file=sys.stderr)
        return 2
    encoded = hash_api_key(cleaned, algorithm=args.algorithm)
    print(encoded)
    return 0


def _cmd_db_migrate(args: argparse.Namespace) -> int:
    from polymer_kb.db import migrate as migrate_mod

    explicit_url = _blank_or_none(args.database_url)
    if explicit_url is not None:
        url = explicit_url
    else:
        target = resolve_profile_target(profile=args.profile, db_name=args.db_name)
        url = target.database_url
    return _call_module_main(migrate_mod.main, ["--database-url", url])


def _dispatch_ingest(rest: Sequence[str]) -> int:
    from polymer_kb.ingestion import pipeline as pipeline_mod

    forwarded = _prepare_forwarded_args(rest, allow_collection=False)
    return _call_module_main(pipeline_mod.main, ["ingest", *forwarded])


def _dispatch_review(rest: Sequence[str]) -> int:
    from polymer_kb.ingestion import review_cli as review_mod

    forwarded = _prepare_forwarded_args(rest, allow_collection=False)
    return _call_module_main(review_mod.main, forwarded)


def _dispatch_sync(rest: Sequence[str]) -> int:
    if not rest:
        _build_sync_help_parser().print_help(sys.stderr)
        return 2
    sub = rest[0]
    sub_rest = rest[1:]
    if sub in {"-h", "--help"}:
        _build_sync_help_parser().print_help(sys.stdout)
        return 0
    if sub == "worker":
        from polymer_kb.sync import worker as worker_mod

        forwarded = _prepare_forwarded_args(sub_rest, allow_collection=True)
        return _call_module_main(worker_mod.main, forwarded)
    if sub == "reconcile":
        from polymer_kb.sync import reconcile as reconcile_mod

        forwarded = _prepare_forwarded_args(sub_rest, allow_collection=True)
        return _call_module_main(reconcile_mod.main, forwarded)
    print(f"unknown sync subcommand: {sub!r}", file=sys.stderr)
    _build_sync_help_parser().print_help(sys.stderr)
    return 2


def _prepare_forwarded_args(
    args: Sequence[str],
    *,
    allow_collection: bool,
) -> list[str]:
    profile, db_name, collection, forwarded = _extract_target_flags(
        args,
        allow_collection=allow_collection,
    )
    if _is_help_requested(forwarded):
        return forwarded
    has_db_url = _has_flag(forwarded, "--database-url")
    has_col_name = _has_flag(forwarded, "--collection-name")
    if profile is not None or db_name is not None or collection is not None:
        target = resolve_profile_target(
            profile=profile if profile is not None else "v1",
            db_name=db_name,
            collection=collection,
        )
        if not has_db_url and (profile is not None or db_name is not None):
            forwarded.extend(["--database-url", target.database_url])
        if allow_collection and not has_col_name and (profile is not None or collection is not None):
            forwarded.extend(["--collection-name", target.collection_name])
    return forwarded


def _extract_target_flags(
    args: Sequence[str],
    *,
    allow_collection: bool,
) -> tuple[str | None, str | None, str | None, list[str]]:
    profile: str | None = None
    db_name: str | None = None
    collection: str | None = None
    forwarded: list[str] = []
    idx = 0
    raw = list(args)
    while idx < len(raw):
        token = raw[idx]
        if token == "--":
            forwarded.extend(raw[idx:])
            break
        if token == "--profile":
            profile, idx = _take_flag_value(raw, idx, "--profile")
            _validate_profile(profile)
            continue
        if token.startswith("--profile="):
            profile = token.partition("=")[2]
            _validate_profile(profile)
            idx += 1
            continue
        if token == "--db-name":
            db_name, idx = _take_flag_value(raw, idx, "--db-name")
            continue
        if token.startswith("--db-name="):
            db_name = token.partition("=")[2]
            idx += 1
            continue
        if allow_collection and token == "--collection":
            collection, idx = _take_flag_value(raw, idx, "--collection")
            continue
        if allow_collection and token.startswith("--collection="):
            collection = token.partition("=")[2]
            idx += 1
            continue
        forwarded.append(token)
        idx += 1
    return profile, db_name, collection, forwarded


def _take_flag_value(raw: Sequence[str], idx: int, flag: str) -> tuple[str, int]:
    if idx + 1 >= len(raw):
        raise ValueError(f"{flag} requires a value")
    return raw[idx + 1], idx + 2


def _validate_profile(profile: str) -> None:
    if profile not in PROFILES:
        raise ValueError(f"unknown profile: {profile!r}")


def _has_flag(args: Sequence[str], flag: str) -> bool:
    prefix = f"{flag}="
    for token in args:
        if token == "--":
            break
        if token == flag or token.startswith(prefix):
            return True
    return False


def _is_help_requested(args: Sequence[str]) -> bool:
    for token in args:
        if token == "--":
            break
        if token in {"-h", "--help"}:
            return True
    return False


def _call_module_main(fn: Callable[[list[str]], int], argv: list[str]) -> int:
    try:
        return int(fn(argv))
    except SystemExit as exc:
        return _exit_code(exc)


def _exit_code(exc: SystemExit) -> int:
    code = exc.code
    if code is None or code == 0:
        return 0
    return code if isinstance(code, int) else 2


def _print_subparser_help(parser: argparse.ArgumentParser) -> int:
    parser.print_help(sys.stderr)
    return 2


def format_advise_text(result: Any) -> str:
    """Render one Mode D ExperimentAdviseResult for the terminal."""

    snapshot = result.snapshot
    status = "abstained" if result.abstained else "advised"
    lines = [
        (
            f"[Mode D] {status} | project={result.project_code} "
            f"scope={snapshot.scope_tag} runs={snapshot.run_count}"
        ),
    ]
    if result.abstained and result.abstention_reason:
        lines.append(f"[ABSTAINED] reason={result.abstention_reason}")

    if snapshot.target_gaps:
        lines.append("Target Gaps:")
        for gap in snapshot.target_gaps:
            state = "MET" if gap.met else "UNMET"
            best = (
                f"{gap.best_run_code}={gap.best_value_display}"
                if gap.best_run_code or gap.best_value_display
                else "-"
            )
            note = f" ({gap.status_note})" if gap.status_note else ""
            lines.append(
                f"  - [{state}] {gap.property_name_std} {gap.op} {gap.target_display} "
                f"| best={best}{note}"
            )

    if snapshot.redlines:
        lines.append("Redlines:")
        for redline in snapshot.redlines:
            cat = f"[{redline.failure_category}] " if redline.failure_category else ""
            hint = f" | hint={redline.formulation_hint}" if redline.formulation_hint else ""
            lines.append(
                f"  - ({redline.severity}) {redline.run_code}: {cat}{redline.summary_text}{hint}"
            )

    if result.guardrail_warnings:
        lines.append("Guardrail Warnings:")
        for warning in result.guardrail_warnings:
            lines.append(f"  - ({warning.severity}) {warning.code}: {warning.message}")

    lines.append("Proposal:")
    lines.append(result.proposal_text)

    if result.literature_refs:
        lines.append("External Literature Refs:")
        for ref in result.literature_refs:
            label = f"{ref.file_name} " if ref.file_name else ""
            lines.append(f"  - {label}[{ref.doc_id}|{ref.block_id}|p.{ref.page_no}]")
    return "\n".join(lines)


def _cmd_exp_template(args: argparse.Namespace) -> int:
    from polymer_kb.experiments.spreadsheet import STANDARD_SHEETS, write_experiment_template_xlsx

    out = write_experiment_template_xlsx(Path(args.output_path), include_sample=not args.blank)
    mode_label = "blank" if args.blank else "sample"
    print(f"Generated {mode_label} experiment template: {out}")
    print(f"Sheets ({len(STANDARD_SHEETS)}): {', '.join(STANDARD_SHEETS)}")
    return 0


def _load_project_exp_doc_ids(database_url: str, scope_tag: str) -> list[str]:
    """Return all ``LAB_EXPERIMENT`` document IDs belonging to ``scope_tag``."""

    if not isinstance(scope_tag, str) or not scope_tag.startswith("project:"):
        return []

    from polymer_kb.db import connect

    with connect(database_url) as conn:
        rows = conn.execute(
            """
            SELECT doc_id
            FROM raw_documents
            WHERE scope_tag = %(scope_tag)s
              AND doc_type = 'LAB_EXPERIMENT'
            ORDER BY doc_id
            """,
            {"scope_tag": scope_tag},
        ).fetchall()
    return [str(row["doc_id"] if isinstance(row, dict) else row[0]) for row in rows]


def _sync_outbox_for_target(
    target: ProfileTarget,
    *,
    direct: bool = False,
    doc_ids: Sequence[str] | None = None,
) -> Any:
    """Drain pending outbox items for ``target`` using ``MilvusSyncWorker``."""

    from polymer_kb.sync import create_index_store
    from polymer_kb.sync.worker import MilvusSyncWorker, SyncBatchSummary, dashscope_embedder

    if doc_ids is not None:
        normalized_doc_ids: tuple[str, ...] | None = tuple(
            str(doc_id).strip() for doc_id in doc_ids if str(doc_id).strip()
        )
        if not normalized_doc_ids:
            return SyncBatchSummary()
    else:
        normalized_doc_ids = None

    settings = get_settings()
    client = DashScopeClient(
        settings.llm_cache_dir,
        api_key=settings.dashscope_api_key,
        base_url=settings.dashscope_base_url,
        trust_env=not direct,
        tenant_prefix=getattr(settings, "llm_cache_tenant_prefix", ""),
        circuit_breaker_threshold=getattr(settings, "gateway_circuit_breaker_threshold", 5),
        circuit_breaker_reset_s=getattr(settings, "gateway_circuit_breaker_reset_s", 30.0),
    )
    store = create_index_store(
        settings,
        collection_name=target.collection_name,
        database_url=target.database_url,
    )
    try:
        worker = MilvusSyncWorker(
            target.database_url,
            store,
            dashscope_embedder(client),
        )
        if normalized_doc_ids is not None:
            return worker.drain(doc_ids=normalized_doc_ids)
        return worker.drain()
    finally:
        try:
            closer = getattr(store, "close", None)
            if callable(closer):
                closer()
        finally:
            client.close()


def _cmd_exp_import(args: argparse.Namespace) -> int:
    try:
        target = resolve_profile_target(
            profile=args.profile,
            db_name=args.db_name,
            collection=getattr(args, "collection", None),
        )
    except ValueError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2

    frozen_db = get_settings().pg_database
    if not args.dry_run and target.db_name == frozen_db and not args.allow_v1_write:
        print(
            f"Refusing non-dry-run write to frozen v1 database '{frozen_db}'. "
            "Use --dry-run to validate, --profile stress100 or --db-name <isolated_db> "
            "for an isolated target, or pass --allow-v1-write to override.",
            file=sys.stderr,
        )
        return 2

    from polymer_kb.experiments.importer import import_experiment_file

    result = import_experiment_file(
        Path(args.input_path),
        database_url=target.database_url,
        dry_run=bool(args.dry_run),
        enqueue_outbox=not args.no_outbox,
    )
    should_sync = (
        bool(result.valid)
        and bool(getattr(args, "sync", False))
        and not args.dry_run
        and not args.no_outbox
    )
    sync_summary: Any = None
    if should_sync and int(getattr(result, "outbox_enqueued", 0) or 0) > 0:
        sync_sig = inspect.signature(_sync_outbox_for_target)
        if "doc_ids" in sync_sig.parameters:
            project_doc_ids = _load_project_exp_doc_ids(
                target.database_url,
                result.scope_tag,
            )
            if project_doc_ids:
                sync_summary = _sync_outbox_for_target(
                    target,
                    direct=bool(getattr(args, "direct", False)),
                    doc_ids=project_doc_ids,
                )
        else:
            sync_summary = _sync_outbox_for_target(
                target,
                direct=bool(getattr(args, "direct", False)),
            )
    if args.json:
        if sync_summary is not None:
            payload = result.model_dump(mode="json")
            payload["sync_summary"] = (
                sync_summary.as_dict()
                if hasattr(sync_summary, "as_dict")
                else sync_summary
            )
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(result.model_dump_json(indent=2))
    else:
        print(f"project_code: {result.project_code}")
        print(f"scope_tag: {result.scope_tag}")
        print(f"valid: {result.valid}")
        print(f"runs_imported: {result.runs_imported}")
        print(f"properties_imported: {result.properties_imported}")
        print(f"outcomes_imported: {result.outcomes_imported}")
        print(f"outbox_enqueued: {result.outbox_enqueued}")
        issues = getattr(result, "issues", None)
        if issues is None:
            issues = getattr(result, "validation_issues", [])
        if issues:
            print(f"issues ({len(issues)}):")
            for issue in issues:
                sev = getattr(issue, "severity", "info")
                run_code = getattr(issue, "run_code", None)
                field = getattr(issue, "field", "")
                msg = getattr(issue, "message", str(issue))
                prefix = f"[{sev}]" + (f" {run_code}" if run_code else "")
                loc = f" {field}:" if field else ""
                print(f"  - {prefix}{loc} {msg}")
        if sync_summary is not None:
            summary_data = (
                sync_summary.as_dict()
                if hasattr(sync_summary, "as_dict")
                else sync_summary
            )
            print(f"sync_summary: {json.dumps(summary_data, ensure_ascii=False)}")
        elif (
            result.valid
            and not args.dry_run
            and not args.no_outbox
            and result.outbox_enqueued > 0
        ):
            print(
                f"Tip: {result.outbox_enqueued} outbox item(s) pending; "
                "pass --sync or run 'python -m polymer_kb.sync.worker' to index them."
            )
    sync_failed = False
    if sync_summary is not None:
        if isinstance(sync_summary, dict):
            sync_failed = int(sync_summary.get("failed_chunks", 0) or 0) > 0
        else:
            sync_failed = int(getattr(sync_summary, "failed_chunks", 0) or 0) > 0
    return 0 if (result.valid and not sync_failed) else 1


def _cmd_exp_advise(args: argparse.Namespace) -> int:
    from polymer_kb.experiments.models import project_scope_tag

    query = " ".join(args.query).strip()
    if not query:
        print("query is required", file=sys.stderr)
        return 2
    if args.top_k < 1 or args.top_k > 20:
        print("top-k must be between 1 and 20", file=sys.stderr)
        return 2
    try:
        scope = project_scope_tag(args.project_code)
        target = resolve_profile_target(
            profile=args.profile,
            db_name=args.db_name,
            collection=args.collection,
        )
    except ValueError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2

    from polymer_kb.api.schemas import ExperimentAdviseRequest

    close_all: Callable[[], None] | None = None
    try:
        service, close_all = build_cli_service(target, direct=bool(args.direct))
        result = service.advise_next_experiment(
            args.project_code,
            ExperimentAdviseRequest(
                query=query,
                caller_scope_filter=scope,
                include_literature=not args.no_literature,
                top_k=args.top_k,
            ),
        )
        if result is None:
            print(
                f"Project '{args.project_code}' not found or out of scope ({scope}).",
                file=sys.stderr,
            )
            return 1
        if args.json:
            print(result.model_dump_json(indent=2))
        else:
            print(format_advise_text(result))
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        _print_error(exc)
        return 1
    finally:
        _close_quietly(close_all)


def _chat_loop(args: argparse.Namespace, target: ProfileTarget, service: PolymerKBService) -> None:
    print(
        "Polymer-KB Chat | "
        f"profile={target.profile} db={target.db_name} collection={target.collection_name} | "
        "/help /status /evidence <block_id> /reset /quit"
    )
    history: list[ConversationTurnPayload] = []
    while True:
        try:
            line = input("polymer-kb> ")
        except EOFError:
            print()
            return
        except KeyboardInterrupt:
            print()
            return
        try:
            if _dispatch_chat_line(args, target, service, line, history=history):
                return
        except KeyboardInterrupt:
            print()
            return
        except Exception as exc:  # noqa: BLE001 - one bad turn must not kill the REPL
            _print_error(exc)


def _dispatch_chat_line(
    args: argparse.Namespace,
    target: ProfileTarget,
    service: PolymerKBService,
    line: str,
    *,
    history: list[ConversationTurnPayload] | None = None,
) -> bool:
    """Handle one chat line. Return True when the REPL should stop."""

    text = line.strip()
    if not text:
        return False
    if text in {"/quit", "/exit"}:
        return True
    if text == "/help":
        print(_HELP, end="")
        return False
    if text in {"/reset", "/clear"}:
        if history is not None:
            history.clear()
        print("Conversation context cleared.")
        return False
    if text == "/profile":
        print(f"profile={target.profile} db={target.db_name} collection={target.collection_name}")
        return False
    if text == "/status":
        _print_status(service)
        return False
    if text == "/evidence" or text.startswith("/evidence "):
        block_id = text.partition(" ")[2].strip()
        if not block_id:
            print("usage: /evidence <block_id>", file=sys.stderr)
            return False
        evidence = service.get_evidence_source(block_id, caller_scope_filter=args.scope)
        print(format_evidence_text(evidence))
        return False
    if text.startswith("/"):
        print(f"unknown command: {text.split()[0]}", file=sys.stderr)
        return False
    started = time.perf_counter()
    req = _answer_request(args, text, history=history[-6:] if history else None)
    response = service.answer_query(req)
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    if response.resolved_query and response.resolved_query != text:
        print(f"Context rewrite: {response.resolved_query}")
    print(format_answer_text(response, elapsed_ms=elapsed_ms, show_evidence_hint=True))
    if history is not None:
        turn = extract_turn_context(response.resolved_query or text, response)
        history.append(
            ConversationTurnPayload(
                query=turn.query[:4000],
                answer_summary=turn.answer_summary[:500],
                mode=turn.mode,
                grades=list(turn.grades)[:20],
                polymer_families=list(turn.polymer_families)[:10],
                properties=list(turn.properties)[:20],
                condition_state=turn.condition_state,
            )
        )
        del history[:-6]
    return False


def _print_status(service: PolymerKBService) -> None:
    _print_status_readiness(service.readiness())


def _print_status_readiness(ready: Any) -> None:
    print(
        f"status={ready.status} postgres_ok={ready.postgres_ok} index_ok={ready.index_ok} "
        f"retrieval_backend={ready.retrieval_backend} documents_ready={ready.documents_ready} "
        f"active_blocks={ready.active_blocks} searchable_properties={ready.searchable_properties} "
        f"outbox_pending={ready.outbox_pending}"
    )
    if ready.detail:
        print(f"detail={ready.detail}")


def _answer_request(
    args: argparse.Namespace,
    query: str,
    *,
    history: Sequence[ConversationTurnPayload] | None = None,
) -> AnswerRequest:
    return AnswerRequest(
        query=query,
        caller_scope_filter=args.scope,
        allow_cross_doc_join=bool(args.cross_doc),
        experiment_id=args.experiment_id,
        top_k=args.top_k,
        conversation_history=list(history) if history else [],
    )


def _close_quietly(close_all: Callable[[], None] | None) -> None:
    if close_all is None:
        return
    try:
        close_all()
    except Exception as exc:  # noqa: BLE001 - closing must not hide the command result
        _print_error(exc)


def _print_error(exc: BaseException) -> None:
    print(redact_secrets(f"{type(exc).__name__}: {exc}"), file=sys.stderr)


def _blank_or_none(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def _show(value: object) -> str:
    if value is None or value == "":
        return "-"
    return str(value)


if __name__ == "__main__":
    raise SystemExit(main())
