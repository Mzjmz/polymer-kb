"""Offline tests for catalog REST wiring, OpenAI-compatible router, and CLI flag."""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from polymer_kb import cli
from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.api.openai_compat import (
    OpenAIChatMessage,
    extract_user_query,
    format_openai_answer_markdown,
)
from polymer_kb.api.schemas import (
    AnswerCitationPayload,
    AnswerRequest,
    AnswerResponse,
    CatalogCapabilities,
    CatalogCounts,
    CatalogDocTypeSummary,
    CatalogDocumentItem,
    CatalogDocumentsResponse,
    CatalogFamilySummary,
    CatalogGradeItem,
    CatalogGradesResponse,
    CatalogOverviewResponse,
    CatalogPropertyVocabularyItem,
    RouteDecisionPayload,
    RoutedQueryResponse,
)


def _api_key_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-public": AuthPrincipal(
                caller_id="pub_reader",
                role="reader",
                allowed_scopes=frozenset({"public"}),
                authenticated=True,
            ),
            "key-alpha": AuthPrincipal(
                caller_id="alpha_only",
                role="reader",
                allowed_scopes=frozenset({"project:alpha"}),
                authenticated=True,
            ),
            "key-admin": AuthPrincipal(
                caller_id="admin_all",
                role="admin",
                allowed_scopes=frozenset({"*"}),
                authenticated=True,
            ),
        },
    )


def _make_answer(
    query: str,
    *,
    mode: str = "C",
    abstained: bool = False,
    abstention_reason: str | None = None,
    answer_text: str = "Fallback answer.",
    structured_answer_text: str | None = "Zytel 70G33L tensile strength = 190 MPa.",
    mechanism_answer_text: str | None = "Glass fibers bridge matrix cracks [doc-lit|blk-2|p.5].",
    warnings: list[str] | None = None,
    citations: list[AnswerCitationPayload] | None = None,
) -> AnswerResponse:
    route = RouteDecisionPayload(
        mode=mode,  # type: ignore[arg-type]
        triggered_mode_a=mode in {"A", "C"},
        trigger_reasons=["property_filter"] if mode in {"A", "C"} else [],
        has_mechanism_intent=mode in {"B", "C"},
        routing_enabled=True,
    )
    resolved_citations = (
        citations
        if citations is not None
        else [
            AnswerCitationPayload(
                doc_id="doc-tds",
                block_id="blk-1",
                page_no=2,
                evidence_role="structured_fact",
                verified=True,
                file_name="Zytel_70G33L.pdf",
            ),
            AnswerCitationPayload(
                doc_id="doc-lit",
                block_id="blk-2",
                page_no=5,
                evidence_role="literature_text",
                verified=False,
                file_name=None,
            ),
        ]
    )
    return AnswerResponse(
        query=query,
        route=route,
        abstained=abstained,
        abstention_reason=abstention_reason,
        answer_text=answer_text,
        structured_answer_text=structured_answer_text,
        mechanism_answer_text=mechanism_answer_text,
        citations=resolved_citations,
        warnings=list(warnings or []),
        query_response=RoutedQueryResponse(
            query=query,
            route=route,
            abstained=abstained,
            abstention_reason=abstention_reason,
        ),
    )


