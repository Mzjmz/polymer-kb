"""S1-01 checks: settings, gitignore, compose caps, and no AWR imports."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from polymer_kb.config import Settings, get_settings

ROOT = Path(__file__).resolve().parents[1]

_ENV_KEYS = (
    "PG_HOST",
    "PG_PORT",
    "PG_DATABASE",
    "PG_USER",
    "PG_PASSWORD",
    "MILVUS_URI",
    "MILVUS_COLLECTION_NAME",
    "RETRIEVAL_BACKEND",
    "MINERU_API_BASE_URL",
    "MINERU_API_KEY",
    "DASHSCOPE_API_KEY",
    "DASHSCOPE_BASE_URL",
    "ENABLE_HEADERLESS_TABLE_MERGE",
    "PROJECT_ROOT",
    "DATA_DIR",
    "PARSED_CACHE_DIR",
    "LLM_CACHE_DIR",
    "EVAL_DIR",
)

_GITIGNORE_ENTRIES = (
    ".awr/state.db",
    ".awr/state.db-*",
    ".awr/artifacts/",
    ".awr/mutations/",
    ".awr/cache/",
    ".awr/clients/",
    ".awr/executions/",
    ".venv/",
    "__pycache__/",
    "*.py[cod]",
    ".pytest_cache/",
    ".ruff_cache/",
    "*.egg-info/",
    "dist/",
    "build/",
    ".env",
    ".env.local",
    ".env.*.local",
    "volumes/",
    "data/raw_pdfs/",
    "data/parsed_cache/",
    "data/llm_cache/",
    "data/eval/eval_traces/",
    "*.pdf",
    "!tests/fixtures/**/*.pdf",
    "!data/fixtures/**/*.pdf",
)

_SKELETON = (
    "src/polymer_kb/__init__.py",
    "src/polymer_kb/config.py",
    "src/polymer_kb/domain/__init__.py",
    "src/polymer_kb/db/__init__.py",
    "src/polymer_kb/query/__init__.py",
    "src/polymer_kb/clients/__init__.py",
    "src/polymer_kb/ingestion/__init__.py",
    "src/polymer_kb/sync/__init__.py",
    "src/polymer_kb/api/__init__.py",
    "src/polymer_kb/mcp/__init__.py",
    "eval/__init__.py",
    "tests/__init__.py",
    "sql/.gitkeep",
    "scripts/.gitkeep",
    "pyproject.toml",
    ".env.example",
    "docker-compose.yml",
)


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_workspace_skeleton_exists() -> None:
    missing = [rel for rel in _SKELETON if not (ROOT / rel).is_file()]
    assert missing == []


def test_settings_defaults(clean_env: None) -> None:
    settings = Settings(_env_file=None)
    assert settings.pg_host == "127.0.0.1"
    assert settings.pg_port == 5432
    assert settings.pg_database == "polymer_kb"
    assert settings.pg_user == "polymer"
    assert settings.pg_password == "polymer_local_dev"
    assert (
        settings.database_url
        == "postgresql://polymer:polymer_local_dev@127.0.0.1:5432/polymer_kb"
    )
    assert settings.milvus_uri == "http://127.0.0.1:19530"
    assert settings.milvus_collection_name == "polymer_knowledge_chunks"
    assert settings.retrieval_backend == "milvus"
    assert settings.mineru_api_base_url == "https://mineru.net/api/v4"
    assert settings.mineru_api_key == ""
    assert settings.dashscope_api_key == ""
    assert settings.dashscope_base_url == "https://dashscope.aliyuncs.com/compatible-mode/v1"
    assert settings.enable_headerless_table_merge is False
    assert settings.project_root == ROOT
    assert settings.data_dir == ROOT / "data"
    assert settings.parsed_cache_dir == ROOT / "data" / "parsed_cache"
    assert settings.llm_cache_dir == ROOT / "data" / "llm_cache"
    assert settings.eval_dir == ROOT / "data" / "eval"


def test_retrieval_backend_modes(clean_env: None, monkeypatch: pytest.MonkeyPatch) -> None:
    milvus = Settings(_env_file=None, retrieval_backend="milvus")
    fallback = Settings(_env_file=None, retrieval_backend="pg_local_fallback")
    assert milvus.retrieval_backend == "milvus"
    assert fallback.retrieval_backend == "pg_local_fallback"
    with pytest.raises(ValidationError):
        Settings(_env_file=None, retrieval_backend="other")

    monkeypatch.setenv("RETRIEVAL_BACKEND", "pg_local_fallback")
    monkeypatch.setenv("ENABLE_HEADERLESS_TABLE_MERGE", "false")
    from_env = Settings(_env_file=None)
    assert from_env.retrieval_backend == "pg_local_fallback"
    assert from_env.enable_headerless_table_merge is False


def test_database_url_quotes_credentials(clean_env: None) -> None:
    settings = Settings(_env_file=None, pg_user="poly mer", pg_password="p@ss/word")
    assert settings.database_url == (
        "postgresql://poly+mer:p%40ss%2Fword@127.0.0.1:5432/polymer_kb"
    )


def test_get_settings_returns_defaults(clean_env: None) -> None:
    settings = get_settings()
    assert settings.milvus_collection_name == "polymer_knowledge_chunks"
    assert settings.enable_headerless_table_merge is False
    assert settings.retrieval_backend == "milvus"
    assert get_settings() is settings


def test_env_example_lists_safe_defaults() -> None:
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    required = (
        "PG_HOST=",
        "PG_PORT=",
        "PG_DATABASE=",
        "PG_USER=",
        "PG_PASSWORD=",
        "MILVUS_URI=",
        "MILVUS_COLLECTION_NAME=polymer_knowledge_chunks",
        "RETRIEVAL_BACKEND=milvus",
        "MINERU_API_BASE_URL=https://mineru.net/api/v4",
        "MINERU_API_KEY=",
        "DASHSCOPE_API_KEY=",
        "DASHSCOPE_BASE_URL=",
        "ENABLE_HEADERLESS_TABLE_MERGE=false",
        "PROJECT_ROOT=",
        "DATA_DIR=",
        "PARSED_CACHE_DIR=",
        "LLM_CACHE_DIR=",
        "EVAL_DIR=",
    )
    missing = [item for item in required if item not in text]
    assert missing == []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        if key.endswith("API_KEY") and not key.startswith("ALLOW_"):
            assert value.strip() == ""


def test_gitignore_covers_prd_and_awr() -> None:
    lines = []
    for raw in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if stripped and not stripped.startswith("#"):
            lines.append(stripped)
    missing = [item for item in _GITIGNORE_ENTRIES if item not in lines]
    assert missing == []
    pdf_rule = lines.index("*.pdf")
    assert lines.index("!tests/fixtures/**/*.pdf") > pdf_rule
    assert lines.index("!data/fixtures/**/*.pdf") > pdf_rule


def test_compose_memory_caps_and_volume_mounts() -> None:
    document = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))
    services = document["services"]
    assert set(services) == {"postgres", "etcd", "minio", "milvus-standalone"}
    assert services["postgres"]["mem_limit"] == "1g"
    assert services["milvus-standalone"]["mem_limit"] == "4g"
    assert services["minio"]["mem_limit"] == "1g"
    assert services["etcd"]["mem_limit"] == "512m"
    assert services["postgres"]["image"] == "postgres:16-alpine"
    assert services["milvus-standalone"]["image"] == "milvusdb/milvus:v2.5.4"

    for name, service in services.items():
        volumes = service.get("volumes") or []
        assert volumes, name
        for mount in volumes:
            source = mount.split(":", 1)[0].replace("\\", "/")
            assert source.startswith("./volumes/"), mount

    postgres_check = " ".join(services["postgres"]["healthcheck"]["test"])
    assert "pg_isready" in postgres_check
    milvus_check = " ".join(services["milvus-standalone"]["healthcheck"]["test"])
    assert "9091/healthz" in milvus_check
    depends_on = services["milvus-standalone"]["depends_on"]
    assert depends_on["etcd"]["condition"] == "service_healthy"
    assert depends_on["minio"]["condition"] == "service_healthy"


def test_src_and_eval_do_not_import_awr() -> None:
    offenders: list[str] = []
    for root in (ROOT / "src" / "polymer_kb", ROOT / "eval"):
        for path in root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                modules: list[str | None] = []
                if isinstance(node, ast.Import):
                    modules.extend(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom):
                    modules.append(node.module)
                for module in modules:
                    if module is None:
                        continue
                    top = module.split(".", 1)[0]
                    if top == "awr":
                        offenders.append(f"{path}:{node.lineno} imports {module}")
    assert offenders == []
