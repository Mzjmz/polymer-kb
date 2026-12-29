"""Process settings for the knowledge base.

Loaded from the environment and an optional project ``.env``. This module
must not import AWR: AWR is research-time status tracking only.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote_plus, urlsplit

from pydantic import AliasChoices, Field, computed_field, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from polymer_kb.contracts.egress import (
    PrivateEgressPolicy,
    parse_allowlist_hosts,
    resolve_private_egress_policy,
)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_TENANT_PREFIX_RE = re.compile(r"^[A-Za-z0-9._-]{1,48}$")


def _under_root(root: Path, path: Path) -> Path:
    if path.is_absolute():
        return path
    return root / path


class Settings(BaseSettings):
    """Local runtime settings. Defaults are safe for the D: docker stack."""

    model_config = SettingsConfigDict(
        env_file=_PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    pg_host: str = "127.0.0.1"
    pg_port: int = 5432
    pg_database: str = "polymer_kb"
    pg_user: str = "polymer"
    pg_password: str = Field(default="polymer_local_dev", repr=False)
    pg_pool_enabled: bool = True
    pg_pool_max_size: int = Field(default=16, ge=1, le=200)
    pg_pool_idle_timeout_s: float = Field(default=300.0, ge=0.0)
    pg_pool_acquire_timeout_s: float = Field(default=10.0, ge=0.1)
    pg_max_connections_budget: int = Field(default=100, ge=1, le=10000)

    milvus_uri: str = "http://127.0.0.1:19530"
    milvus_collection_name: str = "polymer_knowledge_chunks"

    retrieval_backend: Literal["milvus", "pg_local_fallback"] = "milvus"

    mineru_api_base_url: str = "https://mineru.net/api/v4"
    mineru_api_key: str = Field(default="", repr=False)
    mineru_allow_fake_ip_proxy: bool = False
    dashscope_api_key: str = Field(default="", repr=False)
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    dashscope_rerank_url: str = (
        "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    )
    rerank_api_format: Literal["dashscope", "openai_compat"] = "dashscope"
    embedding_model: str = Field(
        default="text-embedding-v3",
        validation_alias=AliasChoices("embedding_model", "dashscope_embedding_model"),
    )
    rerank_model: str = Field(
        default="qwen3.7-text-rerank",
        validation_alias=AliasChoices("rerank_model", "dashscope_rerank_model"),
    )
    rewrite_model: str = Field(
        default="deepseek-v4.1-flash",
        validation_alias=AliasChoices(
            "DASHSCOPE_REWRITE_MODEL",
            "REWRITE_MODEL",
            "rewrite_model",
        ),
    )
    answer_model: str = Field(
        default="qwen-plus",
        validation_alias=AliasChoices("answer_model", "dashscope_llm_model"),
    )
    verifier_base_url: str = ""
    verifier_api_key: str = Field(default="", repr=False)
    verifier_model: str = ""
    allow_local_no_api_key: bool = False
    enable_headerless_table_merge: bool = False

    gateway_deployment_profile: Literal["local_dev", "production"] = "local_dev"
    frozen_v1_db_names: Annotated[tuple[str, ...], NoDecode] = ("polymer_kb",)
    minio_secret_key: str = Field(default="", repr=False)
    gateway_auth_mode: Literal["none", "api_key"] = "none"
    gateway_api_keys_json: str = Field(default="", repr=False)
    gateway_api_keys_file: Path | None = None
    gateway_oidc_issuer: str = ""
    gateway_oidc_audience: str = ""
    gateway_oidc_hs256_secret: str = Field(default="", repr=False)
    gateway_oidc_jwks_json: str = Field(default="", repr=False)
    gateway_oidc_jwks_file: Path | None = None
    gateway_oidc_jwks_url: str = ""
    gateway_oidc_role_claim: str = "role"
    gateway_oidc_scopes_claim: str = "scopes"
    gateway_oidc_default_role: Literal["reader", "reviewer", "admin"] = "reader"
    gateway_oidc_leeway_s: int = Field(default=60, ge=0, le=600)
    gateway_oidc_browser_authorize_url: str = ""
    gateway_oidc_browser_token_url: str = ""
    gateway_oidc_browser_client_id: str = ""
    gateway_oidc_browser_scopes: str = "openid profile email"
    gateway_oidc_browser_redirect_path: str = "/"
    gateway_allow_insecure_public_bind: bool = False
    gateway_cors_origins: str = ""
    gateway_trusted_proxies: str = ""
    gateway_redis_url: str = Field(default="", repr=False)
    gateway_redis_require_tls: bool | Literal["strict"] = True
    gateway_max_concurrent_llm: int = Field(default=12, ge=0)
    gateway_llm_queue_timeout_s: float = Field(default=15.0, ge=0.0, le=300.0)
    gateway_max_queue_depth: int = Field(
        default=64,
        ge=1,
        le=4096,
        validation_alias=AliasChoices("GATEWAY_MAX_QUEUE_DEPTH", "gateway_max_queue_depth"),
    )
    gateway_llm_rate_limit_per_min: int = Field(default=0, ge=0)
    gateway_llm_rate_limit_burst: int = Field(default=0, ge=0)
    gateway_auth_fail_rate_limit_rpm: int = Field(default=30, ge=0, le=100_000)
    gateway_auth_concurrency_limit: int = Field(default=8, ge=1, le=256)
    gateway_auth_neg_cache_ttl_s: float = Field(default=15.0, ge=0.0, le=300.0)
    gateway_auth_neg_cache_max_size: int = Field(default=2048, ge=0, le=50_000)
    gateway_probe_token: str = Field(default="", repr=False)
    gateway_probe_allow_cidrs: str = ""
    gateway_metrics_token: str = Field(default="", repr=False)
    gateway_feedback_rate_limit_per_min: int = Field(default=30, ge=0, le=100_000)
    gateway_feedback_min_role: Literal["", "reader", "reviewer", "admin"] = ""
    gateway_upload_reap_interval_s: float = Field(default=60.0, ge=0.0, le=3600.0)
    gateway_upload_shutdown_timeout_s: float = Field(default=15.0, ge=0.0, le=300.0)
    gateway_reject_pypdf_fallback: bool | None = None
    gateway_private_egress_policy: PrivateEgressPolicy | None = None
    gateway_private_egress_allowlist_hosts: str = ""
    gateway_outbox_bg_sync_enabled: bool = False
    gateway_outbox_bg_sync_interval_s: float = Field(default=5.0, ge=0.5, le=300.0)
    gateway_workers: int = Field(default=1, ge=1, le=32)
    gateway_limit_concurrency: int = Field(default=0, ge=0, le=10_000)
    gateway_timeout_graceful_shutdown: int = Field(default=30, ge=1, le=300)
    gateway_enable_mcp_http: bool = True
    gateway_mcp_stateless_http: bool = True
    gateway_enable_openai_compat: bool = False
    gateway_circuit_breaker_threshold: int = Field(default=5, ge=1, le=100)
    gateway_circuit_breaker_reset_s: float = Field(default=30.0, ge=1.0, le=600.0)
    gateway_audit_log_enabled: bool = True
    gateway_audit_log_file: Path = Path("data/logs/audit.jsonl")
    gateway_audit_log_per_worker: bool = False
    gateway_audit_log_max_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    gateway_audit_log_backup_count: int = Field(default=5, ge=1, le=50)
    gateway_web_dist_dir: Path = Path("web/dist")

    project_root: Path = Field(default_factory=lambda: _PROJECT_ROOT)
    data_dir: Path = Path("data")
    parsed_cache_dir: Path = Path("data/parsed_cache")
    llm_cache_dir: Path = Path("data/llm_cache")
    llm_cache_max_mb: int = Field(default=500, ge=10, le=100_000)
    llm_cache_ttl_days: int = Field(default=30, ge=1, le=3650)
    llm_cache_tenant_prefix: str = ""
    eval_dir: Path = Path("data/eval")

    @field_validator("llm_cache_tenant_prefix", mode="before")
    @classmethod
    def _validate_llm_cache_tenant_prefix(cls, value: Any) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise TypeError("llm_cache_tenant_prefix must be a string")
        stripped = value.strip()
        if not stripped:
            return ""
        if stripped in {".", ".."} or ".." in stripped or "/" in stripped or "\\" in stripped:
            raise ValueError(
                "llm_cache_tenant_prefix must not contain path traversal characters"
            )
        if not _TENANT_PREFIX_RE.fullmatch(stripped):
            raise ValueError(
                "llm_cache_tenant_prefix must match ^[A-Za-z0-9._-]{1,48}$"
            )
        return stripped

    @field_validator("frozen_v1_db_names", mode="before")
    @classmethod
    def _parse_frozen_v1_db_names(cls, value: Any) -> tuple[str, ...]:
        if value is None:
            return ("polymer_kb",)
        items: list[Any]
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return ("polymer_kb",)
            if stripped.startswith("["):
                parsed = json.loads(stripped)
                if not isinstance(parsed, list):
                    raise ValueError("frozen_v1_db_names JSON value must be a list")
                items = parsed
            else:
                items = [part for part in stripped.split(",")]
        elif isinstance(value, (list, tuple, set, frozenset)):
            items = list(value)
        else:
            raise TypeError(
                "frozen_v1_db_names must be a comma-separated string, JSON list, or sequence"
            )
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in items:
            token = str(item or "").strip().rstrip("/").lower()
            if not token or token in seen:
                continue
            seen.add(token)
            cleaned.append(token)
        return tuple(cleaned) if cleaned else ("polymer_kb",)

    @field_validator("gateway_redis_require_tls", mode="before")
    @classmethod
    def _parse_gateway_redis_require_tls(cls, value: Any) -> bool | Literal["strict"]:
        if value is None:
            return True
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            raw = value.strip().lower()
            if raw == "strict":
                return "strict"
            if raw in {"", "1", "true", "yes", "on"}:
                return True
            if raw in {"0", "false", "no", "off"}:
                return False
            raise ValueError(
                f"Invalid GATEWAY_REDIS_REQUIRE_TLS value {value!r}; "
                "expected 'true', 'false', or 'strict'."
            )
        raise ValueError(
            f"Invalid GATEWAY_REDIS_REQUIRE_TLS value {value!r}; "
            "expected bool or 'strict'."
        )

    @field_validator("gateway_api_keys_file", "gateway_oidc_jwks_file", mode="before")
    @classmethod
    def _blank_api_keys_file_to_none(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        if isinstance(value, Path) and value == Path(""):
            return None
        return value

    @field_validator("gateway_oidc_default_role", mode="before")
    @classmethod
    def _blank_oidc_default_role(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            return "reader"
        return value

    @field_validator("gateway_oidc_leeway_s", mode="before")
    @classmethod
    def _blank_oidc_leeway_s(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            return 60
        return value

    @field_validator("gateway_oidc_browser_redirect_path", mode="before")
    @classmethod
    def _validate_oidc_browser_redirect_path(cls, value: Any) -> str:
        if value is None or (isinstance(value, str) and not value.strip()):
            return "/"
        if not isinstance(value, str):
            raise TypeError("gateway_oidc_browser_redirect_path must be a string")
        cleaned = value.strip()
        if (
            not cleaned.startswith("/")
            or cleaned.startswith("//")
            or "\\" in cleaned
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
        ):
            raise ValueError(
                "gateway_oidc_browser_redirect_path must start with '/' and must not start with '//'"
            )
        parsed = urlsplit(cleaned)
        if parsed.scheme or parsed.netloc:
            raise ValueError(
                "gateway_oidc_browser_redirect_path must be a relative same-origin path"
            )
        return cleaned

    @field_validator("gateway_feedback_min_role", mode="before")
    @classmethod
    def _blank_feedback_min_role(cls, value: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            return ""
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator(
        "gateway_feedback_rate_limit_per_min",
        "gateway_auth_neg_cache_max_size",
        "gateway_limit_concurrency",
        mode="before",
    )
    @classmethod
    def _blank_w14c_int_defaults(cls, value: Any, info: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            defaults = {
                "gateway_feedback_rate_limit_per_min": 30,
                "gateway_auth_neg_cache_max_size": 2048,
                "gateway_limit_concurrency": 0,
            }
            return defaults[info.field_name]
        return value

    @field_validator(
        "gateway_workers",
        "gateway_timeout_graceful_shutdown",
        mode="before",
    )
    @classmethod
    def _blank_w14c_pos_int_defaults(cls, value: Any, info: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            defaults = {
                "gateway_workers": 1,
                "gateway_timeout_graceful_shutdown": 30,
            }
            return defaults[info.field_name]
        return value

    @field_validator(
        "gateway_auth_neg_cache_ttl_s",
        "gateway_upload_reap_interval_s",
        "gateway_upload_shutdown_timeout_s",
        "gateway_outbox_bg_sync_interval_s",
        mode="before",
    )
    @classmethod
    def _blank_w14c_float_defaults(cls, value: Any, info: Any) -> Any:
        if value is None or (isinstance(value, str) and not value.strip()):
            defaults = {
                "gateway_auth_neg_cache_ttl_s": 15.0,
                "gateway_upload_reap_interval_s": 60.0,
                "gateway_upload_shutdown_timeout_s": 15.0,
                "gateway_outbox_bg_sync_interval_s": 5.0,
            }
            return defaults[info.field_name]
        return value

    @field_validator("gateway_reject_pypdf_fallback", mode="before")
    @classmethod
    def _blank_reject_pypdf_fallback_to_none(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("gateway_private_egress_policy", mode="before")
    @classmethod
    def _normalize_private_egress_policy(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            cleaned = value.strip().lower()
            return cleaned if cleaned else None
        return value

    @model_validator(mode="after")
    def _resolve_paths(self) -> Settings:
        if self.gateway_reject_pypdf_fallback is None:
            object.__setattr__(
                self,
                "gateway_reject_pypdf_fallback",
                self.gateway_deployment_profile == "production",
            )
        root = self.project_root
        object.__setattr__(self, "data_dir", _under_root(root, self.data_dir))
        object.__setattr__(
            self, "parsed_cache_dir", _under_root(root, self.parsed_cache_dir)
        )
        object.__setattr__(self, "llm_cache_dir", _under_root(root, self.llm_cache_dir))
        object.__setattr__(self, "eval_dir", _under_root(root, self.eval_dir))
        object.__setattr__(
            self, "gateway_web_dist_dir", _under_root(root, self.gateway_web_dist_dir)
        )
        object.__setattr__(
            self, "gateway_audit_log_file", _under_root(root, self.gateway_audit_log_file)
        )
        if self.gateway_api_keys_file is not None:
            object.__setattr__(
                self, "gateway_api_keys_file", _under_root(root, self.gateway_api_keys_file)
            )
        if self.gateway_oidc_jwks_file is not None:
            object.__setattr__(
                self, "gateway_oidc_jwks_file", _under_root(root, self.gateway_oidc_jwks_file)
            )
        return self

    @property
    def cors_origins_list(self) -> tuple[str, ...]:
        return tuple(
            item.strip() for item in self.gateway_cors_origins.split(",") if item.strip()
        )

    @property
    def effective_private_egress_policy(self) -> PrivateEgressPolicy:
        return resolve_private_egress_policy(
            self.gateway_private_egress_policy,
            self.gateway_deployment_profile,
        )

    @property
    def private_egress_allowlist_hosts_tuple(self) -> tuple[str, ...]:
        return parse_allowlist_hosts(self.gateway_private_egress_allowlist_hosts)

    def validate_pg_connection_budget(self) -> None:
        required = self.pg_pool_max_size * self.gateway_workers
        if required > self.pg_max_connections_budget:
            raise ValueError(
                f"PG connection budget exceeded: pg_pool_max_size ({self.pg_pool_max_size}) "
                f"* gateway_workers ({self.gateway_workers}) = {required} "
                f"> pg_max_connections_budget ({self.pg_max_connections_budget})"
            )

    @computed_field(repr=False)
    @property
    def database_url(self) -> str:
        user = quote_plus(self.pg_user)
        password = quote_plus(self.pg_password)
        return (
            f"postgresql://{user}:{password}"
            f"@{self.pg_host}:{self.pg_port}/{self.pg_database}"
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