class _StubService:
    default_verify_answer = True

    def __init__(self, *, answer_factory: Any = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._answer_factory = answer_factory

    def close(self) -> None:
        return None

    def get_catalog_overview(
        self,
        *,
        caller_scope_filter: str = "public",
        profile: str = "v1",
        db_name: str | None = None,
        collection_name: str = "polymer_knowledge_chunks",
        capabilities: CatalogCapabilities | None = None,
    ) -> CatalogOverviewResponse:
        self.calls.append(
            (
                "get_catalog_overview",
                {
                    "caller_scope_filter": caller_scope_filter,
                    "profile": profile,
                    "db_name": db_name,
                    "collection_name": collection_name,
                    "capabilities": capabilities,
                },
            )
        )
        return CatalogOverviewResponse(
            scope_tag=caller_scope_filter,
            profile=profile,
            db_name=db_name or "polymer_kb",
            collection_name=collection_name,
            counts=CatalogCounts(
                documents_ready=2,
                documents_total=2,
                grades_total=3,
                active_blocks=10,
                searchable_properties=5,
                open_reviews=0,
                outbox_pending=0,
            ),
            family_distribution=[
                CatalogFamilySummary(
                    polymer_family="PA66",
                    document_count=2,
                    grade_count=3,
                    searchable_property_count=5,
                )
            ],
            doc_type_distribution=[CatalogDocTypeSummary(doc_type="TDS", document_count=2)],
            polymer_families=["PA66"],
            property_vocabulary=[
                CatalogPropertyVocabularyItem(
                    property_name_std="tensile_strength",
                    category="mechanical",
                    si_unit="MPa",
                )
            ],
            capabilities=capabilities or CatalogCapabilities(),
        )

    def list_catalog_documents(
        self,
        *,
        caller_scope_filter: str = "public",
        polymer_family: str | None = None,
        doc_type: str | None = None,
        q: str | None = None,
        latest_only: bool = True,
        limit: int = 20,
        offset: int = 0,
    ) -> CatalogDocumentsResponse:
        self.calls.append(
            (
                "list_catalog_documents",
                {
                    "caller_scope_filter": caller_scope_filter,
                    "polymer_family": polymer_family,
                    "doc_type": doc_type,
                    "q": q,
                    "latest_only": latest_only,
                    "limit": limit,
                    "offset": offset,
                },
            )
        )
        return CatalogDocumentsResponse(
            scope_tag=caller_scope_filter,
            total=1,
            limit=limit,
            offset=offset,
            items=[
                CatalogDocumentItem(
                    doc_id="doc-1",
                    file_name="Zytel_70G33L.pdf",
                    doc_type=doc_type or "TDS",
                    polymer_family=polymer_family or "PA66",
                    manufacturer="DuPont",
                    scope_tag=caller_scope_filter,
                    doc_revision="r1",
                    is_latest_revision=True,
                    parse_status="ready",
                    active_block_count=5,
                    searchable_property_count=3,
                )
            ],
        )

    def list_catalog_grades(
        self,
        *,
        caller_scope_filter: str = "public",
        polymer_family: str | None = None,
        manufacturer: str | None = None,
        q: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> CatalogGradesResponse:
        self.calls.append(
            (
                "list_catalog_grades",
                {
                    "caller_scope_filter": caller_scope_filter,
                    "polymer_family": polymer_family,
                    "manufacturer": manufacturer,
                    "q": q,
                    "limit": limit,
                    "offset": offset,
                },
            )
        )
        return CatalogGradesResponse(
            scope_tag=caller_scope_filter,
            total=1,
            limit=limit,
            offset=offset,
            items=[
                CatalogGradeItem(
                    grade_id="grd-1",
                    canonical_grade="Zytel 70G33L",
                    polymer_family=polymer_family or "PA66",
                    manufacturer=manufacturer or "DuPont",
                    searchable_property_count=3,
                    document_count=1,
                )
            ],
        )

    def answer_query(self, request: AnswerRequest) -> AnswerResponse:
        self.calls.append(("answer_query", request.model_dump()))
        if self._answer_factory is not None:
            return self._answer_factory(request)
        return _make_answer(request.query)


def _parse_sse_events(raw: str) -> tuple[list[dict[str, Any]], bool]:
    events: list[dict[str, Any]] = []
    saw_done = False
    for line in raw.splitlines():
        if not line.startswith("data: "):
            continue
        payload = line[6:].strip()
        if payload == "[DONE]":
            saw_done = True
            break
        events.append(json.loads(payload))
    return events, saw_done


def test_catalog_endpoints_forward_query_args_and_capabilities() -> None:
    svc = _StubService()
    app = create_app(
        svc,  # type: ignore[arg-type]
        ui_profile="stress100",
        ui_db_name="polymer_kb_stress100",
        ui_collection_name="col_stress",
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        enable_openai_compat=True,
    )
    with TestClient(app) as client:
        ov = client.get("/api/v1/catalog/overview", params={"caller_scope_filter": "public"})
        docs = client.get(
            "/api/v1/catalog/documents",
            params={
                "caller_scope_filter": "public",
                "polymer_family": "PA66",
                "doc_type": "TDS",
                "q": "zytel",
                "latest_only": "false",
                "limit": 15,
                "offset": 5,
            },
        )
        grades = client.get(
            "/api/v1/catalog/grades",
            params={
                "caller_scope_filter": "public",
                "polymer_family": "PA66",
                "manufacturer": "DuPont",
                "q": "70G33L",
                "limit": 10,
                "offset": 2,
            },
        )

    assert ov.status_code == 200
    ov_json = ov.json()
    assert ov_json["profile"] == "stress100"
    assert ov_json["db_name"] == "polymer_kb_stress100"
    assert ov_json["collection_name"] == "col_stress"
    assert ov_json["capabilities"] == {
        "mcp_http_enabled": False,
        "mcp_endpoint": "/mcp",
        "openai_compat_enabled": True,
        "auth_mode": "none",
    }

    assert docs.status_code == 200
    assert docs.json()["limit"] == 15
    assert docs.json()["offset"] == 5

    assert grades.status_code == 200
    assert grades.json()["limit"] == 10
    assert grades.json()["offset"] == 2

    assert svc.calls[1] == (
        "list_catalog_documents",
        {
            "caller_scope_filter": "public",
            "polymer_family": "PA66",
            "doc_type": "TDS",
            "q": "zytel",
            "latest_only": False,
            "limit": 15,
            "offset": 5,
        },
    )
    assert svc.calls[2] == (
        "list_catalog_grades",
        {
            "caller_scope_filter": "public",
            "polymer_family": "PA66",
            "manufacturer": "DuPont",
            "q": "70G33L",
            "limit": 10,
            "offset": 2,
        },
    )


def test_catalog_endpoints_validation_and_auth_scope_enforcement() -> None:
    svc = _StubService()
    app = create_app(
        svc,  # type: ignore[arg-type]
        ui_db_name="polymer_kb_test",
        auth_policy=_api_key_policy(),
        enable_mcp_http=False,
        audit_log_enabled=False,
    )
    with TestClient(app) as client:
        # Unauthenticated -> 401
        for path in (
            "/api/v1/catalog/overview",
            "/api/v1/catalog/documents",
            "/api/v1/catalog/grades",
        ):
            assert client.get(path).status_code == 401

        # Project-only key omitting caller_scope_filter -> implicit "public" -> 403
        alpha_headers = {"Authorization": "Bearer key-alpha"}
        for path in (
            "/api/v1/catalog/overview",
            "/api/v1/catalog/documents",
            "/api/v1/catalog/grades",
        ):
            assert client.get(path, headers=alpha_headers).status_code == 403
            assert (
                client.get(
                    path,
                    params={"caller_scope_filter": "public"},
                    headers=alpha_headers,
                ).status_code
                == 403
            )
        assert svc.calls == []

        # Authorized key -> 200 with auth_mode == "api_key"
        ok = client.get(
            "/api/v1/catalog/overview",
            params={"caller_scope_filter": "project:alpha"},
            headers=alpha_headers,
        )
        assert ok.status_code == 200
        assert ok.json()["capabilities"]["auth_mode"] == "api_key"

        # Validation bounds on limit / offset
        pub_headers = {"X-API-Key": "key-public"}
        for path in ("/api/v1/catalog/documents", "/api/v1/catalog/grades"):
            assert client.get(path, params={"limit": 0}, headers=pub_headers).status_code == 422
            assert client.get(path, params={"limit": 101}, headers=pub_headers).status_code == 422
            assert client.get(path, params={"offset": -1}, headers=pub_headers).status_code == 422


def test_openai_compat_disabled_by_default_returns_404() -> None:
    svc = _StubService()
    app = create_app(
        svc,  # type: ignore[arg-type]
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
    )
    assert app.state.openai_compat_enabled is False
    with TestClient(app) as client:
        assert client.get("/v1/models").status_code == 404
        resp = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "hello"}]},
        )
        assert resp.status_code == 404


