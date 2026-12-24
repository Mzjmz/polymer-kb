"""Authoritative runtime container, profile resolution, and secret redaction.

Importing this module performs no disk or network IO and does not import
``polymer_kb.api.service`` or vector-store/HTTP dependencies at module load.
"""

from __future__ import annotations

import inspect
import json
import re
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self
from urllib.parse import quote, quote_plus, urlparse

from polymer_kb.config import get_settings

PROFILES: tuple[str, ...] = ("v1", "stress100")
V1_COLLECTION: str = "polymer_knowledge_chunks"
STRESS_DB: str = "polymer_kb_stress100"
STRESS_COLLECTION: str = "polymer_knowledge_chunks_stress100"

_BEARER_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_URL_USERINFO_RE = re.compile(r"://[^:\s/@]+:[^@\s/]+@")
_API_KEY_HEADER_RE = re.compile(
    r"(x-api-key['\"]?\s*[:=]\s*['\"]?)([^\s,;'\"]+)",
    re.IGNORECASE,
)
_SECRET_KEY_FIELDS = frozenset({"key", "api_key", "token", "secret"})
_CONTAINER_FIELDS = frozenset({"keys", "api_keys", "items", "entries"})

__all__ = [
    "PROFILES",
    "STRESS_COLLECTION",
    "STRESS_DB",
    "V1_COLLECTION",
    "ProfileTarget",
    "RuntimeHandle",
    "build_runtime",
    "collect_configured_secrets",
    "redact_secrets",
    "resolve_profile_target",
]


@dataclass(frozen=True, slots=True)
class ProfileTarget:
    """Resolved PostgreSQL and index-store target for one named profile."""

    profile: str
    db_name: str
    collection_name: str
    database_url: str


