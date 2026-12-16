"""Offline tests for the unified polymer-kb CLI. No live PG, Milvus, or DashScope."""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest

import polymer_kb.cli as cli_mod
from polymer_kb.cli import (
    build_cli_service,
    main,
    resolve_profile_target,
)
from polymer_kb.config import get_settings
from polymer_kb.query.retriever import HybridRetriever

cli_mod._bind_api_classes()
_schema_mod = sys.modules["polymer_kb.api.schemas"]
AnswerCitationPayload = _schema_mod.AnswerCitationPayload
AnswerResponse = cli_mod.AnswerResponse
EvidenceSourceResponse = cli_mod.EvidenceSourceResponse
ReadinessResponse = _schema_mod.ReadinessResponse
RouteDecisionPayload = _schema_mod.RouteDecisionPayload
RoutedQueryResponse = _schema_mod.RoutedQueryResponse
PolymerKBService = cli_mod.PolymerKBService


class _FakeService:
    def __init__(self, answer: AnswerResponse) -> None:
        self.answer = answer
        self.queries: list[Any] = []
        self.evidence_calls: list[tuple[str, str]] = []
        self.status_calls = 0

    def answer_query(self, request: Any) -> AnswerResponse:
        self.queries.append(request)
        return self.answer

    def readiness(self) -> ReadinessResponse:
        self.status_calls += 1
        return ReadinessResponse(
            status="ready",
            postgres_ok=True,
            index_ok=True,
            retrieval_backend="milvus",
            documents_ready=7,
            active_blocks=11,
            searchable_properties=13,
            outbox_pending=4,
        )

    def get_evidence_source(
        self,
        block_id: str,
        *,
        prop_id: str | None = None,
        caller_scope_filter: str = "public",
    ) -> EvidenceSourceResponse:
        self.evidence_calls.append((block_id, caller_scope_filter))
        return EvidenceSourceResponse(
            found=True,
            block_id=block_id,
            doc_id="doc-a",
            file_name="zytel.pdf",
            block_type="text",
            page_no=2,
            section_path="3.1",
            content_text="EVIDENCE-BODY",
            linked_footnote_text="FOOT-NOTE",
            property_audit={"review_status": "searchable"},
        )


def _route(mode: str, *reasons: str) -> RouteDecisionPayload:
    return RouteDecisionPayload(
        mode=mode,  # type: ignore[arg-type]
        triggered_mode_a=mode != "B",
        trigger_reasons=list(reasons),
        has_mechanism_intent=mode == "B",
        routing_enabled=True,
    )


def _answer(mode: str, query: str, *, structured: str | None = None) -> AnswerResponse:
    route = _route(mode, "grade_and_property")
    return AnswerResponse(
        query=query,
        route=route,
        abstained=False,
        answer_text=structured or "ANSWER-TEXT",
        structured_answer_text=structured,
        citations=[
            AnswerCitationPayload(
                doc_id="doc-a",
                block_id="blk-9",
                page_no=2,
                evidence_role="verified_property_card",
                verified=True,
            ),
            AnswerCitationPayload(
                doc_id="doc-b",
                block_id="blk-3",
                page_no=4,
                evidence_role="literature_text",
                verified=False,
            ),
        ],
        warnings=["unit checked"],
        query_response=RoutedQueryResponse(query=query, route=route, abstained=False),
    )


def _patch_builder(monkeypatch: pytest.MonkeyPatch, service: _FakeService) -> dict[str, Any]:
    seen: dict[str, Any] = {"closed": 0}

    def build(target: Any, *, direct: bool = False, enable_verification: bool = True) -> tuple:
        seen["target"] = target
        seen["direct"] = direct
        seen["enable_verification"] = enable_verification
        seen["service"] = service

        def close_all() -> None:
            seen["closed"] += 1

        return service, close_all

    monkeypatch.setattr("polymer_kb.cli.build_cli_service", build)
    return seen


def _credentials_match(url: str, db_name: str) -> bool:
    settings = get_settings()
    head, sep, leaf = url.rpartition("/")
    base_head, base_sep, _leaf = settings.database_url.rpartition("/")
    return bool(sep) and sep == base_sep and leaf == db_name and head == base_head


def test_resolve_profile_target_defaults_and_overrides() -> None:
    settings = get_settings()
    v1 = resolve_profile_target()
    assert v1.profile == "v1"
    assert v1.db_name == settings.pg_database
    assert v1.collection_name == "polymer_knowledge_chunks"
    assert _credentials_match(v1.database_url, settings.pg_database)

    stress = resolve_profile_target(profile="stress100")
    assert stress.profile == "stress100"
    assert stress.db_name == "polymer_kb_stress100"
    assert stress.collection_name == "polymer_knowledge_chunks_stress100"
    assert _credentials_match(stress.database_url, "polymer_kb_stress100")

    custom = resolve_profile_target(
        profile="v1",
        db_name="custom_db",
        collection="custom_chunks",
    )
    assert custom.db_name == "custom_db"
    assert custom.collection_name == "custom_chunks"
    assert custom.profile == "v1"
    assert _credentials_match(custom.database_url, "custom_db")

    with pytest.raises(ValueError, match="unknown profile"):
        resolve_profile_target(profile="nope")