def test_openai_compat_enabled_models_completion_and_openapi_exclusion() -> None:
    svc = _StubService()
    app = create_app(
        svc,  # type: ignore[arg-type]
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        enable_openai_compat=True,
    )
    assert app.state.openai_compat_enabled is True
    with TestClient(app) as client:
        schema_paths = set(client.get("/openapi.json").json()["paths"])
        assert "/v1/models" not in schema_paths
        assert "/v1/chat/completions" not in schema_paths

        models = client.get("/v1/models")
        assert models.status_code == 200
        models_body = models.json()
        assert models_body["object"] == "list"
        assert models_body["data"][0]["id"] == "polymer-kb"
        assert models_body["data"][0]["object"] == "model"
        assert models_body["data"][0]["owned_by"] == "polymer-kb"

        # Plain string content, uses LAST user message
        resp = client.post(
            "/v1/chat/completions",
            json={
                "model": "polymer-kb",
                "messages": [
                    {"role": "system", "content": "Be concise."},
                    {"role": "user", "content": "First question"},
                    {"role": "assistant", "content": "First answer"},
                    {"role": "user", "content": "  Final question about Zytel 70G33L  "},
                ],
                "experiment_id": "E4b",
                "top_k": 7,
                "allow_cross_doc_join": True,
                "verify_answer": False,
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["object"] == "chat.completion"
        assert data["id"].startswith("chatcmpl-")
        assert data["model"] == "polymer-kb"
        assert data["choices"][0]["finish_reason"] == "stop"
        content = data["choices"][0]["message"]["content"]
        assert "[Mode C]" in content
        assert "190 MPa" in content
        assert "unverified" in content.lower()
        assert "[doc-tds|blk-1|p.2] Zytel_70G33L.pdf (verified)" in content
        assert "[doc-lit|blk-2|p.5] (unverified)" in content
        assert data["usage"]["prompt_tokens"] > 0
        assert data["usage"]["completion_tokens"] > 0
        assert (
            data["usage"]["total_tokens"]
            == data["usage"]["prompt_tokens"] + data["usage"]["completion_tokens"]
        )

        # Multi-part text content
        mp = client.post(
            "/v1/chat/completions",
            json={
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image_url", "image_url": {"url": "data:image/png;base64,"}},
                            {"type": "text", "text": "PA66 "},
                            {"type": "text", "text": "tensile strength"},
                        ],
                    }
                ]
            },
        )
        assert mp.status_code == 200

    assert svc.calls[0][1]["query"] == "Final question about Zytel 70G33L"
    assert svc.calls[0][1]["experiment_id"] == "E4b"
    assert svc.calls[0][1]["top_k"] == 7
    assert svc.calls[0][1]["allow_cross_doc_join"] is True
    assert svc.calls[0][1]["verify_answer"] is False
    assert svc.calls[1][1]["query"] == "PA66 tensile strength"


