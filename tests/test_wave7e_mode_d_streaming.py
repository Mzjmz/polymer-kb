"""Wave 7E.2 offline tests: Mode D progressive streaming via SSE."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from types import SimpleNamespace
from typing import Any

from fastapi.testclient import TestClient

from polymer_kb.api.app import create_app
from polymer_kb.api.auth import AuthPolicy, AuthPrincipal
from polymer_kb.api.middleware import _is_post_scope_bearing_path, is_heavy_llm_path
from polymer_kb.api.schemas import LiteratureSearchRequest
from polymer_kb.experiments.advisor import (
    advise_next_experiment,
    dashscope_experiment_advisor,
    dashscope_experiment_stream_advisor,
)
from polymer_kb.experiments.models import (
    DoeRecommendation,
    ExperimentAdviseResult,
    ExternalLiteratureRef,
    FormulationComponentInput,
    ProcessParamInput,
    ProjectAnalysisSnapshot,
    RedlineItem,
    RunPropertySummary,
    RunSummary,
    TargetSpecItem,
)


def _sample_snapshot(
    project_code: str = "pa66_fr_demo",
    *,
    run_count: int = 2,
) -> ProjectAnalysisSnapshot:
    runs: list[RunSummary] = []
    if run_count >= 1:
        runs.append(
            RunSummary(
                run_id="run-1",
                run_code="Run-01",
                overall_status="completed",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix",
                        material_name="PA66",
                        amount_value=70.0,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        component_role="filler",
                        material_name="GF",
                        amount_value=30.0,
                        amount_unit="wt%",
                    ),
                ],
                process_params=[
                    ProcessParamInput(
                        stage="injection",
                        param_name_std="melt_temp_c",
                        raw_value_str="285 °C",
                        si_value=285.0,
                        si_unit="°C",
                    ),
                ],
                properties=[
                    RunPropertySummary(
                        prop_id="prp-1-ts",
                        property_name_std="tensile_strength",
                        si_lower=140.0,
                        si_upper=140.0,
                        si_unit="MPa",
                    ),
                    RunPropertySummary(
                        prop_id="prp-1-ni",
                        property_name_std="notched_impact_kj_m2",
                        si_lower=10.5,
                        si_upper=10.5,
                        si_unit="kJ/m²",
                    ),
                ],
            )
        )
    if run_count >= 2:
        runs.append(
            RunSummary(
                run_id="run-2",
                run_code="Run-02",
                parent_run_code="Run-01",
                overall_status="partial",
                formulation=[
                    FormulationComponentInput(
                        component_role="matrix",
                        material_name="PA66",
                        amount_value=62.0,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        component_role="filler",
                        material_name="GF",
                        amount_value=26.0,
                        amount_unit="wt%",
                    ),
                    FormulationComponentInput(
                        component_role="flame_retardant",
                        material_name="MCA",
                        amount_value=12.0,
                        amount_unit="wt%",
                    ),
                ],
                process_params=[
                    ProcessParamInput(
                        stage="injection",
                        param_name_std="melt_temp_c",
                        raw_value_str="290 °C",
                        si_value=290.0,
                        si_unit="°C",
                    ),
                ],
                properties=[
                    RunPropertySummary(
                        prop_id="prp-2-ts",
                        property_name_std="tensile_strength",
                        si_lower=132.0,
                        si_upper=132.0,
                        si_unit="MPa",
                    ),
                    RunPropertySummary(
                        prop_id="prp-2-ni",
                        property_name_std="notched_impact_kj_m2",
                        si_lower=8.2,
                        si_upper=8.2,
                        si_unit="kJ/m²",
                    ),
                ],
            )
        )
    return ProjectAnalysisSnapshot(
        project_id="prj-1",
        project_code=project_code,
        scope_tag=f"project:{project_code}",
        title="PA66 阻燃增强Demo",
        polymer_family="PA66",
        status="active",
        target_spec=[
            TargetSpecItem(
                property_name_std="tensile_strength",
                op=">=",
                target_value=145.0,
                unit="MPa",
            ),
            TargetSpecItem(
                property_name_std="notched_impact_kj_m2",
                op=">=",
                target_value=12.0,
                unit="kJ/m²",
            ),
        ],
        constraints={"max_melt_temp_c": 295.0},
        run_count=run_count,
        runs=runs,
        redlines=[
            RedlineItem(
                run_code="Run-02",
                severity="blocker",
                failure_category="thermal_degradation",
                summary_text="熔体温度过高导致降解",
                formulation_hint="MCA 12 wt%",
                process_hint="melt_temp_c=310 °C",
            )
        ],
    )


def _parse_sse_frames(raw_text: str) -> list[tuple[str, Any]]:
    frames: list[tuple[str, Any]] = []
    for block in raw_text.split("\n\n"):
        lines = [line for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        if all(line.startswith(":") for line in lines):
            frames.append(("comment", "\n".join(lines)))
            continue
        event_name = ""
        data_lines: list[str] = []
        for line in lines:
            if line.startswith("event:"):
                event_name = line.partition(":")[2].strip()
            elif line.startswith("data:"):
                data_lines.append(line.partition(":")[2].strip())
        if event_name:
            raw_data = "\n".join(data_lines)
            frames.append((event_name, json.loads(raw_data) if raw_data else None))
    return frames


def _make_auth_policy() -> AuthPolicy:
    return AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-proj-only": AuthPrincipal(
                caller_id="proj_only",
                role="reader",
                allowed_scopes=frozenset({"project:pa66_fr_demo"}),
                authenticated=True,
            ),
            "key-proj-and-pub": AuthPrincipal(
                caller_id="proj_pub",
                role="reader",
                allowed_scopes=frozenset({"public", "project:pa66_fr_demo"}),
                authenticated=True,
            ),
            "key-other": AuthPrincipal(
                caller_id="other_caller",
                role="reader",
                allowed_scopes=frozenset({"public", "project:other_proj"}),
                authenticated=True,
            ),
        },
    )


class _FakeAdviseService:
    def __init__(
        self,
        *,
        snapshots: dict[tuple[str, str], ProjectAnalysisSnapshot] | None = None,
        lit_items: list[Any] | None = None,
        advisor_fn: Callable[..., str] | None = None,
        synthesize_fn: Callable[..., str] | None = None,
        answer_client: Any = None,
        closed: bool = False,
    ) -> None:
        self._snapshots = snapshots or {}
        self._lit_items = lit_items if lit_items is not None else []
        self._experiment_advisor_fn = advisor_fn
        self._synthesize_fn = synthesize_fn
        self._answer_client_obj = answer_client
        self._closed = closed
        self.lit_calls: list[LiteratureSearchRequest] = []
        self.get_client_calls = 0

    def get_project_snapshot(
        self,
        project_code: str,
        *,
        caller_scope_filter: str = "public",
    ) -> ProjectAnalysisSnapshot | None:
        return self._snapshots.get((project_code, caller_scope_filter))

    def search_literature_evidence(self, request: LiteratureSearchRequest) -> Any:
        self.lit_calls.append(request)
        return SimpleNamespace(results=self._lit_items)

    def _lookup_doc_file_names(
        self,
        doc_ids: list[str],
        *,
        caller_scope_filter: str = "public",
    ) -> dict[str, str]:
        return {doc_id: f"{doc_id}.pdf" for doc_id in doc_ids}

    def _get_answer_client(self) -> Any:
        self.get_client_calls += 1
        if self._answer_client_obj is None:
            raise RuntimeError("DashScope client should not be opened in this test")
        return self._answer_client_obj

    def close(self) -> None:
        self._closed = True


def test_advisor_streaming_callback_order_tokens_and_guardrails() -> None:
    snap = _sample_snapshot()
    events: list[str] = []
    captured_doe: list[DoeRecommendation] = []
    captured_refs: list[list[ExternalLiteratureRef]] = []
    captured_tokens: list[str] = []

    def _on_snapshot(s: ProjectAnalysisSnapshot, doe: DoeRecommendation) -> None:
        assert s.project_code == "pa66_fr_demo"
        events.append("snapshot")
        captured_doe.append(doe)
        raise RuntimeError("callback boom should be swallowed")

    def _lit_search(_q: str) -> list[ExternalLiteratureRef]:
        events.append("lit_search")
        return [
            ExternalLiteratureRef(
                doc_id="doc_pub_1",
                block_id="blk_1",
                page_no=3,
                file_name="paper.pdf",
                excerpt="Toughening PA66 improves notched impact.",
            )
        ]

    def _on_literature(refs: list[ExternalLiteratureRef]) -> None:
        events.append("literature")
        captured_refs.append(refs)
        raise RuntimeError("callback boom should be swallowed")

    def _stream_synth(
        _sys: str,
        _user: str,
        *,
        on_token: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        assert cancel_event is not None
        events.append("synth_start")
        parts = [
            "## 3. 下一轮对照实验建议方案\n",
            "- 方案 A: PA66 60 wt% + GF 20 wt% + MCA 10 wt% (合计 90 wt%)\n",
            "- 熔体温度设为 305 °C [课题内推]\n",
        ]
        for part in parts:
            events.append("token")
            if on_token is not None:
                on_token(part)
        return "".join(parts)

    result = advise_next_experiment(
        snap,
        "如何提升缺口冲击并维持拉伸强度？",
        literature_search_fn=_lit_search,
        synthesize_fn=_stream_synth,
        on_snapshot=_on_snapshot,
        on_literature=_on_literature,
        on_token=captured_tokens.append,
        cancel_event=threading.Event(),
    )

    assert events[:4] == ["snapshot", "lit_search", "literature", "synth_start"]
    assert len(captured_doe) == 1
    assert captured_doe[0].method
    assert len(captured_refs) == 1 and captured_refs[0][0].doc_id == "doc_pub_1"
    assert len(captured_tokens) == 1
    assert captured_tokens[0].startswith("[GUARDRAIL BLOCKED]")
    assert captured_tokens[0] == result.proposal_text
    assert "## 3. 下一轮对照实验建议方案" not in captured_tokens[0]
    assert "熔体温度设为 305 °C" not in captured_tokens[0]
    assert result.blocked_by_guardrail is True
    assert result.proposal_text.startswith("[GUARDRAIL BLOCKED]")
    assert result.doe_recommendation is not None
    assert not result.abstained
    # Guardrails ran (wt% sum != 100, temp > 295 °C, and redline overlap all triggered)
    warning_codes = {w.code for w in result.guardrail_warnings}
    assert "formulation_wt_sum_violation" in warning_codes
    assert "constraint_temp_exceeded" in warning_codes
    assert "redline_overlap_warning" in warning_codes


def test_advisor_legacy_2arg_synth_and_cancel_event() -> None:
    snap = _sample_snapshot()
    tokens: list[str] = []

    def _legacy_synth(_sys: str, _user: str) -> str:
        return "legacy proposal [课题内推]"

    res = advise_next_experiment(
        snap,
        "next run?",
        synthesize_fn=_legacy_synth,
        on_token=tokens.append,
    )
    assert res.proposal_text == "legacy proposal [课题内推]"
    assert tokens == ["legacy proposal [课题内推]"]

    # None synthesize_fn emits brief once
    brief_tokens: list[str] = []
    res_brief = advise_next_experiment(
        snap,
        "next run?",
        on_token=brief_tokens.append,
    )
    assert brief_tokens == [res_brief.proposal_text]

    # Pre-cancelled event aborts before literature search
    cancel = threading.Event()
    lit_called = False

    def _on_snap(_s: ProjectAnalysisSnapshot, _d: DoeRecommendation) -> None:
        cancel.set()

    def _lit(_q: str) -> list[ExternalLiteratureRef]:
        nonlocal lit_called
        lit_called = True
        return []

    res_cancelled = advise_next_experiment(
        snap,
        "next run?",
        literature_search_fn=_lit,
        on_snapshot=_on_snap,
        cancel_event=cancel,
    )
    assert res_cancelled.abstained is True
    assert res_cancelled.abstention_reason == "cancelled"
    assert lit_called is False


def test_dashscope_experiment_stream_advisor_hash_parity_and_fallback() -> None:
    recorded_extract: list[dict[str, Any]] = []
    recorded_stream: list[dict[str, Any]] = []

    class _ExtractOnlyClient:
        def extract_structured(
            self,
            content_hash: str,
            messages: Any,
            model_id: str,
            prompt_version: str,
            schema_version: str,
            **kwargs: Any,
        ) -> Any:
            recorded_extract.append(
                {
                    "content_hash": content_hash,
                    "model_id": model_id,
                    "prompt_version": prompt_version,
                    "schema_version": schema_version,
                    "kwargs": kwargs,
                }
            )
            return SimpleNamespace(content="fallback text")

    class _StreamClient:
        def stream_chat(
            self,
            content_hash: str,
            messages: Any,
            model_id: str,
            prompt_version: str,
            schema_version: str,
            **kwargs: Any,
        ) -> Any:
            recorded_stream.append(
                {
                    "content_hash": content_hash,
                    "model_id": model_id,
                    "prompt_version": prompt_version,
                    "schema_version": schema_version,
                    "kwargs": kwargs,
                }
            )
            cb = kwargs.get("on_token")
            if cb is not None:
                cb("chunk-1")
                cb("chunk-2")
            return SimpleNamespace(content="chunk-1chunk-2")

    extract_client = _ExtractOnlyClient()
    non_stream = dashscope_experiment_advisor(extract_client)
    assert non_stream("sys", "usr") == "fallback text"

    stream_fallback = dashscope_experiment_stream_advisor(extract_client)
    fb_tokens: list[str] = []
    assert stream_fallback("sys", "usr", on_token=fb_tokens.append) == "fallback text"
    assert fb_tokens == ["fallback text"]

    expected_hash = hashlib.sha256(
        json.dumps(["sys", "usr"], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert recorded_extract[0]["content_hash"] == expected_hash
    assert recorded_extract[1]["content_hash"] == expected_hash

    stream_client = _StreamClient()
    stream_fn = dashscope_experiment_stream_advisor(stream_client)
    st_tokens: list[str] = []
    assert stream_fn("sys", "usr", on_token=st_tokens.append) == "chunk-1chunk-2"
    assert st_tokens == ["chunk-1", "chunk-2"]
    assert recorded_stream[0]["content_hash"] == expected_hash


def test_middleware_classification_and_openapi_15_paths() -> None:
    assert is_heavy_llm_path("/api/v1/projects/pa66_fr_demo/advise/stream", "POST") is True
    assert is_heavy_llm_path("/api/v1/projects/pa66_fr_demo/advise/stream", "GET") is False
    assert _is_post_scope_bearing_path("/api/v1/projects/pa66_fr_demo/advise/stream") is False

    app = create_app(
        service=_FakeAdviseService(),
        enable_mcp_http=False,
        auth_policy=_make_auth_policy(),
    )
    paths = set(app.openapi()["paths"])
    assert len(paths) == 15
    assert "/api/v1/projects/{project_code}/advise/stream" not in paths


def test_advise_stream_auth_401_403_404_422_and_project_only_key() -> None:
    snap = _sample_snapshot()
    service = _FakeAdviseService(
        snapshots={("pa66_fr_demo", "project:pa66_fr_demo"): snap},
        advisor_fn=lambda _s, _u: "project-only ok [课题内推]",
    )
    app = create_app(
        service=service,
        enable_mcp_http=False,
        auth_policy=_make_auth_policy(),
    )
    with TestClient(app) as client:
        # 401 unauthenticated
        r401 = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            json={"query": "next?"},
        )
        assert r401.status_code == 401
        assert r401.json()["error"]["code"] == "UNAUTHORIZED"

        # 403 cross-scope
        r403 = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            headers={"X-API-Key": "key-other"},
            json={"query": "next?"},
        )
        assert r403.status_code == 403
        assert r403.json()["error"]["code"] == "FORBIDDEN_SCOPE"

        # 422 invalid project code
        r422 = client.post(
            "/api/v1/projects/BAD!CODE/advise/stream",
            headers={"X-API-Key": "key-proj-only"},
            json={"query": "next?"},
        )
        assert r422.status_code == 422
        assert r422.json()["error"]["code"] == "INVALID_PROJECT_CODE"

        # 404 missing project
        r404 = client.post(
            "/api/v1/projects/missing_proj/advise/stream",
            headers={"X-API-Key": "key-proj-only"},
            json={"query": "next?"},
        )
        # Missing project that is also outside key-proj-only's scope returns 403 first
        assert r404.status_code == 403

        # 404 with authorized scope when snapshot doesn't exist
        auth_missing = AuthPolicy(
            mode="api_key",
            principals_by_key={
                "key-missing": AuthPrincipal(
                    caller_id="missing_ok",
                    role="reader",
                    allowed_scopes=frozenset({"project:missing_proj"}),
                    authenticated=True,
                ),
            },
        )
        app_missing = create_app(
            service=service,
            enable_mcp_http=False,
            auth_policy=auth_missing,
        )
        with TestClient(app_missing) as missing_client:
            rm = missing_client.post(
                "/api/v1/projects/missing_proj/advise/stream",
                headers={"X-API-Key": "key-missing"},
                json={"query": "next?"},
            )
            assert rm.status_code == 404
            assert rm.json()["detail"] == "not_found_or_out_of_scope"

        # 200 OK for project-only key (NO public scope!)
        r200 = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            headers={"X-API-Key": "key-proj-only"},
            json={"query": "next?", "include_literature": False},
        )
        assert r200.status_code == 200
        assert r200.headers["content-type"].startswith("text/event-stream")
        frames = _parse_sse_frames(r200.text)
        assert frames[-1][0] == "done"
        assert frames[-1][1]["proposal_text"] == "project-only ok [课题内推]"


def test_advise_stream_event_order_payloads_and_guardrails() -> None:
    snap = _sample_snapshot()
    lit_items = [
        SimpleNamespace(
            doc_id="doc_pub_1",
            block_id="blk_42",
            chunk_id="chk_42",
            page_no=5,
            body_text="PA66 toughening with maleic anhydride grafted POE improves impact.",
        )
    ]

    def _advisor(
        _sys: str,
        _user: str,
        *,
        on_token: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        deltas = [
            "## 3. 下一轮对照实验建议方案\n",
            "- 方案 A: PA66 60 wt% + GF 20 wt% (合计 80 wt%)\n",
            "- [外部文献|doc_pub_1|blk_42|p.5]\n",
        ]
        for delta in deltas:
            if on_token is not None:
                on_token(delta)
        return "".join(deltas)

    service = _FakeAdviseService(
        snapshots={("pa66_fr_demo", "project:pa66_fr_demo"): snap},
        lit_items=lit_items,
        advisor_fn=_advisor,
    )
    app = create_app(
        service=service,
        enable_mcp_http=False,
        auth_policy=_make_auth_policy(),
    )

    with (
        TestClient(app) as client,
        client.stream(
            "POST",
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            headers={"X-API-Key": "key-proj-and-pub"},
            json={"query": "如何提升缺口冲击？", "include_literature": True, "top_k": 3},
        ) as resp,
    ):
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert resp.headers.get("cache-control") == "no-cache"
        assert resp.headers.get("x-accel-buffering") == "no"
        raw = resp.read().decode("utf-8")

    frames = _parse_sse_frames(raw)
    names = [name for name, _ in frames]
    assert names == [
        "stage",
        "snapshot",
        "literature",
        "stage",
        "token",
        "proposal_revised",
        "done",
    ]
    assert frames[0][1]["stage"] == "snapshot"
    snapshot_payload = frames[1][1]
    assert snapshot_payload["snapshot"]["project_code"] == "pa66_fr_demo"
    DoeRecommendation.model_validate(snapshot_payload["doe_recommendation"])

    lit_payload = frames[2][1]
    assert len(lit_payload["literature_refs"]) == 1
    assert lit_payload["literature_refs"][0]["doc_id"] == "doc_pub_1"
    assert lit_payload["literature_refs"][0]["file_name"] == "doc_pub_1.pdf"

    assert frames[3][1]["stage"] == "synthesizing"
    token_delta = str(frames[4][1]["delta"])
    assert token_delta.startswith("[GUARDRAIL BLOCKED]")
    assert "## 3. 下一轮对照实验建议方案" not in token_delta
    revised_payload = frames[-2][1]
    assert token_delta == revised_payload["proposal_text"]
    done_result = ExperimentAdviseResult.model_validate(frames[-1][1])
    assert revised_payload["blocked_by_guardrail"] is True
    assert revised_payload["proposal_text"].startswith("[GUARDRAIL BLOCKED]")
    assert done_result.blocked_by_guardrail is True
    assert done_result.proposal_text == revised_payload["proposal_text"]
    assert done_result.doe_recommendation is not None
    assert len(done_result.guardrail_warnings) >= 1


def test_advise_stream_offline_stub_safety_and_error_redaction() -> None:
    snap = _sample_snapshot()

    # When only _synthesize_fn is set, do NOT open DashScope client.
    offline_service = _FakeAdviseService(
        snapshots={("pa66_fr_demo", "project:pa66_fr_demo"): snap},
        synthesize_fn=lambda q, p: "stub",
    )
    app_offline = create_app(service=offline_service, enable_mcp_http=False)
    with TestClient(app_offline) as client:
        resp = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            json={
                "query": "next?",
                "caller_scope_filter": "project:pa66_fr_demo",
                "include_literature": False,
            },
        )
        assert resp.status_code == 200
        assert offline_service.get_client_calls == 0

    # When neither advisor_fn nor synthesize_fn is set, _get_answer_client() powers streaming.
    class _FakeStreamClient:
        def stream_chat(
            self,
            _h: str,
            _m: Any,
            _model: str,
            _pv: str,
            _sv: str,
            **kwargs: Any,
        ) -> Any:
            cb = kwargs.get("on_token")
            if cb is not None:
                cb("via-client-")
                cb("stream")
            return SimpleNamespace(content="via-client-stream")

    client_service = _FakeAdviseService(
        snapshots={("pa66_fr_demo", "project:pa66_fr_demo"): snap},
        answer_client=_FakeStreamClient(),
    )
    app_client = create_app(service=client_service, enable_mcp_http=False)
    with TestClient(app_client) as client:
        resp = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            json={
                "query": "next?",
                "caller_scope_filter": "project:pa66_fr_demo",
                "include_literature": False,
            },
        )
        assert resp.status_code == 200
        assert client_service.get_client_calls == 1
        frames = _parse_sse_frames(resp.text)
        assert frames[-1][0] == "done"
        assert frames[-1][1]["proposal_text"] == "via-client-stream"
        deltas = [data["delta"] for name, data in frames if name == "token"]
        assert deltas == ["via-client-stream"]

    # When worker raises, emit sanitized error frame with no leaked secret.
    def _boom(_sys: str, _user: str) -> str:
        raise RuntimeError("boom sk-secret-token-123456")

    err_service = _FakeAdviseService(
        snapshots={("pa66_fr_demo", "project:pa66_fr_demo"): snap},
        advisor_fn=_boom,
    )
    app_err = create_app(service=err_service, enable_mcp_http=False)
    with TestClient(app_err) as client:
        resp = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            json={
                "query": "next?",
                "caller_scope_filter": "project:pa66_fr_demo",
                "include_literature": False,
            },
        )
        assert resp.status_code == 200
        frames = _parse_sse_frames(resp.text)
        assert frames[-1][0] == "error"
        assert frames[-1][1] == {"code": "INTERNAL_ERROR", "message": "Internal server error."}
        assert "sk-secret-token-123456" not in resp.text


def test_advise_stream_semaphore_slot_released_on_complete_and_abort() -> None:
    snap = _sample_snapshot()
    worker_started = threading.Event()
    allow_finish = threading.Event()
    cancel_seen = threading.Event()
    call_count = 0

    def _blocking_advisor(
        _sys: str,
        _user: str,
        *,
        on_token: Callable[[str], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        nonlocal call_count
        call_count += 1
        worker_started.set()
        if call_count == 1:
            if on_token is not None:
                on_token("first-")
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if cancel_event is not None and cancel_event.is_set():
                    cancel_seen.set()
                    return "first-aborted"
                if allow_finish.is_set():
                    break
                time.sleep(0.01)
            return "first-done"
        if on_token is not None:
            on_token("second-ok")
        return "second-ok"

    service = _FakeAdviseService(
        snapshots={("pa66_fr_demo", "project:pa66_fr_demo"): snap},
        advisor_fn=_blocking_advisor,
    )
    app = create_app(
        service=service,
        enable_mcp_http=False,
        max_concurrent_llm=1,
    )

    with TestClient(app) as client:
        # 1) Abort stream early and verify slot is released for the next request.
        with client.stream(
            "POST",
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            json={
                "query": "first",
                "caller_scope_filter": "project:pa66_fr_demo",
                "include_literature": False,
            },
        ) as resp:
            assert resp.status_code == 200
            for line in resp.iter_lines():
                if line.startswith(("event: snapshot", "event: literature")):
                    break
            assert worker_started.wait(timeout=2.0)
            # Closing context aborts the stream while Pass-1 is still gated/buffered.
            with suppress(Exception):
                resp.close()

        assert cancel_seen.wait(timeout=2.0)

        # Wait briefly for worker finally block to release semaphore slot.
        next_ok = False
        for _ in range(40):
            r2 = client.post(
                "/api/v1/projects/pa66_fr_demo/advise/stream",
                json={
                    "query": "second",
                    "caller_scope_filter": "project:pa66_fr_demo",
                    "include_literature": False,
                },
            )
            if r2.status_code == 200:
                frames = _parse_sse_frames(r2.text)
                assert frames[-1][0] == "done"
                assert frames[-1][1]["proposal_text"] == "second-ok"
                next_ok = True
                break
            time.sleep(0.02)
        assert next_ok is True

        # 2) After normal completion, third request also succeeds with max_concurrent_llm=1.
        r3 = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            json={
                "query": "third",
                "caller_scope_filter": "project:pa66_fr_demo",
                "include_literature": False,
            },
        )
        assert r3.status_code == 200
        assert _parse_sse_frames(r3.text)[-1][0] == "done"


def test_advise_stream_scope_parity_and_public_literature_authorization() -> None:
    snap = _sample_snapshot()
    lit_items = [
        SimpleNamespace(
            doc_id="doc_pub_secret",
            block_id="blk_pub_1",
            chunk_id="chk_pub_1",
            page_no=2,
            body_text="Public literature excerpt that must not leak to project-only keys.",
        )
    ]

    # 1) mode="none": mismatched caller_scope_filter ("project:other_proj" or "public") -> 404
    none_service = _FakeAdviseService(
        snapshots={("pa66_fr_demo", "project:pa66_fr_demo"): snap},
        lit_items=lit_items,
        advisor_fn=lambda _s, _u: "ok [课题内推]",
    )
    app_none = create_app(service=none_service, enable_mcp_http=False)
    with TestClient(app_none) as client:
        r_other = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            json={"query": "next?", "caller_scope_filter": "project:other_proj"},
        )
        assert r_other.status_code == 404
        assert r_other.json()["detail"] == "not_found_or_out_of_scope"

        r_pub_default = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            json={"query": "next?"},
        )
        assert r_pub_default.status_code == 404
        assert r_pub_default.json()["detail"] == "not_found_or_out_of_scope"
        assert none_service.lit_calls == []

        r_exact = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            json={
                "query": "next?",
                "caller_scope_filter": "project:pa66_fr_demo",
                "include_literature": True,
            },
        )
        assert r_exact.status_code == 200
        exact_frames = _parse_sse_frames(r_exact.text)
        lit_event = next(data for name, data in exact_frames if name == "literature")
        assert len(lit_event["literature_refs"]) == 1
        assert len(none_service.lit_calls) == 1

    # 2) mode="api_key": project-only key skips public literature; dual-scope key gets it
    #    and mismatched explicit project:* scope returns 404 even when authorized for both.
    auth = AuthPolicy(
        mode="api_key",
        principals_by_key={
            "key-proj-only": AuthPrincipal(
                caller_id="proj_only",
                role="reader",
                allowed_scopes=frozenset({"project:pa66_fr_demo"}),
                authenticated=True,
            ),
            "key-proj-and-pub": AuthPrincipal(
                caller_id="proj_pub",
                role="reader",
                allowed_scopes=frozenset({"public", "project:pa66_fr_demo"}),
                authenticated=True,
            ),
            "key-dual-proj": AuthPrincipal(
                caller_id="dual_proj",
                role="reader",
                allowed_scopes=frozenset(
                    {"public", "project:pa66_fr_demo", "project:other_proj"}
                ),
                authenticated=True,
            ),
        },
    )
    api_service = _FakeAdviseService(
        snapshots={("pa66_fr_demo", "project:pa66_fr_demo"): snap},
        lit_items=lit_items,
        advisor_fn=lambda _s, _u: "ok [课题内推]",
    )
    app_api = create_app(service=api_service, enable_mcp_http=False, auth_policy=auth)
    with TestClient(app_api) as client:
        # Project-only key with include_literature=True -> 200, NO public literature leak
        r_proj_only = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            headers={"X-API-Key": "key-proj-only"},
            json={"query": "next?", "include_literature": True},
        )
        assert r_proj_only.status_code == 200
        proj_frames = _parse_sse_frames(r_proj_only.text)
        proj_lit = next(data for name, data in proj_frames if name == "literature")
        assert proj_lit["literature_refs"] == []
        assert proj_frames[-1][0] == "done"
        assert proj_frames[-1][1]["literature_refs"] == []
        assert api_service.lit_calls == []

        # Key with both public + project scope -> receives public literature refs
        r_pub = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            headers={"X-API-Key": "key-proj-and-pub"},
            json={"query": "next?", "include_literature": True},
        )
        assert r_pub.status_code == 200
        pub_frames = _parse_sse_frames(r_pub.text)
        pub_lit = next(data for name, data in pub_frames if name == "literature")
        assert len(pub_lit["literature_refs"]) == 1
        assert pub_lit["literature_refs"][0]["doc_id"] == "doc_pub_secret"
        assert len(api_service.lit_calls) == 1

        # Dual-scope key passing mismatched caller_scope_filter="project:other_proj" -> 404
        r_mismatch = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            headers={"X-API-Key": "key-dual-proj"},
            json={
                "query": "next?",
                "caller_scope_filter": "project:other_proj",
                "include_literature": True,
            },
        )
        assert r_mismatch.status_code == 404
        assert r_mismatch.json()["detail"] == "not_found_or_out_of_scope"
        assert len(api_service.lit_calls) == 1

        # Dual-scope key passing empty caller_scope_filter -> rejected by middleware (403)
        r_empty = client.post(
            "/api/v1/projects/pa66_fr_demo/advise/stream",
            headers={"X-API-Key": "key-dual-proj"},
            json={
                "query": "next?",
                "caller_scope_filter": "   ",
                "include_literature": True,
            },
        )
        assert r_empty.status_code == 403
        assert len(api_service.lit_calls) == 1