def test_ask_prints_mode_a_answer_and_closes(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    query = "Zytel 70G33L 拉伸强度是多少"
    service = _FakeService(_answer("A", query, structured="拉伸强度为 196 MPa"))
    seen = _patch_builder(monkeypatch, service)

    code = main(["ask", query])
    captured = capsys.readouterr()

    assert code == 0
    assert seen["closed"] == 1
    assert seen["direct"] is False
    assert seen["enable_verification"] is True
    assert service.queries[0].query == query
    assert "Mode A" in captured.out
    assert "拉伸强度为 196 MPa" in captured.out
    assert "Citations (verified/total): 1/2" in captured.out
    assert "[doc-a|blk-9|p.2]" in captured.out
    assert "Warnings: unit checked" in captured.out
    assert "Tip:" not in captured.out


def test_ask_joins_unquoted_query_words(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    service = _FakeService(_answer("A", "Zytel 70G33L 拉伸强度", structured="196 MPa"))
    _patch_builder(monkeypatch, service)

    code = main(["ask", "Zytel", "70G33L", "拉伸强度"])

    assert code == 0
    assert service.queries[0].query == "Zytel 70G33L 拉伸强度"
    capsys.readouterr()


def test_ask_json_stress_direct_and_no_verify(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    query = "为什么退火改变结晶？"
    service = _FakeService(_answer("B", query))
    seen = _patch_builder(monkeypatch, service)

    code = main(["ask", "--json", "--profile", "stress100", "--direct", "--no-verify", query])
    captured = capsys.readouterr()

    assert code == 0
    assert seen["direct"] is True
    assert seen["enable_verification"] is False
    assert seen["target"].profile == "stress100"
    assert seen["target"].db_name == "polymer_kb_stress100"
    assert seen["target"].collection_name == "polymer_knowledge_chunks_stress100"
    payload = json.loads(captured.out)
    parsed = AnswerResponse.model_validate(payload)
    assert parsed.query == query
    assert parsed.route.mode == "B"
    assert seen["closed"] == 1


def test_chat_repl_runs_commands_and_closes_once(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    service = _FakeService(_answer("A", "拉伸强度", structured="ANSWER-TEXT"))
    seen = _patch_builder(monkeypatch, service)
    lines = iter(["/profile", "/status", "拉伸强度", "/evidence blk-1", "/quit"])

    def fake_input(_prompt: str = "") -> str:
        try:
            return next(lines)
        except StopIteration as exc:
            raise EOFError from exc

    monkeypatch.setattr("builtins.input", fake_input)
    code = main(["chat"])
    captured = capsys.readouterr()

    assert code == 0
    assert seen["closed"] == 1
    settings = get_settings()
    assert f"profile=v1 db={settings.pg_database}" in captured.out
    assert "collection=polymer_knowledge_chunks" in captured.out
    assert "status=ready" in captured.out
    assert "postgres_ok=True" in captured.out
    assert "index_ok=True" in captured.out
    assert "outbox_pending=4" in captured.out
    assert "ANSWER-TEXT" in captured.out
    assert "Tip: /evidence <block_id>" in captured.out
    assert "EVIDENCE-BODY" in captured.out
    assert "FOOT-NOTE" in captured.out
    assert service.status_calls == 1
    assert service.evidence_calls == [("blk-1", "public")]
    assert len(service.queries) == 1


def test_serve_passes_ui_profile_and_closes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    service = _FakeService(_answer("A", "unused"))
    seen = _patch_builder(monkeypatch, service)
    created: dict[str, Any] = {}

    def fake_create_app(
        bound_service: Any,
        *,
        ui_profile: str | None = None,
        ui_db_name: str | None = None,
        ui_collection_name: str | None = None,
    ) -> str:
        created["service"] = bound_service
        created["ui_profile"] = ui_profile
        created["ui_db_name"] = ui_db_name
        created["ui_collection_name"] = ui_collection_name
        return "web-app"

    def fake_run(app: Any, host: str = "127.0.0.1", port: int = 8000, **_kwargs: Any) -> None:
        created["app"] = app
        created["host"] = host
        created["port"] = port

    monkeypatch.setattr("polymer_kb.cli.create_app", fake_create_app)
    monkeypatch.setattr("polymer_kb.cli.uvicorn.run", fake_run)

    code = main(["serve", "--profile", "stress100", "--port", "8011"])
    captured = capsys.readouterr()

    assert code == 0
    assert created["service"] is service
    assert created["ui_profile"] == "stress100"
    assert created["ui_db_name"] == "polymer_kb_stress100"
    assert created["ui_collection_name"] == "polymer_knowledge_chunks_stress100"
    assert created["app"] == "web-app"
    assert created["host"] == "127.0.0.1"
    assert created["port"] == 8011
    assert seen["closed"] == 1
    assert "Web UI: http://127.0.0.1:8011/" in captured.out
    assert "Swagger: http://127.0.0.1:8011/docs" in captured.out


def test_serve_closes_when_uvicorn_raises(monkeypatch: pytest.MonkeyPatch, capsys: Any) -> None:
    service = _FakeService(_answer("A", "unused"))
    seen = _patch_builder(monkeypatch, service)

    def fake_create_app(bound_service: Any, **_kwargs: Any) -> str:
        return "web-app"

    def fake_run(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("server stopped")

    monkeypatch.setattr("polymer_kb.cli.create_app", fake_create_app)
    monkeypatch.setattr("polymer_kb.cli.uvicorn.run", fake_run)

    code = main(["serve", "--profile", "stress100", "--port", "8011"])
    captured = capsys.readouterr()

    assert code == 1
    assert seen["closed"] == 1
    assert "server stopped" in captured.err


def test_ask_redacts_secrets_on_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    password = "PW-LEAK-TEST-9f3a"
    api_key = "sk-LEAK-TEST-dash"
    mineru_key = "mk-LEAK-TEST-mineru"

    class _Settings:
        pg_host = "127.0.0.1"
        pg_port = 5432
        pg_database = "polymer_kb"
        pg_user = "polymer"
        pg_password = password
        dashscope_api_key = api_key
        mineru_api_key = mineru_key

    monkeypatch.setattr("polymer_kb.cli.get_settings", lambda: _Settings())

    class _Boom:
        def answer_query(self, _request: Any) -> None:
            raise RuntimeError(
                f"password={password} key={api_key} mineru={mineru_key} "
                f"url=postgresql://polymer:{password}@127.0.0.1:5432/polymer_kb"
            )

    closed = {"n": 0}

    def build(*_args: Any, **_kwargs: Any) -> tuple:
        def close_all() -> None:
            closed["n"] += 1

        return _Boom(), close_all

    monkeypatch.setattr("polymer_kb.cli.build_cli_service", build)
    code = main(["ask", "hello"])
    captured = capsys.readouterr()

    assert code == 1
    assert closed["n"] == 1
    assert "[REDACTED]" in captured.err
    combined = captured.err + captured.out
    assert password not in combined
    assert api_key not in combined
    assert mineru_key not in combined


def test_build_cli_service_reuses_one_direct_client(monkeypatch: pytest.MonkeyPatch) -> None:
    created: dict[str, Any] = {}
    order: list[str] = []

    class FakeClient:
        def __init__(self, cache_dir: Any, *, api_key: str, base_url: str, trust_env: bool = True):
            created["trust_env"] = trust_env
            created["cache_dir"] = cache_dir
            created["base_url"] = base_url
            self.api_key_len = len(api_key)

        def close(self) -> None:
            order.append("client")

        def __repr__(self) -> str:
            return "FakeClient()"

    class FakeStore:
        def __init__(self, uri: str, collection_name: str = "polymer_knowledge_chunks", **_kwargs: Any):
            created["uri"] = uri
            created["collection"] = collection_name

        def close(self) -> None:
            order.append("store")

    class SpyService(PolymerKBService):
        def close(self) -> None:
            order.append("service")
            super().close()

    monkeypatch.setattr("polymer_kb.cli.DashScopeClient", FakeClient)
    monkeypatch.setattr("polymer_kb.cli.MilvusIndexStore", FakeStore)
    monkeypatch.setattr("polymer_kb.cli.PolymerKBService", SpyService)

    target = resolve_profile_target(profile="stress100")
    service, close_all = build_cli_service(target, direct=True, enable_verification=False)
    retriever = service._retriever
    assert isinstance(retriever, HybridRetriever)
    client = retriever._owned_dashscope_client
    assert created["trust_env"] is False
    assert created["collection"] == "polymer_knowledge_chunks_stress100"
    assert client is retriever.embed_fn.__closure__[0].cell_contents  # type: ignore[index, union-attr]
    assert client is retriever.rerank_fn.__closure__[0].cell_contents  # type: ignore[index, union-attr]
    assert client is retriever.llm_parser.__closure__[0].cell_contents  # type: ignore[index, union-attr]
    assert service._enable_answer_verification is False
    same_url = service._database_url == target.database_url == retriever.database_url
    assert same_url is True
    close_all()
    assert order == ["service", "client", "store"]
    close_all()
    assert order == ["service", "client", "store", "service", "client", "store"]
