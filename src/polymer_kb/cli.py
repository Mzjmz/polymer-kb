"""Terminal entry points: ``ask``, ``chat``, ``serve``, and ``exp-*``.

Profiles select a PostgreSQL database and a Milvus collection. Read commands
never write rows, never touch ``data/eval``, and redact configured secrets
before anything is printed. ``exp-import`` refuses non-dry-run writes to the
frozen ``v1`` database unless ``--allow-v1-write`` is passed explicitly.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import uvicorn

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.config import get_settings
from polymer_kb.query.reranker import dashscope_reranker
from polymer_kb.query.retriever import HybridRetriever
from polymer_kb.query.router import dashscope_structured_query_parser
from polymer_kb.sync.milvus_store import MilvusIndexStore
from polymer_kb.sync.worker import dashscope_embedder

AnswerRequest, AnswerResponse, EvidenceSourceResponse, PolymerKBService = (
    None,
    None,
    None,
    None,
)

PROFILES = ("v1", "stress100")
_EXPERIMENTS = ("E0", "E1", "E2a", "E2b", "E3", "E4a", "E4b")
_V1_COLLECTION = "polymer_knowledge_chunks"
_STRESS_DB = "polymer_kb_stress100"
_STRESS_COLLECTION = "polymer_knowledge_chunks_stress100"
_BEARER_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_URL_USERINFO_RE = re.compile(r"://[^/\s:@]+:[^/\s@]*@")
_HELP = """\
Commands:
  /help                     show this help
  /profile                  show profile, database, and collection
  /status                   show PostgreSQL, Milvus, and outbox readiness
  /evidence <block_id>      show one in-scope source block
  /quit, /exit              leave the chat
