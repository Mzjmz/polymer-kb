"""Authoritative runtime container, profile resolution, and secret redaction.

Importing this module performs no disk or network IO and does not import
``polymer_kb.api.service`` or vector-store/HTTP dependencies at module load.
"""

from __future__ import annotations

import inspect
import json
import logging
import math
import os
import re
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self
from urllib.parse import quote, quote_plus, unquote, urlparse, urlsplit

from polymer_kb.config import get_settings

PROFILES: tuple[str, ...] = ("v1", "stress100")
V1_COLLECTION: str = "polymer_knowledge_chunks"
STRESS_DB: str = "polymer_kb_stress100"
STRESS_COLLECTION: str = "polymer_knowledge_chunks_stress100"
STRESS_V2_ALIAS: str = "polymer_stress100_active"
STRESS_V2_DEFAULT_EMBEDDING_MODEL: str = "qwen3.7-text-embedding"
STRESS_V2_DEFAULT_RERANK_MODEL: str = "qwen3.7-text-rerank"

logger = logging.getLogger(__name__)

_BEARER_RE = re.compile(r"Bearer\s+\S+", re.IGNORECASE)
_URL_USERINFO_RE = re.compile(r"://(?:[^:\s/@]+:[^@\s/]*|:[^@\s/]+|[^:\s/@]+)@")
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
    "STRESS_V2_ALIAS",
    "STRESS_V2_DEFAULT_EMBEDDING_MODEL",
    "STRESS_V2_DEFAULT_RERANK_MODEL",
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
    embedding_model: str | None = None
    rerank_model: str | None = None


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

    if profile not in (*PROFILES, "stress100_v2"):
        raise ValueError(f"unknown profile: {profile!r}")
    resolved_settings = settings if settings is not None else get_settings()
    default_embedding_model: str | None = None
    default_rerank_model: str | None = None
    if profile == "stress100_v2":
        default_db = STRESS_DB
        default_collection = STRESS_V2_ALIAS
        default_embedding_model = STRESS_V2_DEFAULT_EMBEDDING_MODEL
        default_rerank_model = STRESS_V2_DEFAULT_RERANK_MODEL
    elif profile == "stress100":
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
        embedding_model=default_embedding_model,
        rerank_model=default_rerank_model,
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
    for attr in (
        "pg_password",
        "dashscope_api_key",
        "mineru_api_key",
        "verifier_api_key",
        "gateway_oidc_hs256_secret",
        "minio_secret_key",
        "gateway_probe_token",
        "gateway_metrics_token",
    ):
        value = getattr(resolved, attr, "")
        if isinstance(value, str) and value:
            secrets.add(value)

    redis_url = getattr(resolved, "gateway_redis_url", "")
    if isinstance(redis_url, str) and redis_url.strip():
        with suppress(Exception):  # malformed redis URL must not break redaction
            parsed_redis = urlsplit(redis_url.strip())
            if parsed_redis.password:
                secrets.add(parsed_redis.password)
                unquoted = unquote(parsed_redis.password)
                if unquoted:
                    secrets.add(unquoted)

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


_MAX_QUERY_PLANNER_TIMEOUT_S: float = 30.0


def _accepts_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(
        param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
    )


