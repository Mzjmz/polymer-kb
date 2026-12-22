"""FastAPI transport over ``PolymerKBService``.

``create_app()`` and the module-level ``app`` do not open PostgreSQL or
Milvus. The default service builds a retriever on the first retrieval call.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Response
from fastapi.responses import HTMLResponse, JSONResponse

from polymer_kb.api.schemas import (
    AnswerRequest,
    AnswerResponse,
    DocumentRevisionsResponse,
    EvidenceSourceResponse,
    ExperimentAdviseRequest,
    ExperimentAdviseResult,
    HealthResponse,
    LiteratureSearchRequest,
    LiteratureSearchResponse,
    ProjectAnalysisSnapshot,
    ProjectListResponse,
    ReadinessResponse,
    ResolveEntityResponse,
    RoutedQueryRequest,
    RoutedQueryResponse,
)
from polymer_kb.api.service import PolymerKBService
from polymer_kb.api.ui import render_web_ui_html
from polymer_kb.query.models import GatedQueryResult, MultiPropertyFilterQuery


def _ui_database_name() -> str:
    """Display label only. ``get_settings`` does not open PostgreSQL or Milvus."""

    from polymer_kb.config import get_settings

    return get_settings().pg_database


def create_app(
    service: PolymerKBService | None = None,
    *,
    ui_profile: str | None = None,
    ui_db_name: str | None = None,
    ui_collection_name: str | None = None,
) -> FastAPI:
    """Build the REST app. Pass ``service`` to inject fakes or a live stack.

    A service created here is closed on shutdown. An injected service is not.
    UI labels are display-only and do not open PostgreSQL or Milvus.
    """

    owns_service = service is None
    resolved = service if service is not None else PolymerKBService()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        yield
        if owns_service:
            resolved.close()

    app = FastAPI(title="polymer-kb", version="0.1.0", lifespan=lifespan)
    app.state.service = resolved

    @app.middleware("http")
    async def _security_headers(request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    @app.get("/healthz", response_model=HealthResponse)
    def healthz() -> HealthResponse:
        return resolved.health()

    @app.get("/readyz", response_model=ReadinessResponse)
    def readyz(response: Response) -> ReadinessResponse:
        body = resolved.readiness()
        if body.status != "ready":
            response.status_code = 503
        return body

    @app.get("/api/v1/entities/resolve", response_model=ResolveEntityResponse)
    def resolve_entity(
        query: str,
        polymer_family: str | None = None,
        manufacturer: str | None = None,
        limit: int = Query(default=10, ge=1, le=100),
    ) -> ResolveEntityResponse:
        return resolved.resolve_material_entity(
            query,
            polymer_family=polymer_family,
            manufacturer=manufacturer,
            limit=limit,
        )

    @app.post("/api/v1/query/properties", response_model=GatedQueryResult)
    def query_properties(body: MultiPropertyFilterQuery) -> GatedQueryResult:
        return resolved.query_structured_properties(body)

    @app.post("/api/v1/query", response_model=RoutedQueryResponse)
    def routed_query(body: RoutedQueryRequest) -> RoutedQueryResponse:
        return resolved.routed_query(body)

    @app.post("/api/v1/answer", response_model=AnswerResponse)
    def answer(body: AnswerRequest) -> AnswerResponse:
        return resolved.answer_query(body)

    @app.post("/api/v1/search/literature", response_model=LiteratureSearchResponse)
    def search_literature(body: LiteratureSearchRequest) -> LiteratureSearchResponse:
        return resolved.search_literature_evidence(body)

    @app.get("/api/v1/evidence/{block_id}", response_model=EvidenceSourceResponse)
    def evidence_source(
        block_id: str,
        prop_id: str | None = None,
        caller_scope_filter: str = "public",
    ) -> EvidenceSourceResponse | JSONResponse:
        found = resolved.get_evidence_source(
            block_id,
            prop_id=prop_id,
            caller_scope_filter=caller_scope_filter,
        )
        if not found.found:
            return JSONResponse(status_code=404, content=found.model_dump(mode="json"))
        return found

    @app.get(
        "/api/v1/documents/{doc_id}/revisions",
        response_model=DocumentRevisionsResponse,
    )
    def document_revisions(
        doc_id: str,
        caller_scope_filter: str = "public",
    ) -> DocumentRevisionsResponse | JSONResponse:
        found = resolved.get_document_revisions(
            doc_id,
            caller_scope_filter=caller_scope_filter,
        )
        if found is None:
            return JSONResponse(
                status_code=404,
                content={"detail": "not_found_or_out_of_scope"},
            )
        return found

    @app.get("/api/v1/projects", response_model=ProjectListResponse)
    def list_projects(caller_scope_filter: str = "public") -> ProjectListResponse:
        return resolved.list_projects(caller_scope_filter=caller_scope_filter)

    @app.get(
        "/api/v1/projects/{project_code}/snapshot",
        response_model=ProjectAnalysisSnapshot,
    )
    def project_snapshot(
        project_code: str,
        caller_scope_filter: str = "public",
    ) -> ProjectAnalysisSnapshot | JSONResponse:
        found = resolved.get_project_snapshot(
            project_code,
            caller_scope_filter=caller_scope_filter,
        )
        if found is None:
            return JSONResponse(
                status_code=404,
                content={"detail": "not_found_or_out_of_scope"},
            )
        return found

    @app.post(
        "/api/v1/projects/{project_code}/advise",
        response_model=ExperimentAdviseResult,
    )
    def project_advise(
        project_code: str,
        body: ExperimentAdviseRequest,
    ) -> ExperimentAdviseResult | JSONResponse:
        found = resolved.advise_next_experiment(project_code, body)
        if found is None:
            return JSONResponse(
                status_code=404,
                content={"detail": "not_found_or_out_of_scope"},
            )
        return found

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def web_console() -> HTMLResponse:
        """Browser Q&A console. Labels are display-only and open no database."""

        return HTMLResponse(
            render_web_ui_html(
                active_profile=ui_profile or "v1",
                db_name=ui_db_name or _ui_database_name(),
                collection_name=ui_collection_name or "polymer_knowledge_chunks",
                default_verify_answer=resolved.default_verify_answer,
            )
        )

    return app


app = create_app()


__all__ = ["app", "create_app"]