def test_openai_compat_streaming_sse_and_abstention_and_validation() -> None:
    long_mechanism = "Glass fiber reinforcement transfers tensile load across the interface. " * 10
    svc = _StubService(
        answer_factory=lambda req: _make_answer(
            req.query,
            mode="B",
            structured_answer_text=None,
            mechanism_answer_text=long_mechanism.strip(),
            warnings=["Single source only."],
        )
    )
    app = create_app(
        svc,  # type: ignore[arg-type]
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        enable_openai_compat=True,
    )
    with TestClient(app) as client:
        with client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "polymer-kb-stream",
                "stream": True,
                "messages": [{"role": "user", "content": "Explain glass fiber reinforcement"}],
            },
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            assert resp.headers["x-accel-buffering"] == "no"
            assert resp.headers["cache-control"] == "no-cache"
            raw = resp.read().decode("utf-8")

        events, saw_done = _parse_sse_events(raw)
        assert saw_done is True
        assert events[0]["object"] == "chat.completion.chunk"
        assert events[0]["model"] == "polymer-kb-stream"
        assert events[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
        assert events[0]["choices"][0]["finish_reason"] is None

        content_chunks = [
            ev["choices"][0]["delta"]["content"]
            for ev in events[1:-1]
        ]
        assert len(content_chunks) >= 3
        reassembled = "".join(content_chunks)
        assert "[Mode B]" in reassembled
        assert "Single source only." in reassembled
        assert long_mechanism.strip() in reassembled

        assert events[-1]["choices"][0]["delta"] == {}
        assert events[-1]["choices"][0]["finish_reason"] == "stop"

        # Invalid / empty / non-user messages -> 422
        assert (
            client.post(
                "/v1/chat/completions",
                json={"messages": [{"role": "system", "content": "only system"}]},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/v1/chat/completions",
                json={"messages": [{"role": "user", "content": "   "}]},
            ).status_code
            == 422
        )
        assert (
            client.post(
                "/v1/chat/completions",
                json={"messages": []},
            ).status_code
            == 422
        )

    # Direct helper checks for abstention & empty user message after earlier user turn
    abstained_md = format_openai_answer_markdown(
        _make_answer(
            "missing",
            mode="A",
            abstained=True,
            abstention_reason="no_verified_facts",
            answer_text="Insufficient verified data.",
            structured_answer_text=None,
            mechanism_answer_text=None,
            citations=[],
        )
    )
    assert "[Mode A] [Abstained: no_verified_facts]" in abstained_md
    assert "Insufficient verified data." in abstained_md

    with pytest.raises(HTTPException) as exc_info:
        extract_user_query(
            [
                OpenAIChatMessage(role="user", content="earlier"),
                OpenAIChatMessage(role="user", content="   "),
            ]
        )
    assert exc_info.value.status_code == 422


def test_openai_compat_auth_scope_and_concurrency_limit() -> None:
    svc = _StubService()
    app = create_app(
        svc,  # type: ignore[arg-type]
        auth_policy=_api_key_policy(),
        enable_mcp_http=False,
        enable_openai_compat=True,
        audit_log_enabled=False,
    )
    with TestClient(app) as client:
        assert client.get("/v1/models").status_code == 401
        assert (
            client.post(
                "/v1/chat/completions",
                json={"messages": [{"role": "user", "content": "q"}]},
            ).status_code
            == 401
        )
        alpha_headers = {"Authorization": "Bearer key-alpha"}
        # Implicit default "public" scope -> 403
        assert (
            client.post(
                "/v1/chat/completions",
                headers=alpha_headers,
                json={"messages": [{"role": "user", "content": "q"}]},
            ).status_code
            == 403
        )
        # Explicit unauthorized scope -> 403
        assert (
            client.post(
                "/v1/chat/completions",
                headers=alpha_headers,
                json={
                    "caller_scope_filter": "public",
                    "messages": [{"role": "user", "content": "q"}],
                },
            ).status_code
            == 403
        )
        assert svc.calls == []

        # Authorized scope -> 200
        ok = client.post(
            "/v1/chat/completions",
            headers=alpha_headers,
            json={
                "caller_scope_filter": "project:alpha",
                "messages": [{"role": "user", "content": "q"}],
            },
        )
        assert ok.status_code == 200
        assert svc.calls[0][1]["caller_scope_filter"] == "project:alpha"

    # Heavy-endpoint concurrency limit (max_concurrent_llm=1) -> 429 on second in-flight request
    entered = threading.Event()
    release = threading.Event()

    def _blocking_answer(req: AnswerRequest) -> AnswerResponse:
        entered.set()
        release.wait(timeout=3.0)
        return _make_answer(req.query)

    limited_app = create_app(
        _StubService(answer_factory=_blocking_answer),  # type: ignore[arg-type]
        auth_policy=_api_key_policy(),
        enable_mcp_http=False,
        enable_openai_compat=True,
        max_concurrent_llm=1,
        llm_queue_timeout_s=0.05,
        audit_log_enabled=False,
    )

    async def _run_concurrent() -> tuple[int, int]:
        transport = httpx.ASGITransport(app=limited_app)
        headers = {"Authorization": "Bearer key-public"}
        payload = {"messages": [{"role": "user", "content": "slow"}]}
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            first_task = asyncio.create_task(
                client.post("/v1/chat/completions", headers=headers, json=payload)
            )
            await asyncio.to_thread(entered.wait, 2.0)
            second = await client.post("/v1/chat/completions", headers=headers, json=payload)
            release.set()
            first = await first_task
            return first.status_code, second.status_code

    first_status, second_status = asyncio.run(_run_concurrent())
    assert first_status == 200
    assert second_status == 429


def test_cli_serve_enable_openai_compat_banner_and_wiring(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured: dict[str, Any] = {}
    settings = SimpleNamespace(
        gateway_auth_mode="none",
        gateway_allow_insecure_public_bind=False,
        gateway_enable_mcp_http=True,
        gateway_enable_openai_compat=False,
        cors_origins_list=(),
        gateway_max_concurrent_llm=4,
        gateway_audit_log_enabled=False,
        gateway_api_keys_json="",
        gateway_api_keys_file=None,
    )
    target = SimpleNamespace(
        profile="v1",
        db_name="polymer_kb",
        collection_name="polymer_knowledge_chunks",
        database_url="postgresql://localhost/polymer_kb",
    )

    def _fake_create_app(
        service: Any = None,
        *,
        ui_profile: str | None = None,
        ui_db_name: str | None = None,
        ui_collection_name: str | None = None,
        auth_policy: Any | None = None,
        enable_mcp_http: bool = True,
        enable_openai_compat: bool = False,
        cors_origins: Any = None,
        max_concurrent_llm: int | None = None,
        audit_log_enabled: bool | None = None,
    ) -> object:
        captured.update(
            {
                "service": service,
                "ui_profile": ui_profile,
                "enable_mcp_http": enable_mcp_http,
                "enable_openai_compat": enable_openai_compat,
                "auth_policy": auth_policy,
            }
        )
        return object()

    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "resolve_profile_target", lambda **_kw: target)
    monkeypatch.setattr(cli, "build_cli_service", lambda *_a, **_kw: (_StubService(), lambda: None))
    monkeypatch.setattr(cli, "create_app", _fake_create_app)
    monkeypatch.setattr(cli.uvicorn, "run", lambda *_a, **_kw: None)

    rc = cli.main(["serve", "--enable-openai-compat", "--host", "127.0.0.1", "--port", "9000"])
    assert rc == 0
    assert captured["enable_openai_compat"] is True
    out = capsys.readouterr().out
    assert "OpenAI Compat: http://127.0.0.1:9000/v1" in out

    # Legacy create_app fake without enable_openai_compat kwarg still stays green
    def _legacy_create_app(
        service: Any = None,
        *,
        ui_profile: str | None = None,
        ui_db_name: str | None = None,
        ui_collection_name: str | None = None,
    ) -> object:
        captured["legacy_profile"] = ui_profile
        return object()

    monkeypatch.setattr(cli, "create_app", _legacy_create_app)
    rc_legacy = cli.main(["serve", "--enable-openai-compat"])
    assert rc_legacy == 0
    assert captured["legacy_profile"] == "v1"


def test_step3_p1_regressions_query_length_offset_nul_and_multipart_space() -> None:
    svc = _StubService()
    app = create_app(
        svc,  # type: ignore[arg-type]
        auth_policy=AuthPolicy(mode="none"),
        enable_mcp_http=False,
        enable_openai_compat=True,
    )
    with TestClient(app) as client:
        # P1-1: >4000-char OpenAI user query returns 422 instead of crashing with 500
        too_long = client.post(
            "/v1/chat/completions",
            json={"messages": [{"role": "user", "content": "A" * 4001}]},
        )
        assert too_long.status_code == 422

        # P2: "model": null falls back cleanly, multipart joins without gluing words
        null_model = client.post(
            "/v1/chat/completions",
            json={
                "model": None,
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "PA66"},
                            {"type": "text", "text": "tensile"},
                        ],
                    }
                ],
            },
        )
        assert null_model.status_code == 200
        assert null_model.json()["model"] == "polymer-kb"
        assert svc.calls[-1][1]["query"] == "PA66 tensile"

        # P1-2: Unbounded offset > 1_000_000 returns 422
        assert client.get("/api/v1/catalog/documents?offset=1000001").status_code == 422
        assert client.get("/api/v1/catalog/grades?offset=99999999999999999999").status_code == 422

        # P1-3: NUL bytes and oversized filter strings return 422
        assert client.get("/api/v1/catalog/documents?q=abc%00def").status_code == 422
        assert client.get("/api/v1/catalog/grades?q=abc%00def").status_code == 422
        assert client.get(f"/api/v1/catalog/documents?q={'x' * 257}").status_code == 422
        assert client.get(f"/api/v1/catalog/grades?manufacturer={'m' * 101}").status_code == 422
        for ep in ("overview", "documents", "grades"):
            assert client.get(f"/api/v1/catalog/{ep}?caller_scope_filter=abc%00def").status_code == 422
            assert client.get(f"/api/v1/catalog/{ep}?caller_scope_filter={'s' * 101}").status_code == 422