@dataclass(slots=True)
class RuntimeHandle:
    """Owned runtime bundle created by :func:`build_runtime`.

    ``close()`` invokes ``service.close``, ``client.close``, and
    ``index_store.close`` in that exact order on every call, running all
    remaining closers even if an earlier closer raises.
    """

    target: ProfileTarget
    service: Any
    client: Any
    index_store: Any
    direct: bool = False
    enable_verification: bool = True

    def close(self) -> None:
        first_error: BaseException | None = None
        for resource in (self.service, self.client, self.index_store):
            closer = getattr(resource, "close", None)
            if not callable(closer):
                continue
            try:
                closer()
            except BaseException as exc:  # noqa: BLE001 - run all closers, re-raise first
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _strip_or_none(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def resolve_profile_target(
    *,
    profile: str = "v1",
    db_name: str | None = None,
    collection: str | None = None,
    database_url: str | None = None,
    settings: Any | None = None,
) -> ProfileTarget:
    """Resolve database URL and collection name for ``v1`` or ``stress100``."""

    if profile not in PROFILES:
        raise ValueError(f"unknown profile: {profile!r}")
    resolved_settings = settings if settings is not None else get_settings()
    if profile == "stress100":
        default_db = STRESS_DB
        default_collection = STRESS_COLLECTION
    else:
        default_db = resolved_settings.pg_database
        default_collection = V1_COLLECTION

    db_override = _strip_or_none(db_name)
    collection_override = _strip_or_none(collection)
    url_override = _strip_or_none(database_url)
    resolved_collection = collection_override or default_collection

    if url_override is not None:
        parsed_db = urlparse(url_override).path.strip("/")
        resolved_db = db_override or parsed_db or default_db
        resolved_url = url_override
    else:
        resolved_db = db_override or default_db
        user = quote_plus(resolved_settings.pg_user)
        password = quote_plus(resolved_settings.pg_password)
        resolved_url = (
            f"postgresql://{user}:{password}"
            f"@{resolved_settings.pg_host}:{resolved_settings.pg_port}/{resolved_db}"
        )

    return ProfileTarget(
        profile=profile,
        db_name=resolved_db,
        collection_name=resolved_collection,
        database_url=resolved_url,
    )


def _has_known_field(mapping: dict[Any, Any]) -> bool:
    known = _SECRET_KEY_FIELDS | _CONTAINER_FIELDS
    return any(isinstance(key, str) and key.lower() in known for key in mapping)


def _extract_known_fields(mapping: dict[Any, Any], out: set[str]) -> None:
    for key, value in mapping.items():
        if not isinstance(key, str):
            continue
        lowered = key.lower()
        if lowered in _SECRET_KEY_FIELDS:
            if isinstance(value, str) and value.strip():
                out.add(value)
        elif lowered in _CONTAINER_FIELDS:
            _extract_api_keys(value, out)


def _extract_api_keys(payload: Any, out: set[str]) -> None:
    if isinstance(payload, (list, tuple)):
        for item in payload:
            if isinstance(item, str):
                if item.strip():
                    out.add(item)
            elif isinstance(item, dict):
                _extract_known_fields(item, out)
    elif isinstance(payload, dict):
        if _has_known_field(payload):
            _extract_known_fields(payload, out)
            return
        for key, value in payload.items():
            if isinstance(value, dict):
                if _has_known_field(value):
                    _extract_known_fields(value, out)
                elif isinstance(key, str) and key.strip():
                    out.add(key)


def collect_configured_secrets(settings: Any | None = None) -> tuple[str, ...]:
    """Collect configured credentials and API keys, deduplicated longest-first."""

    resolved = settings
    if resolved is None:
        try:
            resolved = get_settings()
        except Exception:  # noqa: BLE001 - redaction must degrade safely
            return ()

    secrets: set[str] = set()
    for attr in ("pg_password", "dashscope_api_key", "mineru_api_key", "verifier_api_key"):
        value = getattr(resolved, attr, "")
        if isinstance(value, str) and value:
            secrets.add(value)

    raw_json = getattr(resolved, "gateway_api_keys_json", "")
    if isinstance(raw_json, str) and raw_json.strip():
        with suppress(Exception):  # malformed secret config must not break redaction
            _extract_api_keys(json.loads(raw_json), secrets)

    keys_file = getattr(resolved, "gateway_api_keys_file", None)
    if keys_file:
        with suppress(Exception):  # unreadable/malformed key file must not break redaction
            path = Path(keys_file)
            if path.is_file():
                text = path.read_text(encoding="utf-8")
                suffix = path.suffix.lower()
                if suffix in {".yaml", ".yml"}:
                    import yaml

                    parsed = yaml.safe_load(text)
                else:
                    try:
                        parsed = json.loads(text)
                    except json.JSONDecodeError:
                        import yaml

                        parsed = yaml.safe_load(text)
                _extract_api_keys(parsed, secrets)

    return tuple(sorted(secrets, key=len, reverse=True))


def redact_secrets(
    text: str,
    *,
    settings: Any | None = None,
    extra_secrets: Sequence[str] = (),
) -> str:
    """Scrub bearer tokens, URL userinfo, API key headers, and configured secrets."""

    redacted = _BEARER_RE.sub("Bearer [REDACTED]", text)
    redacted = _URL_USERINFO_RE.sub("://[REDACTED]@", redacted)
    redacted = _API_KEY_HEADER_RE.sub(r"\1[REDACTED]", redacted)

    variants: set[str] = set()
    for secret in (*collect_configured_secrets(settings), *extra_secrets):
        if not isinstance(secret, str) or not secret:
            continue
        variants.add(secret)
        variants.add(quote(secret, safe=""))
        variants.add(quote_plus(secret))

    for candidate in sorted(variants, key=len, reverse=True):
        redacted = redacted.replace(candidate, "[REDACTED]")
    return redacted


def _close_quietly(resource: Any) -> None:
    closer = getattr(resource, "close", None)
    if callable(closer):
        with suppress(Exception):  # best-effort cleanup on build failure
            closer()


def build_runtime(
    target: ProfileTarget,
    *,
    direct: bool = False,
    enable_verification: bool = True,
    settings: Any | None = None,
    dashscope_client_cls: type[Any] | None = None,
    index_store_cls: type[Any] | None = None,
    service_cls: type[Any] | None = None,
) -> RuntimeHandle:
    """Build one shared ``RuntimeHandle`` (client + index store + retriever + service)."""

    resolved_settings = settings if settings is not None else get_settings()

    if dashscope_client_cls is None:
        from polymer_kb.clients.dashscope import DashScopeClient

        client_cls: type[Any] = DashScopeClient
    else:
        client_cls = dashscope_client_cls

    from polymer_kb.domain.bilingual import (
        dashscope_bilingual_query_rewriter,
        dashscope_query_planner,
    )
    from polymer_kb.query.reranker import (
        dashscope_reranker,
        recommended_rerank_thresholds,
    )
    from polymer_kb.query.retriever import HybridRetriever, RetrievalConfig
    from polymer_kb.query.router import dashscope_structured_query_parser
    from polymer_kb.sync.worker import dashscope_embedder

    client_kwargs: dict[str, Any] = {
        "api_key": resolved_settings.dashscope_api_key,
        "base_url": resolved_settings.dashscope_base_url,
        "trust_env": not direct,
    }
    optional_client_kwargs: dict[str, Any] = {
        "rerank_url": getattr(resolved_settings, "dashscope_rerank_url", None),
        "rerank_api_format": getattr(resolved_settings, "rerank_api_format", "dashscope"),
        "allow_empty_api_key": bool(
            getattr(resolved_settings, "allow_local_no_api_key", False)
        ),
    }
    try:
        client_params = inspect.signature(client_cls).parameters
    except (TypeError, ValueError):
        client_params = {}
    has_var_kw = any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in client_params.values()
    )
    for key, value in optional_client_kwargs.items():
        if key == "rerank_url" and not value:
            continue
        if has_var_kw or key in client_params:
            client_kwargs[key] = value

    embedding_model = getattr(resolved_settings, "embedding_model", "text-embedding-v3")
    rerank_model = getattr(resolved_settings, "rerank_model", "qwen3.7-text-rerank")
    rewrite_model = getattr(resolved_settings, "rewrite_model", "deepseek-v4.1-flash")
    tau_low, tau_high, tau_floor = recommended_rerank_thresholds(rerank_model)
    default_cfg = RetrievalConfig(
        min_relevance_score=tau_low,
        crag_high_threshold=tau_high,
        per_item_min_score_floor=tau_floor,
        enforce_per_item_floor=True,
        enable_crag_retry=True,
        enable_adjacent_context=True,
    )

    client = client_cls(
        resolved_settings.llm_cache_dir,
        **client_kwargs,
    )
    store: Any = None
    try:
        if index_store_cls is not None:
            store = index_store_cls(
                resolved_settings.milvus_uri,
                collection_name=target.collection_name,
            )
        else:
            from polymer_kb.sync import create_index_store

            store = create_index_store(
                resolved_settings,
                collection_name=target.collection_name,
                database_url=target.database_url,
            )

        query_planner = None
        if callable(getattr(client, "extract_structured", None)):
            query_planner = dashscope_query_planner(
                client,
                model_id=rewrite_model,
            )

        retriever = HybridRetriever(
            index_store=store,
            embed_fn=dashscope_embedder(client, model_id=embedding_model),
            rerank_fn=dashscope_reranker(client, model_id=rerank_model),
            database_url=target.database_url,
            conn=None,
            config=default_cfg,
            llm_parser=dashscope_structured_query_parser(client),
            bilingual_rewriter=dashscope_bilingual_query_rewriter(
                client,
                model_id=rewrite_model,
            ),
            query_planner=query_planner,
        )
        retriever._owned_dashscope_client = client

        if service_cls is None:
            from polymer_kb.api.service import PolymerKBService

            resolved_service_cls: type[Any] = PolymerKBService
        else:
            resolved_service_cls = service_cls

        service = resolved_service_cls(
            database_url=target.database_url,
            retriever=retriever,
            enable_answer_verification=enable_verification,
        )
    except BaseException:
        _close_quietly(client)
        _close_quietly(store)
        raise

    return RuntimeHandle(
        target=target,
        service=service,
        client=client,
        index_store=store,
        direct=direct,
        enable_verification=enable_verification,
    )