Any other non-empty line is a question.
"""


@dataclass(frozen=True, slots=True)
class ProfileTarget:
    """Resolved read-only database and collection for one CLI invocation."""

    profile: str
    db_name: str
    collection_name: str
    database_url: str


def _bind_api_classes() -> None:
    """Import service models without requiring the Web UI module.

    ``polymer_kb.api`` re-exports the FastAPI app. While that app imports a UI
    module that is not importable yet, load ``schemas`` and ``service`` directly.
    """

    global AnswerRequest, AnswerResponse, EvidenceSourceResponse, PolymerKBService
    if (
        AnswerRequest is not None
        and AnswerResponse is not None
        and EvidenceSourceResponse is not None
        and PolymerKBService is not None
    ):
        return
    try:
        from polymer_kb.api.schemas import AnswerRequest as request_cls
        from polymer_kb.api.schemas import AnswerResponse as response_cls
        from polymer_kb.api.schemas import EvidenceSourceResponse as evidence_cls
        from polymer_kb.api.service import PolymerKBService as service_cls
    except ModuleNotFoundError as exc:
        if exc.name != "polymer_kb.api.ui":
            raise
        request_cls, response_cls, evidence_cls, service_cls = _load_api_without_ui()
    if AnswerRequest is None:
        AnswerRequest = request_cls
    if AnswerResponse is None:
        AnswerResponse = response_cls
    if EvidenceSourceResponse is None:
        EvidenceSourceResponse = evidence_cls
    if PolymerKBService is None:
        PolymerKBService = service_cls


def _load_api_without_ui() -> tuple[Any, Any, Any, Any]:
    import importlib.util
    import types

    api_dir = Path(__file__).resolve().parent / "api"
    package_name = "polymer_kb.api"
    package = sys.modules.get(package_name)
    if package is None:
        package = types.ModuleType(package_name)
        package.__path__ = [str(api_dir)]  # type: ignore[attr-defined]
        package.__package__ = package_name
        sys.modules[package_name] = package

    def load(name: str) -> Any:
        qualified = f"{package_name}.{name}"
        cached = sys.modules.get(qualified)
        if cached is not None:
            return cached
        spec = importlib.util.spec_from_file_location(qualified, api_dir / f"{name}.py")
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load {qualified}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[qualified] = module
        spec.loader.exec_module(module)
        setattr(package, name, module)
        return module

    schemas = load("schemas")
    service = load("service")
    return (
        schemas.AnswerRequest,
        schemas.AnswerResponse,
        schemas.EvidenceSourceResponse,
        service.PolymerKBService,
    )


def resolve_profile_target(
    *,
    profile: str = "v1",
    db_name: str | None = None,
    collection: str | None = None,
) -> ProfileTarget:
    """Map a profile plus optional overrides onto a database URL and collection.

    ``v1`` uses ``settings.pg_database`` and ``polymer_knowledge_chunks``.
    ``stress100`` uses ``polymer_kb_stress100`` and
    ``polymer_knowledge_chunks_stress100``. ``db_name`` and ``collection``
    replace those defaults when they are non-empty.
    """

    if profile not in PROFILES:
        raise ValueError(f"unknown profile: {profile!r}")
    settings = get_settings()
    if profile == "stress100":
        default_db = _STRESS_DB
        default_collection = _STRESS_COLLECTION
    else:
        default_db = settings.pg_database
        default_collection = _V1_COLLECTION
    resolved_db = _override(db_name, default_db)
    resolved_collection = _override(collection, default_collection)
    user = quote_plus(settings.pg_user)
    password = quote_plus(settings.pg_password)
    database_url = (
        f"postgresql://{user}:{password}@{settings.pg_host}:{settings.pg_port}/{resolved_db}"
    )
    return ProfileTarget(
        profile=profile,
        db_name=resolved_db,
        collection_name=resolved_collection,
        database_url=database_url,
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

    _bind_api_classes()
    settings = get_settings()
    client = DashScopeClient(
        settings.llm_cache_dir,
        api_key=settings.dashscope_api_key,
        base_url=settings.dashscope_base_url,
        trust_env=not direct,
    )
    store = MilvusIndexStore(settings.milvus_uri, collection_name=target.collection_name)
    retriever = HybridRetriever(
        index_store=store,
        embed_fn=dashscope_embedder(client),
        rerank_fn=dashscope_reranker(client),
        database_url=target.database_url,
        conn=None,
        llm_parser=dashscope_structured_query_parser(client),
    )
    retriever._owned_dashscope_client = client
    service = PolymerKBService(
        database_url=target.database_url,
        retriever=retriever,
        enable_answer_verification=enable_verification,
    )

    def close_all() -> None:
        pending: Exception | None = None
        for closer in (service.close, client.close, store.close):
            try:
                closer()
            except Exception as exc:  # noqa: BLE001 - still close the remaining resources
                if pending is None:
                    pending = exc
        if pending is not None:
            raise pending

    return service, close_all


def format_answer_text(
    response: AnswerResponse,
    *,
    elapsed_ms: float | None = None,
    show_evidence_hint: bool = True,
) -> str:
    """Render one grounded answer for the terminal."""

    _bind_api_classes()
    triggers = ",".join(response.route.trigger_reasons) or "-"
    if elapsed_ms is None:
        elapsed = "-"
    else:
        elapsed = f"{elapsed_ms:.0f}ms"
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
    """Remove configured passwords, API keys, and URL userinfo."""

    redacted = _BEARER_RE.sub("Bearer [REDACTED]", text)
    redacted = _URL_USERINFO_RE.sub("://[REDACTED]@", redacted)
    try:
        settings = get_settings()
    except Exception:  # noqa: BLE001 - still return the userinfo-scrubbed text
        return redacted
    for secret in (settings.pg_password, settings.dashscope_api_key, settings.mineru_api_key):
        redacted = _replace_secret(redacted, secret)
    return redacted


def create_app(
    service: PolymerKBService | None = None,
    *,
    ui_profile: str | None = None,
    ui_db_name: str | None = None,
    ui_collection_name: str | None = None,
) -> Any:
    """Build the FastAPI app from Track A's factory, including UI profile hints."""

    from polymer_kb.api.app import create_app as app_factory

    return app_factory(
        service,
        ui_profile=ui_profile,
        ui_db_name=ui_db_name,
        ui_collection_name=ui_collection_name,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """Run ``ask``, ``chat``, ``serve``, or ``exp-*``. Return a process status code."""

    parser = _build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except argparse.ArgumentError as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2
    except SystemExit as exc:
        code = exc.code
        if code is None or code == 0:
            return 0
        return code if isinstance(code, int) else 2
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
        description="Read-only polymer knowledge base CLI.",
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
    serve.set_defaults(handler=_cmd_serve)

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
    if args.top_k < 1:
        print("top-k must be >= 1", file=sys.stderr)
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
    if args.top_k < 1:
        print("top-k must be >= 1", file=sys.stderr)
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


def _cmd_serve(args: argparse.Namespace) -> int:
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
        app = create_app(
            service,
            ui_profile=target.profile,
            ui_db_name=target.db_name,
            ui_collection_name=target.collection_name,
        )
        host = args.host
        port = args.port
        print(f"Web UI: http://{host}:{port}/")
        print(f"Swagger: http://{host}:{port}/docs")
        print(f"Profile: {target.profile} db={target.db_name} collection={target.collection_name}")
        uvicorn.run(app, host=host, port=port)
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary: redact and return 1
        _print_error(exc)
        return 1
    finally:
        _close_quietly(close_all)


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


def _cmd_exp_import(args: argparse.Namespace) -> int:
    try:
        target = resolve_profile_target(profile=args.profile, db_name=args.db_name)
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
    if args.json:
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
    return 0 if result.valid else 1


def _cmd_exp_advise(args: argparse.Namespace) -> int:
    from polymer_kb.experiments.models import project_scope_tag

    query = " ".join(args.query).strip()
    if not query:
        print("query is required", file=sys.stderr)
        return 2
    if args.top_k < 1:
        print("top-k must be >= 1", file=sys.stderr)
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

    _bind_api_classes()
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
        "/help /status /evidence <block_id> /quit"
    )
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
            if _dispatch_chat_line(args, target, service, line):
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
    response = service.answer_query(_answer_request(args, text))
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    print(format_answer_text(response, elapsed_ms=elapsed_ms, show_evidence_hint=True))
    return False


def _print_status(service: PolymerKBService) -> None:
    ready = service.readiness()
    print(
        f"status={ready.status} postgres_ok={ready.postgres_ok} index_ok={ready.index_ok} "
        f"retrieval_backend={ready.retrieval_backend} documents_ready={ready.documents_ready} "
        f"active_blocks={ready.active_blocks} searchable_properties={ready.searchable_properties} "
        f"outbox_pending={ready.outbox_pending}"
    )
    if ready.detail:
        print(f"detail={ready.detail}")


def _answer_request(args: argparse.Namespace, query: str) -> Any:
    _bind_api_classes()
    return AnswerRequest(
        query=query,
        caller_scope_filter=args.scope,
        allow_cross_doc_join=bool(args.cross_doc),
        experiment_id=args.experiment_id,
        top_k=args.top_k,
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


def _override(value: str | None, default: str) -> str:
    if value is None:
        return default
    stripped = value.strip()
    return stripped or default


def _show(value: object) -> str:
    if value is None or value == "":
        return "-"
    return str(value)


def _replace_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    variants = [secret]
    for encoded in (quote(secret, safe=""), quote_plus(secret)):
        if encoded and encoded not in variants:
            variants.append(encoded)
    redacted = text
    for item in variants:
        redacted = redacted.replace(item, "[REDACTED]")
    return redacted


if __name__ == "__main__":
    raise SystemExit(main())