def _resolve_query_planner_timeout_s(settings: Any) -> float | None:
    raw = getattr(settings, "query_planner_timeout_s", None)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    try:
        timeout = float(raw)
    except OverflowError:
        return None
    if not math.isfinite(timeout) or timeout <= 0.0:
        return None
    return min(timeout, _MAX_QUERY_PLANNER_TIMEOUT_S)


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
    embedding_model: str | None = None,
    rerank_model: str | None = None,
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
        "tenant_prefix": getattr(resolved_settings, "llm_cache_tenant_prefix", ""),
        "circuit_breaker_threshold": getattr(
            resolved_settings, "gateway_circuit_breaker_threshold", 5
        ),
        "circuit_breaker_reset_s": getattr(
            resolved_settings, "gateway_circuit_breaker_reset_s", 30.0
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

    explicit_kw_embedding = _strip_or_none(embedding_model)
    explicit_env_embedding = _strip_or_none(os.environ.get("EMBEDDING_MODEL"))
    settings_embedding = _strip_or_none(
        getattr(resolved_settings, "embedding_model", None)
    )
    is_v2_target = (
        target.profile == "stress100_v2"
        or target.collection_name == STRESS_V2_ALIAS
        or target.collection_name.endswith("_v2")
    )
    v2_default_model = target.embedding_model or (
        STRESS_V2_DEFAULT_EMBEDDING_MODEL if is_v2_target else None
    )
    if explicit_kw_embedding is not None:
        resolved_embedding_model = explicit_kw_embedding
        embedding_locked = True
    elif explicit_env_embedding is not None:
        resolved_embedding_model = explicit_env_embedding
        embedding_locked = True
    elif v2_default_model is not None and (
        settings_embedding is None or settings_embedding == "text-embedding-v3"
    ):
        # Legacy `.env` often sets DASHSCOPE_EMBEDDING_MODEL=text-embedding-v3;
        # keep V2 profiles on their V2 default unless overridden explicitly.
        resolved_embedding_model = v2_default_model
        embedding_locked = False
    elif settings_embedding is not None:
        resolved_embedding_model = settings_embedding
        embedding_locked = settings_embedding != "text-embedding-v3"
    else:
        resolved_embedding_model = "text-embedding-v3"
        embedding_locked = False
    embedding_model = resolved_embedding_model
    explicit_kw_rerank = _strip_or_none(rerank_model)
    explicit_env_rerank = _strip_or_none(os.environ.get("RERANK_MODEL"))
    settings_rerank = _strip_or_none(getattr(resolved_settings, "rerank_model", None))
    v2_default_rerank = target.rerank_model or (
        STRESS_V2_DEFAULT_RERANK_MODEL if is_v2_target else None
    )
    if explicit_kw_rerank is not None:
        resolved_rerank_model = explicit_kw_rerank
    elif explicit_env_rerank is not None:
        resolved_rerank_model = explicit_env_rerank
    elif v2_default_rerank is not None and (
        settings_rerank is None or settings_rerank == "gte-rerank-v2"
    ):
        # Legacy `.env` often sets DASHSCOPE_RERANK_MODEL=gte-rerank-v2;
        # keep V2 profiles on their V2 default unless overridden explicitly.
        resolved_rerank_model = v2_default_rerank
    elif settings_rerank is not None:
        resolved_rerank_model = settings_rerank
    else:
        resolved_rerank_model = "qwen3.7-text-rerank"
    rerank_model = resolved_rerank_model
    rewrite_model = getattr(resolved_settings, "rewrite_model", "deepseek-v4.1-flash")
    tau_low, tau_high, tau_floor = recommended_rerank_thresholds(rerank_model)
    default_cfg = RetrievalConfig(
        min_relevance_score=tau_low,
        crag_high_threshold=tau_high,
        per_item_min_score_floor=tau_floor,
        enforce_per_item_floor=True,
        enable_crag_retry=True,
        enable_adjacent_context=True,
        mode_c_preserve_literature_on_empty_gate=True,
    )

    client = client_cls(
        resolved_settings.llm_cache_dir,
        **client_kwargs,
    )
    store: Any = None
    probe_expected_model = (
        None if (not embedding_locked and is_v2_target) else embedding_model
    )
    try:
        if index_store_cls is not None:
            store_kwargs: dict[str, Any] = {
                "collection_name": target.collection_name,
            }
            try:
                store_params = inspect.signature(index_store_cls).parameters
            except (TypeError, ValueError):
                store_params = {}
            store_has_var_kw = any(
                param.kind == inspect.Parameter.VAR_KEYWORD for param in store_params.values()
            )
            if store_has_var_kw or "expected_embedding_model" in store_params:
                store_kwargs["expected_embedding_model"] = probe_expected_model
            store = index_store_cls(
                resolved_settings.milvus_uri,
                **store_kwargs,
            )
        else:
            from polymer_kb.sync import create_index_store

            factory_kwargs: dict[str, Any] = {
                "collection_name": target.collection_name,
                "database_url": target.database_url,
            }
            try:
                factory_params = inspect.signature(create_index_store).parameters
            except (TypeError, ValueError):
                factory_params = {}
            if (
                any(
                    param.kind == inspect.Parameter.VAR_KEYWORD
                    for param in factory_params.values()
                )
                or "expected_embedding_model" in factory_params
            ):
                factory_kwargs["expected_embedding_model"] = probe_expected_model
            store = create_index_store(
                resolved_settings,
                **factory_kwargs,
            )

        # If target resolves to a V2 collection with stored embedding_model metadata
        # and the caller did not explicitly override embedding_model, align to it.
        if not embedding_locked and is_v2_target:
            if (
                getattr(store, "collection_embedding_model", None) is None
                and callable(getattr(store, "ensure_ready", None))
                and not getattr(store, "_ready", True)
            ):
                try:
                    store.ensure_ready()
                except Exception as exc:  # noqa: BLE001 - lazy metadata alignment is best-effort
                    retry_model = _strip_or_none(
                        getattr(store, "collection_embedding_model", None)
                    )
                    if retry_model is not None and hasattr(store, "expected_embedding_model"):
                        with suppress(AttributeError, TypeError):
                            store.expected_embedding_model = retry_model
                        try:
                            store.ensure_ready()
                        except Exception as retry_exc:  # noqa: BLE001
                            logger.warning(
                                "Failed to retry store initialization after V2 "
                                "embedding_model alignment (collection=%s): %s",
                                target.collection_name,
                                redact_secrets(str(retry_exc) or retry_exc.__class__.__name__),
                            )
                    else:
                        logger.warning(
                            "Failed to eagerly initialize store for V2 embedding_model alignment "
                            "(collection=%s): %s",
                            target.collection_name,
                            redact_secrets(str(exc) or exc.__class__.__name__),
                        )
            stored_model = getattr(store, "collection_embedding_model", None)
            if isinstance(stored_model, str) and stored_model.strip():
                embedding_model = stored_model.strip()
            if hasattr(store, "expected_embedding_model"):
                with suppress(AttributeError, TypeError):
                    setattr(store, "expected_embedding_model", embedding_model)  # noqa: B010

        planner_timeout_s = _resolve_query_planner_timeout_s(resolved_settings)

        query_planner = None
        if callable(getattr(client, "extract_structured", None)):
            planner_kwargs: dict[str, Any] = {"model_id": rewrite_model}
            if planner_timeout_s is not None and _accepts_kwarg(
                dashscope_query_planner, "timeout_s"
            ):
                planner_kwargs["timeout_s"] = planner_timeout_s
            query_planner = dashscope_query_planner(
                client,
                **planner_kwargs,
            )

        rewriter_kwargs: dict[str, Any] = {"model_id": rewrite_model}
        if planner_timeout_s is not None and _accepts_kwarg(
            dashscope_bilingual_query_rewriter, "timeout_s"
        ):
            rewriter_kwargs["timeout_s"] = planner_timeout_s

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
                **rewriter_kwargs,
            ),
            query_planner=query_planner,
        )
        retriever._owned_dashscope_client = client
        retriever._runtime_embedding_model = embedding_model
        retriever._runtime_rerank_model = rerank_model
        retriever._runtime_rewrite_model = rewrite_model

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
        answer_model = _strip_or_none(getattr(resolved_settings, "answer_model", None))
        verifier_model = _strip_or_none(getattr(resolved_settings, "verifier_model", None))
        if answer_model is not None:
            with suppress(AttributeError, TypeError):
                setattr(service, "_runtime_answer_model", answer_model)  # noqa: B010
        if verifier_model is not None:
            with suppress(AttributeError, TypeError):
                setattr(service, "_runtime_verifier_model", verifier_model)  # noqa: B010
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
