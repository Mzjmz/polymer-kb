"""Offline validation checks for GW-05 deployment artifacts."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

_SECRET_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)

_EXPECTED_GATEWAY_ENV = {
    "GATEWAY_PORT": "8000",
    "GATEWAY_AUTH_MODE": "none",
    "GATEWAY_API_KEYS_JSON": "",
    "GATEWAY_API_KEYS_FILE": "",
    "GATEWAY_ALLOW_INSECURE_PUBLIC_BIND": "false",
    "GATEWAY_CORS_ORIGINS": "",
    "GATEWAY_MAX_CONCURRENT_LLM": "12",
    "GATEWAY_LLM_RATE_LIMIT_PER_MIN": "0",
    "GATEWAY_LLM_RATE_LIMIT_BURST": "0",
    "GATEWAY_ENABLE_MCP_HTTP": "true",
    "GATEWAY_ENABLE_OPENAI_COMPAT": "false",
    "GATEWAY_AUDIT_LOG_ENABLED": "true",
    "GATEWAY_WEB_DIST_DIR": "web/dist",
}


def _assert_no_hardcoded_secrets(text: str, label: str) -> None:
    for pattern in _SECRET_PATTERNS:
        assert not pattern.search(text), f"Potential hardcoded secret in {label}: {pattern.pattern}"


def test_dockerfile_is_multistage_non_root_and_fail_closed() -> None:
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    _assert_no_hardcoded_secrets(text, "Dockerfile")

    assert re.search(r"^FROM\s+node:\S+\s+AS\s+web-builder\b", text, re.MULTILINE)
    assert re.search(r"^FROM\s+python:3\.12-slim\s+AS\s+runtime\b", text, re.MULTILINE)
    assert "npm ci" in text
    assert "npm run build" in text
    assert "COPY --from=web-builder /build/web/dist /app/web/dist" in text
    assert "COPY sql/ ./sql/" in text
    assert "GATEWAY_WEB_DIST_DIR=/app/web/dist" in text
    assert re.search(r"^USER\s+polymer\s*$", text, re.MULTILINE)
    assert "EXPOSE 8000" in text
    assert "HEALTHCHECK" in text
    assert "http://127.0.0.1:8000/healthz" in text
    assert 'CMD ["polymer-kb", "serve", "--host", "0.0.0.0", "--port", "8000"]' in text
    assert "--allow-insecure-public" not in text


def test_dockerignore_excludes_secrets_caches_and_build_outputs() -> None:
    entries = {
        line.strip()
        for line in (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    required = {
        ".git",
        ".venv",
        ".awr",
        ".env",
        ".env.*",
        "!.env.example",
        "volumes",
        "data/raw_pdfs",
        "data/parsed_cache",
        "data/llm_cache",
        "data/eval/eval_traces",
        "web/node_modules",
        "web/dist",
        "docs/architecture",
    }
    assert required <= entries


def test_compose_gateway_overlay_is_safe_and_loopback_bound() -> None:
    raw = (ROOT / "docker-compose.gateway.yml").read_text(encoding="utf-8")
    _assert_no_hardcoded_secrets(raw, "docker-compose.gateway.yml")

    document = yaml.safe_load(raw)
    assert isinstance(document, dict)
    gateway = document["services"]["gateway"]

    assert gateway["build"] == {"context": ".", "dockerfile": "Dockerfile"}
    assert gateway["container_name"] == "polymer-kb-gateway"
    assert gateway["mem_limit"] == "1g"
    assert gateway["restart"] == "unless-stopped"

    ports = gateway["ports"]
    assert ports == ["127.0.0.1:${GATEWAY_PORT:-8000}:8000"]

    env = gateway["environment"]
    assert env["PG_HOST"] == "postgres"
    assert str(env["PG_PORT"]) == "5432"
    assert env["MILVUS_URI"] == "http://milvus-standalone:19530"
    assert env["PG_PASSWORD"] == "${PG_PASSWORD:-}"
    assert env["MINIO_SECRET_KEY"] == "${MINIO_SECRET_KEY:-}"
    assert env["GATEWAY_DEPLOYMENT_PROFILE"] == "${GATEWAY_DEPLOYMENT_PROFILE:-production}"
    assert env["GATEWAY_AUTH_MODE"] == "${GATEWAY_AUTH_MODE:-api_key}"
    assert env["GATEWAY_ALLOW_INSECURE_PUBLIC_BIND"] == (
        "${GATEWAY_ALLOW_INSECURE_PUBLIC_BIND:-false}"
    )
    assert env["GATEWAY_ENABLE_OPENAI_COMPAT"] == "${GATEWAY_ENABLE_OPENAI_COMPAT:-false}"
    assert env["GATEWAY_LLM_RATE_LIMIT_PER_MIN"] == "${GATEWAY_LLM_RATE_LIMIT_PER_MIN:-0}"
    assert env["GATEWAY_LLM_RATE_LIMIT_BURST"] == "${GATEWAY_LLM_RATE_LIMIT_BURST:-0}"
    assert env["GATEWAY_WEB_DIST_DIR"] == "/app/web/dist"

    volumes = gateway["volumes"]
    assert volumes
    for mount in volumes:
        source = mount.split(":", 1)[0].replace("\\", "/")
        assert source.startswith("./volumes/"), mount

    depends_on = gateway["depends_on"]
    assert depends_on["postgres"]["condition"] == "service_healthy"
    assert depends_on["milvus-standalone"]["condition"] == "service_healthy"

    healthcheck_test = " ".join(gateway["healthcheck"]["test"])
    assert "http://127.0.0.1:8000/healthz" in healthcheck_test


def test_caddyfile_supports_unbuffered_streaming_and_security_headers() -> None:
    text = (ROOT / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    _assert_no_hardcoded_secrets(text, "deploy/Caddyfile")

    for path in ("/mcp", "/mcp/*", "/v1/chat/completions", "/api/v1/answer/stream"):
        assert path in text
    assert "flush_interval -1" in text
    assert "max_size 35MB" in text
    assert "response_header_timeout 300s" in text
    assert "encode zstd gzip" in text
    assert "X-Request-ID" in text
    assert "X-Forwarded-For" in text
    assert "X-Forwarded-Proto" in text
    for header in (
        "Strict-Transport-Security",
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
    ):
        assert header in text


def test_nginx_conf_supports_unbuffered_streaming_and_security_headers() -> None:
    text = (ROOT / "deploy" / "nginx.conf").read_text(encoding="utf-8")
    _assert_no_hardcoded_secrets(text, "deploy/nginx.conf")

    assert "upstream polymer_kb_gateway" in text
    assert "server 127.0.0.1:8000;" in text
    assert "return 301 https://$host$request_uri;" in text
    assert "TLSv1.2 TLSv1.3" in text
    assert "client_max_body_size 35m;" in text

    for path in (
        "location = /mcp",
        "location ^~ /mcp/",
        "location = /v1/chat/completions",
        "location = /api/v1/answer/stream",
    ):
        assert path in text

    assert "proxy_http_version 1.1;" in text
    assert "gzip off;" in text
    assert "proxy_buffering off;" in text
    assert "proxy_cache off;" in text
    assert "proxy_read_timeout 300s;" in text
    assert "proxy_send_timeout 300s;" in text
    assert "proxy_read_timeout 180s;" in text
    assert "proxy_hide_header X-Content-Type-Options;" in text
    assert "proxy_hide_header X-Frame-Options;" in text
    assert "proxy_hide_header Referrer-Policy;" in text
    assert "Mcp-Session-Id" in text
    assert "X-Request-ID" in text
    assert "X-Forwarded-For" in text
    assert "X-Forwarded-Proto" in text
    # Guard against Nginx add_header inheritance trap inside location blocks
    # (any location using add_header must re-declare all core server security headers)
    # and trailing-slash rewrite bugs on /mcp proxy_pass.
    for loc_match in re.finditer(r"location\s+[^{]+\{([^}]*)\}", text, re.DOTALL):
        loc_body = loc_match.group(1)
        if "add_header" in loc_body:
            for req_hdr in (
                "Strict-Transport-Security",
                "X-Content-Type-Options",
                "X-Frame-Options",
                "Referrer-Policy",
            ):
                assert req_hdr in loc_body, (
                    f"add_header inside location drops server header {req_hdr}: {loc_match.group(0)}"
                )
        assert "proxy_pass http://polymer_kb_gateway/;" not in loc_body
    for header in (
        "Strict-Transport-Security",
        "X-Content-Type-Options",
        "X-Frame-Options",
        "Referrer-Policy",
    ):
        assert header in text


def test_env_example_includes_safe_gateway_defaults() -> None:
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    _assert_no_hardcoded_secrets(text, ".env.example")

    parsed: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        parsed[key.strip()] = value.strip()

    for key, expected in _EXPECTED_GATEWAY_ENV.items():
        assert key in parsed, f"Missing {key} in .env.example"
        assert parsed[key] == expected, f"{key}: expected {expected!r}, got {parsed[key]!r}"
