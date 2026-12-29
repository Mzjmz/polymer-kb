"""Stage A Slice A3 tests: MCP shared auth factory, zero-egress hard guardrail, PG budget."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import types
import zipfile
from pathlib import Path
from typing import Any, Self

import httpx
import pytest
from fastapi.testclient import TestClient

import polymer_kb.api.document_upload as upload_mod
import polymer_kb.config as config_mod
import polymer_kb.mcp.server as mcp_server_mod
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy
from polymer_kb.api.middleware import GatewayGovernanceMiddleware
from polymer_kb.api.schemas import (
    AnswerRequest,
    ExperimentAdviseRequest,
    HealthResponse,
    LiteratureSearchRequest,
    RoutedQueryRequest,
)
from polymer_kb.api.service import PolymerKBService
from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.clients.mineru import MinerUClient
from polymer_kb.config import Settings
from polymer_kb.contracts.egress import (
    PrivateEgressBlockedError,
    egress_scope_context,
)
from polymer_kb.experiments.advisor import advise_next_experiment as run_advisor
from polymer_kb.experiments.models import ProjectAnalysisSnapshot
from polymer_kb.ingestion.pipeline import DocumentMetadata, ingest_mineru_payload, ingest_pdf_file


class _StubService:
    """Minimal zero-IO stub implementing methods referenced by FastAPI/FastMCP."""

    default_verify_answer = True

    def health(self) -> HealthResponse:
        return HealthResponse(status="ok")

    def close(self) -> None:
        return None


def _count_middleware(app: Any, cls: type[Any]) -> int:
    count = 0
    for item in getattr(app, "user_middleware", ()):
        if item.cls is cls:
            count += 1
    return count


def _sample_sse_bytes(text: str = "ok") -> bytes:
    return (
        f'data: {{"choices":[{{"delta":{{"content":"{text}"}},"finish_reason":"stop"}}]}}\n\n'
        "data: [DONE]\n\n"
    ).encode()


def _make_dashscope_spy(
    *,
    calls: list[httpx.Request],
    chat_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1",
    rerank_url: str = "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank",
) -> httpx.Client:
    def _handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        path = req.url.path
        if path.endswith("/embeddings"):
            return httpx.Response(
                200,
                json={"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3, 0.4]}]},
            )
        if path.endswith(("/text-rerank", "/rerank")):
            return httpx.Response(
                200,
                json={"output": {"results": [{"index": 0, "relevance_score": 0.9}]}},
            )
        body = req.content.decode("utf-8", errors="ignore")
        if '"stream": true' in body or '"stream":true' in body:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_sample_sse_bytes("ok"),
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": '{"ok": true}'},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
            },
        )

    _ = (chat_url, rerank_url)
    return httpx.Client(transport=httpx.MockTransport(_handler))


def _make_mineru_zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "content_list.json",
            json.dumps([{"type": "text", "page_idx": 0, "text": "hello polymer"}]),
        )
    return buf.getvalue()


def _make_mineru_spy(calls: list[httpx.Request]) -> httpx.Client:
    zip_blob = _make_mineru_zip_bytes()

    def _handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if req.method == "POST" and req.url.path.endswith("/file-urls/batch"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "batch_id": "b1",
                        "file_urls": ["https://oss.aliyuncs.com/upload/test.pdf"],
                    },
                },
            )
        if req.method == "PUT":
            return httpx.Response(200)
        if req.method == "GET" and "/extract-results/batch/" in req.url.path:
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {
                                "data_id": "d1",
                                "file_name": "test.pdf",
                                "state": "done",
                                "full_zip_url": "https://cdn.mineru.net/result.zip",
                            }
                        ]
                    },
                },
            )
        return httpx.Response(200, content=zip_blob)

    return httpx.Client(transport=httpx.MockTransport(_handler))


# ---------------------------------------------------------------------------
# 1. MCP shared auth factory, no double-mount, OpenAPI 15 paths, 4 tools
# ---------------------------------------------------------------------------


def test_mcp_shared_factory_and_no_double_mount(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom_settings() -> Any:
        raise AssertionError("create_mcp_http_app/create_app must not call get_settings()")

    monkeypatch.setattr(config_mod, "get_settings", _boom_settings)

    stub = _StubService()
    standalone_app = mcp_server_mod.create_mcp_http_app(stub)  # type: ignore[arg-type]
    assert _count_middleware(standalone_app, GatewayGovernanceMiddleware) == 1

    mounted_inner = mcp_server_mod.create_mcp_http_app(
        stub,  # type: ignore[arg-type]
        include_governance_middleware=False,
    )
    assert _count_middleware(mounted_inner, GatewayGovernanceMiddleware) == 0

    full_app = create_app(stub, enable_mcp_http=True)  # type: ignore[arg-type]
    assert _count_middleware(full_app, GatewayGovernanceMiddleware) == 1

    mcp_mount = next(r for r in full_app.routes if getattr(r, "path", None) == "/mcp")
    assert _count_middleware(mcp_mount.app, GatewayGovernanceMiddleware) == 0

    # FastMCP strictly 4 atomic tools
    server = mcp_server_mod.create_mcp_server(stub)  # type: ignore[arg-type]
    tools = asyncio.run(server.list_tools())
    assert len(tools) == 4
    assert {t.name for t in tools} == {
        "resolve_material_entity",
        "query_structured_properties",
        "search_literature_evidence",
        "get_evidence_source",
    }

    # Public /openapi.json strictly 15 paths & /healthz zero-IO
    with TestClient(full_app) as client:
        assert client.get("/healthz").status_code == 200
        schema = client.get("/openapi.json").json()
        assert len(schema["paths"]) == 15


def test_mcp_main_reuses_create_mcp_http_app_and_validates_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {"factory_calls": 0, "uvicorn_runs": 0}
    orig_factory = mcp_server_mod.create_mcp_http_app

    def _spy_factory(*args: Any, **kwargs: Any) -> Any:
        captured["factory_calls"] += 1
        captured["factory_kwargs"] = kwargs
        return orig_factory(*args, **kwargs)

    class _FakeSettings:
        gateway_auth_mode = "none"
        gateway_allow_insecure_public_bind = False
        gateway_deployment_profile = "local_dev"
        gateway_mcp_stateless_http = True
        cors_origins_list = ()
        gateway_max_concurrent_llm = 4
        gateway_llm_queue_timeout_s = 5.0
        gateway_llm_rate_limit_per_min = 0
        gateway_llm_rate_limit_burst = 0
        gateway_trusted_proxies = ""
        gateway_redis_url = ""
        gateway_audit_log_enabled = False
        database_url = "postgresql://u:p@127.0.0.1:5432/polymer_kb"
        pg_password = "p"
        minio_secret_key = ""
        gateway_redis_require_tls = True
        gateway_workers = 1

    fake_handle = types.SimpleNamespace(service=_StubService(), close=lambda: None)
    monkeypatch.setattr(mcp_server_mod, "get_settings", lambda: _FakeSettings())
    monkeypatch.setattr(mcp_server_mod, "build_runtime", lambda *_a, **_kw: fake_handle)
    monkeypatch.setattr(mcp_server_mod, "create_mcp_http_app", _spy_factory)
    monkeypatch.setattr(
        mcp_server_mod.uvicorn,
        "run",
        lambda app, **kw: captured.update({"uvicorn_app": app, "uvicorn_runs": captured["uvicorn_runs"] + 1}),
    )

    assert mcp_server_mod.main(["--transport", "http", "--host", "0.0.0.0"]) == 2
    assert captured["factory_calls"] == 0

    assert mcp_server_mod.main(["--transport", "http", "--host", "127.0.0.1", "--port", "8099"]) == 0
    assert captured["factory_calls"] == 1
    assert captured["factory_kwargs"]["include_governance_middleware"] is True
    assert _count_middleware(captured["uvicorn_app"], GatewayGovernanceMiddleware) == 1
    assert captured["uvicorn_runs"] == 1


# ---------------------------------------------------------------------------
# 2. Production profile checks (pypdf reject + PG connection budget)
# ---------------------------------------------------------------------------


def test_production_profile_rejects_pypdf_and_validates_pg_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GATEWAY_REJECT_PYPDF_FALLBACK", raising=False)
    prod = Settings(
        gateway_deployment_profile="production",
        pg_pool_max_size=30,
        gateway_workers=4,
        pg_max_connections_budget=100,
    )
    assert prod.gateway_reject_pypdf_fallback is True
    assert upload_mod._should_reject_pypdf_fallback(prod) is True
    with pytest.raises(ValueError, match="PG connection budget exceeded"):
        prod.validate_pg_connection_budget()

    monkeypatch.setattr(config_mod, "get_settings", lambda: prod)
    prod_app = create_app(_StubService(), enable_mcp_http=False)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="PG connection budget exceeded"), TestClient(prod_app):
        pass

    dev = Settings(gateway_deployment_profile="local_dev")
    assert dev.gateway_reject_pypdf_fallback is False
    assert upload_mod._should_reject_pypdf_fallback(dev) is False
    assert dev.effective_private_egress_policy == "dev_allow"


# ---------------------------------------------------------------------------
# 3. Red-team 0-byte outbound egress tests: DashScopeClient & MinerUClient
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("policy", ["block", "allowlist"])
@pytest.mark.parametrize("scope_tag", ["project:secret_01", None])
def test_dashscope_zero_bytes_egress_unary_and_stream(
    tmp_path: Path,
    policy: str,
    scope_tag: str | None,
) -> None:
    calls: list[httpx.Request] = []
    client = DashScopeClient(
        tmp_path / "cache",
        api_key="sk-test",
        http_client=_make_dashscope_spy(calls=calls),
        private_egress_policy=policy,
        private_egress_allowlist_hosts=(),
        deployment_profile="production",
        max_retries=2,
    )
    try:
        with pytest.raises(PrivateEgressBlockedError):
            client.extract_structured(
                "hash_u",
                [{"role": "user", "content": "secret"}],
                "qwen-plus",
                "v1",
                "s1",
                scope_tag=scope_tag,
            )
        with pytest.raises(PrivateEgressBlockedError):
            client.stream_chat(
                "hash_s",
                [{"role": "user", "content": "secret"}],
                "qwen-plus",
                "v1",
                "s1",
                scope_tag=scope_tag,
            )
        with pytest.raises(PrivateEgressBlockedError):
            client.embed_texts(["secret"], dimensions=4, scope_tag=scope_tag)
        with pytest.raises(PrivateEgressBlockedError):
            client.rerank("secret", ["doc"], scope_tag=scope_tag)
        with pytest.raises(PrivateEgressBlockedError):
            client._post_json(
                "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
                {"model": "qwen-plus"},
                scope_tag=scope_tag,
            )
        assert len(calls) == 0
        assert client.circuit_breaker.state == "closed"
        assert client.circuit_breaker.consecutive_failures == 0
    finally:
        client.close()


def test_dashscope_allowlist_public_dev_allow_and_cache_hit(tmp_path: Path) -> None:
    # 1) Allowlist permits matching internal host
    calls_allow: list[httpx.Request] = []
    allow_client = DashScopeClient(
        tmp_path / "cache_allow",
        api_key="sk-test",
        base_url="https://llm.internal.local/v1",
        rerank_url="https://llm.internal.local/v1/rerank",
        http_client=_make_dashscope_spy(calls=calls_allow),
        private_egress_policy="allowlist",
        private_egress_allowlist_hosts=("llm.internal.local",),
        deployment_profile="production",
        max_retries=0,
    )
    try:
        res = allow_client.embed_texts(["x"], dimensions=4, scope_tag="project:secret_01")
        assert len(res.vectors) == 1
        assert len(calls_allow) == 1
        stream_res = allow_client.stream_chat(
            "h_allow_stream",
            [{"role": "user", "content": "hi"}],
            "qwen-plus",
            "v1",
            "s1",
            scope_tag="project:secret_01",
        )
        assert stream_res.content == "ok"
        assert len(calls_allow) == 2
    finally:
        allow_client.close()

    # 2) Non-matching host blocked under allowlist
    calls_denied: list[httpx.Request] = []
    denied_client = DashScopeClient(
        tmp_path / "cache_denied",
        api_key="sk-test",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        http_client=_make_dashscope_spy(calls=calls_denied),
        private_egress_policy="allowlist",
        private_egress_allowlist_hosts=("llm.internal.local",),
        deployment_profile="production",
    )
    try:
        with pytest.raises(PrivateEgressBlockedError):
            denied_client.embed_texts(["x"], dimensions=4, scope_tag="project:secret_01")
        assert len(calls_denied) == 0
    finally:
        denied_client.close()

    # 3) public scope allowed under block; warm cache hit for private scope does 0 HTTP & succeeds
    calls_pub: list[httpx.Request] = []
    pub_client = DashScopeClient(
        tmp_path / "cache_pub",
        api_key="sk-test",
        http_client=_make_dashscope_spy(calls=calls_pub),
        private_egress_policy="block",
        deployment_profile="production",
    )
    try:
        # Warm cache via public scope
        pub_res = pub_client.extract_structured(
            "same_hash",
            [{"role": "user", "content": "hi"}],
            "qwen-plus",
            "v1",
            "s1",
            scope_tag="public",
        )
        assert pub_res.from_cache is False
        assert len(calls_pub) == 1

        # Cache hit under private scope + block policy MUST succeed with 0 extra HTTP
        hit_res = pub_client.extract_structured(
            "same_hash",
            [{"role": "user", "content": "hi"}],
            "qwen-plus",
            "v1",
            "s1",
            scope_tag="project:secret_01",
        )
        assert hit_res.from_cache is True
        assert len(calls_pub) == 1
    finally:
        pub_client.close()

    # 4) local_dev default (dev_allow) allows private scope (zero regression)
    calls_dev: list[httpx.Request] = []
    dev_client = DashScopeClient(
        tmp_path / "cache_dev",
        api_key="sk-test",
        http_client=_make_dashscope_spy(calls=calls_dev),
        private_egress_policy="dev_allow",
        deployment_profile="local_dev",
    )
    try:
        dev_res = dev_client.embed_texts(["dev"], dimensions=4, scope_tag="project:secret_01")
        assert len(dev_res.vectors) == 1
        assert len(calls_dev) == 1
    finally:
        dev_client.close()


def test_dashscope_scope_precedence_with_contextvar(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []
    client = DashScopeClient(
        tmp_path / "cache_prec",
        api_key="sk-test",
        http_client=_make_dashscope_spy(calls=calls),
        private_egress_policy="block",
        deployment_profile="production",
        scope_tag=None,
    )
    try:
        # ContextVar drives effective scope -> blocked
        with egress_scope_context("project:secret_01"):
            with pytest.raises(PrivateEgressBlockedError) as exc_info:
                client.embed_texts(["a"], dimensions=4)
            assert exc_info.value.scope_tag == "project:secret_01"
            assert len(calls) == 0

            # Explicit method scope_tag="public" overrides ContextVar
            ok = client.embed_texts(["a"], dimensions=4, scope_tag="public")
            assert len(ok.vectors) == 1
            assert len(calls) == 1
    finally:
        client.close()


@pytest.mark.parametrize("policy", ["block", "allowlist"])
@pytest.mark.parametrize("scope_tag", ["project:secret_01", None])
def test_mineru_zero_bytes_egress_and_cache_hit(
    tmp_path: Path,
    policy: str,
    scope_tag: str | None,
) -> None:
    calls: list[httpx.Request] = []
    cache_dir = tmp_path / "mineru_cache"
    pdf_bytes = b"%PDF-1.4\nhello"
    client = MinerUClient(
        cache_dir,
        api_key="mk-test",
        http_client=_make_mineru_spy(calls),
        private_egress_policy=policy,
        private_egress_allowlist_hosts=(),
        deployment_profile="production",
        max_retries=2,
    )
    try:
        with pytest.raises(PrivateEgressBlockedError):
            client.parse_pdf(pdf_bytes, file_name="secret.pdf", scope_tag=scope_tag)
        assert len(calls) == 0
    finally:
        client.close()


def test_mineru_public_allowed_and_warm_cache_skips_egress(tmp_path: Path) -> None:
    calls: list[httpx.Request] = []
    cache_dir = tmp_path / "mineru_cache_ok"
    pdf_bytes = b"%PDF-1.4\npublic-doc"
    sha = hashlib.sha256(pdf_bytes).hexdigest()
    pkg = tmp_path / "offline.zip"
    pkg.write_bytes(_make_mineru_zip_bytes())

    client = MinerUClient(
        cache_dir,
        api_key="mk-test",
        http_client=_make_mineru_spy(calls),
        private_egress_policy="block",
        deployment_profile="production",
    )
    try:
        # Warm cache offline (0 HTTP)
        loaded = client.load_offline_package(pkg, pdf_sha256=sha, model_version="vlm")
        assert loaded.pdf_sha256 == sha
        assert len(calls) == 0

        # Cache hit under block + private scope MUST succeed with 0 HTTP
        cached = client.parse_pdf(pdf_bytes, file_name="doc.pdf", scope_tag="project:secret_01")
        assert cached.from_cache is True
        assert len(calls) == 0

        # Public scope on cache miss allowed
        other_pdf = b"%PDF-1.4\nother-public"
        parsed = client.parse_pdf(other_pdf, file_name="other.pdf", scope_tag="public")
        assert parsed.from_cache is False
        assert len(calls) >= 1
    finally:
        client.close()


# ---------------------------------------------------------------------------
# 4. End-to-end propagation: service, pipeline, document_upload
# ---------------------------------------------------------------------------


def test_service_propagates_egress_scope_context_blocking_dashscope(
    tmp_path: Path,
) -> None:
    calls: list[httpx.Request] = []
    ds_client = DashScopeClient(
        tmp_path / "svc_cache",
        api_key="sk-test",
        http_client=_make_dashscope_spy(calls=calls),
        private_egress_policy="block",
        deployment_profile="production",
    )

    class _FakeRetriever:
        config = None

        def query(self, query: str, **kwargs: Any) -> Any:
            _ = kwargs
            ds_client.embed_texts([query], dimensions=4)
            raise AssertionError("should have been blocked")

        def search_literature(self, query: str, **kwargs: Any) -> Any:
            _ = kwargs
            ds_client.embed_texts([query], dimensions=4)
            raise AssertionError("should have been blocked")

    svc = PolymerKBService(retriever=_FakeRetriever())  # type: ignore[arg-type]
    try:
        with pytest.raises(PrivateEgressBlockedError) as exc1:
            svc.routed_query(
                RoutedQueryRequest(query="PA66 Tg", caller_scope_filter="project:secret_01")
            )
        assert exc1.value.scope_tag == "project:secret_01"

        with pytest.raises(PrivateEgressBlockedError) as exc2:
            svc.search_literature_evidence(
                LiteratureSearchRequest(query="PA66 Tg", caller_scope_filter="project:secret_01")
            )
        assert exc2.value.scope_tag == "project:secret_01"

        with pytest.raises(PrivateEgressBlockedError) as exc3:
            svc.answer_query(
                AnswerRequest(query="PA66 Tg", caller_scope_filter="project:secret_01")
            )
        assert exc3.value.scope_tag == "project:secret_01"

        assert len(calls) == 0
    finally:
        ds_client.close()


def test_pipeline_propagates_scope_tag_to_mineru_and_dashscope(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "secret.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\nprivate-data")

    mineru_calls: list[httpx.Request] = []
    mineru = MinerUClient(
        tmp_path / "mineru_pipe",
        api_key="mk-test",
        http_client=_make_mineru_spy(mineru_calls),
        private_egress_policy="block",
        deployment_profile="production",
    )
    ds_calls: list[httpx.Request] = []
    ds = DashScopeClient(
        tmp_path / "ds_pipe",
        api_key="sk-test",
        http_client=_make_dashscope_spy(calls=ds_calls),
        private_egress_policy="block",
        deployment_profile="production",
    )
    try:
        meta = DocumentMetadata(
            doc_type="TDS",
            polymer_family="PA66",
            scope_tag="project:secret_01",
        )
        with pytest.raises(PrivateEgressBlockedError) as exc_mineru:
            ingest_pdf_file(
                conn=None,  # type: ignore[arg-type]
                pdf_path=pdf_path,
                metadata=meta,
                mineru_client=mineru,
                dashscope_client=ds,
            )
        assert exc_mineru.value.scope_tag == "project:secret_01"
        assert len(mineru_calls) == 0
        assert len(ds_calls) == 0

        # Direct ingest_mineru_payload with a text block triggers DashScope extraction -> blocked
        fake_conn = types.SimpleNamespace(
            cursor=lambda **_kw: _EmptyCursor(),
            execute=lambda *_a, **_kw: _EmptyCursor(),
        )
        payload = [
            {
                "type": "text",
                "page_idx": 0,
                "text": "PA66 tensile strength is 80 MPa at 23 C.",
            }
        ]
        with pytest.raises(PrivateEgressBlockedError) as exc_ds:
            ingest_mineru_payload(
                fake_conn,  # type: ignore[arg-type]
                payload,
                meta,
                dashscope_client=ds,
                extract_text_blocks="all",
            )
        assert exc_ds.value.scope_tag == "project:secret_01"
        assert len(ds_calls) == 0
    finally:
        mineru.close()
        ds.close()


class _EmptyCursor:
    rowcount = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def execute(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def fetchall(self) -> list[Any]:
        return []

    def fetchone(self) -> None:
        return None


def test_document_upload_pipeline_blocks_private_egress_without_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache_root = tmp_path / "cache"
    upload_dir = cache_root / "_uploads" / "job_egress"
    upload_dir.mkdir(parents=True)
    upload_path = upload_dir / "upload_job_egress.pdf"
    upload_path.write_bytes(b"%PDF-1.4\nprivate-upload")

    fake_settings = Settings(
        gateway_deployment_profile="local_dev",
        gateway_private_egress_policy="block",
        gateway_private_egress_allowlist_hosts="",
        mineru_api_key="mk-test",
        dashscope_api_key="sk-test",
        parsed_cache_dir=cache_root,
        llm_cache_dir=tmp_path / "llm_cache",
    )
    monkeypatch.setattr(upload_mod, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(upload_mod, "_precheck_cross_tenant_conflict", lambda *_a, **_kw: None)

    spy_calls: list[httpx.Request] = []
    orig_mineru = upload_mod.MinerUClient

    def _spy_mineru(*args: Any, **kwargs: Any) -> MinerUClient:
        kwargs["http_client"] = _make_mineru_spy(spy_calls)
        return orig_mineru(*args, **kwargs)

    monkeypatch.setattr(upload_mod, "MinerUClient", _spy_mineru)

    mgr = upload_mod.DocumentUploadJobManager()
    mgr.create_job(
        file_name="secret.pdf",
        doc_type="TDS",
        polymer_family="PA66",
        scope_tag="project:secret_01",
        job_id="job_egress",
    )
    upload_mod._run_upload_pipeline(
        manager=mgr,
        service=_StubService(),
        job_id="job_egress",
        upload_dir=upload_dir,
        upload_path=upload_path,
        cache_root=cache_root,
        file_name="secret.pdf",
        doc_type="TDS",
        polymer_family="PA66",
        scope_tag="project:secret_01",
        title=None,
        manufacturer=None,
        sync=False,
    )
    job = mgr.get_job("job_egress")
    assert job is not None
    assert job.status == "failed"
    assert job.parser_backend != "pypdf_fallback"
    assert "PrivateEgressBlockedError" in (job.error or "") or "egress" in (job.error or "").lower()
    assert len(spy_calls) == 0


def test_mcp_auth_policy_passed_to_middleware_in_standalone_app() -> None:
    policy = AuthPolicy(mode="api_key")
    app = mcp_server_mod.create_mcp_http_app(
        _StubService(),  # type: ignore[arg-type]
        auth_policy=policy,
        include_governance_middleware=True,
        governance_middleware_kwargs={"audit_log_enabled": False},
    )
    mw = next(m for m in app.user_middleware if m.cls is GatewayGovernanceMiddleware)
    assert mw.kwargs["auth_policy"] is policy
    assert mw.kwargs["audit_log_enabled"] is False


def test_b1_advisor_propagates_private_egress_blocked_without_retry_or_egress(
    tmp_path: Path,
) -> None:
    snap = ProjectAnalysisSnapshot(
        project_id="p_secret",
        project_code="secret_01",
        scope_tag="project:secret_01",
        title="Proprietary PA66 Flame Retardant",
        polymer_family="PA66",
        status="active",
        run_count=1,
    )

    # 1) Direct advisor must not swallow PrivateEgressBlockedError or retry broad_q3
    lit_calls: list[str] = []

    def _blocking_lit(q: str) -> list[Any]:
        lit_calls.append(q)
        raise PrivateEgressBlockedError(
            provider="dashscope",
            scope_tag="project:secret_01",
            target_host="dashscope.aliyuncs.com",
            policy="block",
        )

    with pytest.raises(PrivateEgressBlockedError):
        run_advisor(
            snap,
            "How to improve secret compound UL94?",
            literature_search_fn=_blocking_lit,
            synthesize_fn=lambda _sys, _usr: "should not run",
        )
    assert len(lit_calls) == 1

    # 2) Full service.advise_next_experiment with block & empty allowlist -> 0 bytes sent
    for policy in ("block", "allowlist"):
        calls: list[httpx.Request] = []
        ds_client = DashScopeClient(
            tmp_path / f"advise_cache_{policy}",
            api_key="sk-test",
            http_client=_make_dashscope_spy(calls=calls),
            private_egress_policy=policy,
            private_egress_allowlist_hosts=(),
            deployment_profile="production",
        )

        class _FakeRetriever:
            config = None

            def __init__(self, client: DashScopeClient) -> None:
                self._client = client

            def search_literature(self, query: str, **kwargs: Any) -> Any:
                _ = kwargs
                self._client.embed_texts([query], dimensions=4)
                raise AssertionError("must be blocked before HTTP")

        svc = PolymerKBService(
            retriever=_FakeRetriever(ds_client),  # type: ignore[arg-type]
            experiment_advisor_fn=lambda _sys, _usr: "should not run",
        )
        svc.get_project_snapshot = lambda *_a, **_kw: snap  # type: ignore[method-assign]
        try:
            with pytest.raises(PrivateEgressBlockedError) as exc_info:
                svc.advise_next_experiment(
                    "secret_01",
                    ExperimentAdviseRequest(
                        query="Improve UL94 for secret resin",
                        caller_scope_filter="project:secret_01",
                        include_literature=True,
                    ),
                )
            assert exc_info.value.scope_tag == "project:secret_01"
            assert len(calls) == 0
        finally:
            ds_client.close()


def test_m1_settings_error_fails_closed_for_dashscope_and_mineru(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _corrupt_settings() -> Any:
        raise RuntimeError("corrupt settings")

    monkeypatch.setattr(config_mod, "get_settings", _corrupt_settings)

    ds_calls: list[httpx.Request] = []
    ds_client = DashScopeClient(
        tmp_path / "ds_fail_closed",
        api_key="sk-test",
        http_client=_make_dashscope_spy(calls=ds_calls),
    )
    mineru_calls: list[httpx.Request] = []
    mineru_client = MinerUClient(
        tmp_path / "mineru_fail_closed",
        api_key="mk-test",
        http_client=_make_mineru_spy(mineru_calls),
    )
    try:
        with pytest.raises(PrivateEgressBlockedError):
            ds_client.embed_texts(["secret"], dimensions=4, scope_tag="project:secret_01")
        with pytest.raises(PrivateEgressBlockedError):
            ds_client.stream_chat(
                "h_fc",
                [{"role": "user", "content": "secret"}],
                "qwen-plus",
                "v1",
                "s1",
                scope_tag="project:secret_01",
            )
        with pytest.raises(PrivateEgressBlockedError):
            mineru_client.parse_pdf(
                b"%PDF-1.4\nsecret",
                file_name="secret.pdf",
                scope_tag="project:secret_01",
            )
        assert len(ds_calls) == 0
        assert len(mineru_calls) == 0
    finally:
        ds_client.close()
        mineru_client.close()


def test_m3_mcp_main_validates_pg_budget_in_production(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    built = {"count": 0}

    prod_over_budget = Settings(
        gateway_deployment_profile="production",
        gateway_auth_mode="none",
        pg_pool_max_size=30,
        gateway_workers=4,
        pg_max_connections_budget=100,
    )

    def _no_build(*_a: Any, **_kw: Any) -> Any:
        built["count"] += 1
        raise AssertionError("build_runtime must not run when PG budget exceeded")

    monkeypatch.setattr(mcp_server_mod, "get_settings", lambda: prod_over_budget)
    monkeypatch.setattr(mcp_server_mod, "validate_public_bind_policy", lambda **_kw: None)
    monkeypatch.setattr(mcp_server_mod, "build_runtime", _no_build)

    assert mcp_server_mod.main(["--transport", "http", "--host", "127.0.0.1"]) == 2
    assert "PG connection budget exceeded" in capsys.readouterr().err
    assert built["count"] == 0


def test_m4_static_public_client_cannot_downgrade_private_context(
    tmp_path: Path,
) -> None:
    ds_calls: list[httpx.Request] = []
    ds_client = DashScopeClient(
        tmp_path / "ds_mono",
        api_key="sk-test",
        http_client=_make_dashscope_spy(calls=ds_calls),
        private_egress_policy="block",
        deployment_profile="production",
        scope_tag="public",
    )
    mineru_calls: list[httpx.Request] = []
    mineru_client = MinerUClient(
        tmp_path / "mineru_mono",
        api_key="mk-test",
        http_client=_make_mineru_spy(mineru_calls),
        private_egress_policy="block",
        deployment_profile="production",
        scope_tag="public",
    )
    try:
        with egress_scope_context("project:secret_01"):
            with pytest.raises(PrivateEgressBlockedError) as ds_exc:
                ds_client.embed_texts(["secret"], dimensions=4)
            assert ds_exc.value.scope_tag == "project:secret_01"

            with pytest.raises(PrivateEgressBlockedError) as m_exc:
                mineru_client.parse_pdf(b"%PDF-1.4\nsecret", file_name="secret.pdf")
            assert m_exc.value.scope_tag == "project:secret_01"
        assert len(ds_calls) == 0
        assert len(mineru_calls) == 0
    finally:
        ds_client.close()
        mineru_client.close()

