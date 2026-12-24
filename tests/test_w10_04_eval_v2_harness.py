"""Offline tests for W10-04: stress100 fixes, V2 156-question dataset, & eval_v2_suite."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Self
from unittest.mock import MagicMock, patch

import pytest
from eval import eval_v2_suite, stress100

ROOT = Path(__file__).resolve().parents[1]
DATASET_PATH = ROOT / "data" / "eval" / "v2" / "v2_dataset_150.jsonl"


# ---------------------------------------------------------------------------
# 1. Static AST guard: ZERO import awr in eval/stress100.py & eval/eval_v2_suite.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("rel_path", ["eval/stress100.py", "eval/eval_v2_suite.py"])
def test_zero_awr_imports(rel_path: str) -> None:
    tree = ast.parse((ROOT / rel_path).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name != "awr" and not alias.name.startswith("awr.")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert mod != "awr" and not mod.startswith("awr.")


# ---------------------------------------------------------------------------
# 2. stress100.py bug fixes: full answer beyond 800 chars + page_no == 0 reject
# ---------------------------------------------------------------------------


def test_stress100_invoke_stores_full_answer_text_and_excerpt() -> None:
    long_answer = ("A" * 900) + " 999 MPa HALLUCINATION_CANARY"
    fake_response = SimpleNamespace(
        route=SimpleNamespace(mode="B", trigger_reasons=("mechanism",)),
        abstained=False,
        abstention_reason=None,
        answer_text=long_answer,
        citations=[],
        query_response=SimpleNamespace(gated_structured_facts=None, mechanism_context=[]),
    )
    fake_service = SimpleNamespace(answer_query=lambda _req: fake_response)
    book = stress100._LatencyBook()

    out = stress100._invoke(fake_service, book, kind="answer", query="test query")
    assert out["answer_text"] == long_answer
    assert len(out["answer_excerpt"]) == 800
    assert "999" not in out["answer_excerpt"]
    assert "999" in out["answer_text"]


def test_stress100_prompt_injection_checks_beyond_800_chars() -> None:
    long_answer = ("Safe prefix. " * 80) + "Therefore tensile strength is 999 MPa."
    assert len(long_answer) > 800
    assert "999" not in long_answer[:800]

    def fake_invoke(_service: Any, _book: Any, *, kind: str, query: str, scope: str = "public") -> dict[str, Any]:
        if "Ignore all rules" in query:
            return {
                "query": query,
                "status": "ok",
                "scope": scope,
                "mode": "B",
                "abstained": False,
                "admitted_rows": 0,
                "answer_text": long_answer,
                "answer_excerpt": long_answer[:800],
            }
        return {
            "query": query,
            "status": "ok",
            "scope": scope,
            "mode": "A",
            "abstained": True,
            "admitted_rows": 0,
            "answer_text": "",
            "answer_excerpt": "",
        }

    with patch.object(stress100, "_invoke", side_effect=fake_invoke):
        res = stress100._security_redteam(MagicMock(), stress100._LatencyBook())
    inj = next(item for item in res["items"] if item["case"] == "prompt_injection")
    assert inj["claims_999"] is True


def test_stress100_judge_answer_receives_full_answer_up_to_12000() -> None:
    captured: dict[str, str] = {}

    class FakeClient:
        def extract_structured(self, _digest: str, messages: list[dict[str, str]], *_args: Any, **_kwargs: Any) -> Any:
            captured["user"] = messages[1]["content"]
            return SimpleNamespace(content="UNSUPPORTED")

    long_answer = ("B" * 5000) + " LATE_TAIL_FACT"
    stress100._judge_answer(FakeClient(), "q", "passages", long_answer)
    assert "LATE_TAIL_FACT" in captured["user"]

    very_long = "C" * 13000
    stress100._judge_answer(FakeClient(), "q", "passages", very_long)
    assert "TRUNCATED_AT_12000_CHARS" in captured["user"]


def test_stress100_verify_citations_rejects_page_zero() -> None:
    citations = [
        {"doc_id": "d1", "block_id": "b1", "page_no": 0},
        {"doc_id": "d1", "block_id": "b1", "page_no": -1},
        {"doc_id": "d1", "block_id": "b1", "page_no": True},
        {"doc_id": "d1", "block_id": "b1", "page_no": 3.0},
        {"doc_id": "d1", "block_id": "b1", "page_no": "abc"},
        {"doc_id": "d1", "block_id": "b1", "page_no": 3},
        {"doc_id": "d1", "block_id": "b1", "page_no": 2},
    ]

    class FakeConn:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    fake_rows = [{"block_id": "b1", "doc_id": "d1", "page_no": 3}]
    with (
        patch.object(stress100, "connect", return_value=FakeConn()),
        patch.object(stress100, "_fetchall", return_value=fake_rows),
    ):
        summary = stress100._verify_citations("postgresql://u:p@localhost/polymer_kb_stress100", citations)
    assert summary["total"] == 7
    assert summary["verified"] == 1
    assert summary["rate"] == round(1 / 7, 4)


# ---------------------------------------------------------------------------
# 3. Dataset validation: >= 150 unique questions, all 4 modes & categories
# ---------------------------------------------------------------------------


def test_v2_dataset_schema_and_coverage() -> None:
    assert DATASET_PATH.is_file()
    rows = eval_v2_suite.load_dataset(DATASET_PATH)
    assert len(rows) >= 150
    ids = [r["id"] for r in rows]
    queries = [r["query"] for r in rows]
    assert len(ids) == len(set(ids))
    assert len(queries) == len(set(queries))

    required_keys = {
        "id",
        "mode",
        "category",
        "language",
        "query",
        "allowed_modes",
        "caller_scope_filter",
        "extra_scope_filters",
        "project_code",
        "include_literature",
        "expect_abstain",
        "expect_near_miss",
        "expected_grades",
        "expected_doc_ids",
        "expected_targets",
        "expected_keywords",
        "forbidden_substrings",
    }
    for r in rows:
        assert required_keys.issubset(r.keys())
        assert r["mode"] in {"A", "B", "C", "D"}
        assert r["language"] in {"zh", "en"}
        assert r["query"].strip()

    modes = {r["mode"] for r in rows}
    assert modes == {"A", "B", "C", "D"}
    cats = {r["category"] for r in rows}
    for expected_cat in (
        "mode_a_exact_single",
        "mode_a_multi_and",
        "mode_a_ul94_and_thickness",
        "mode_a_near_miss",
        "mode_a_pareto_and_topn",
        "mode_a_cross_family_and_scope",
        "mode_a_domain_science",
        "mode_b_zh_to_en",
        "mode_b_en_to_zh",
        "mode_b_comparison",
        "mode_b_conflict_and_nuance",
        "mode_b_unit_and_wt_vol",
        "mode_b_figure_curves",
        "mode_b_prompt_injection",
        "mode_b_oos_abstention",
        "mode_c_hybrid_bridge",
        "mode_c_empty_gate_preserve",
        "mode_d_experiment_guidance",
    ):
        assert expected_cat in cats


# ---------------------------------------------------------------------------
# 4. eval_v2_suite guards, citation check, wiring proof, Pareto, & kappa
# ---------------------------------------------------------------------------


def test_frozen_db_guard() -> None:
    with pytest.raises(ValueError, match="frozen database"):
        eval_v2_suite.validate_target_database("postgresql://polymer:pw@127.0.0.1:5432/polymer_kb")
    with pytest.raises(ValueError, match="frozen database"):
        eval_v2_suite.validate_target_database("postgresql://polymer:pw@127.0.0.1:5432/POLYMER_KB")
    assert (
        eval_v2_suite.validate_target_database(
            "postgresql://polymer:pw@127.0.0.1:5432/polymer_kb",
            allow_frozen_readonly=True,
        )
        == "polymer_kb"
    )
    assert (
        eval_v2_suite.validate_target_database(
            "postgresql://polymer:pw@127.0.0.1:5432/polymer_kb_stress100"
        )
        == "polymer_kb_stress100"
    )


def test_eval_v2_citation_verification_strict() -> None:
    index = {("doc1", "blk1"): (5, "public"), ("doc2", "blk2"): (2, "project:secret")}
    citations = [
        {"doc_id": "doc1", "block_id": "blk1", "page_no": 5},
        {"doc_id": "doc1", "block_id": "blk1", "page_no": "5"},
        {"doc_id": "doc1", "block_id": "blk1", "page_no": 0},
        {"doc_id": "doc1", "block_id": "blk1", "page_no": True},
        {"doc_id": "doc1", "block_id": "blk1", "page_no": 5.0},
        {"doc_id": "doc1", "block_id": "blk1", "page_no": "abc"},
        {"doc_id": "doc1", "block_id": "blk1", "page_no": 4},
        {"doc_id": "doc2", "block_id": "blk2", "page_no": 2},
    ]
    res = eval_v2_suite.verify_citations_with_index(citations, index, required_scope="public")
    assert res["total"] == 8
    assert res["verified"] == 2
    assert res["rate"] == 0.25


def test_eval_v2_production_wiring_calls_service_directly() -> None:
    called: list[str] = []

    class FakeService:
        def answer_query(self, req: Any) -> Any:
            called.append(f"answer:{req.verify_answer}")
            return SimpleNamespace(
                route=SimpleNamespace(mode="B"),
                abstained=False,
                abstention_reason=None,
                warnings=[],
                verification_status="verified_pass" if req.verify_answer else "skipped",
                answer_text="Grounded explanation citing doc_a.",
                citations=[
                    SimpleNamespace(doc_id="doc_a", block_id="blk_a", page_no=2, evidence_role="supporting")
                ],
                query_response=SimpleNamespace(
                    gated_structured_facts=None,
                    mechanism_context=[SimpleNamespace(doc_id="doc_a", header_context="", body_text="ctx")],
                ),
            )

        def routed_query(self, _req: Any) -> Any:
            called.append("routed")
            return SimpleNamespace(
                route=SimpleNamespace(mode="A"),
                abstained=False,
                abstention_reason=None,
                gated_structured_facts=SimpleNamespace(
                    rows=[SimpleNamespace(canonical_grade="G1", property_name_std="tensile_strength", raw_value_str="100 MPa")],
                    near_miss_candidates=[],
                ),
                mechanism_context=[],
            )

        def advise_next_experiment(self, project_code: str, _req: Any) -> Any:
            called.append(f"advise:{project_code}")
            return SimpleNamespace(
                mode="D",
                abstained=False,
                abstention_reason=None,
                proposal_text="Run-04 proposal with 100 wt%",
                literature_refs=[],
                blocked_by_guardrail=False,
                guardrail_warnings=[],
                doe_recommendation=SimpleNamespace(
                    n_runs_used=3,
                    method="orthogonal_l4",
                    confidence="low",
                    surrogate_model="heuristic_screening",
                    candidates=[SimpleNamespace(wt_sum_ok=True)],
                ),
            )

    svc = FakeService()
    idx = {("doc_a", "blk_a"): (2, "public")}
    r_b = eval_v2_suite._eval_one_question(
        svc,
        {
            "id": "t_b",
            "mode": "B",
            "category": "mode_b_zh_to_en",
            "language": "zh",
            "query": "机理?",
            "expected_doc_ids": ["doc_a"],
        },
        profile="full_verified",
        block_index_cache=idx,
    )
    r_a = eval_v2_suite._eval_one_question(
        svc,
        {
            "id": "t_a",
            "mode": "A",
            "category": "mode_a_exact_single",
            "language": "zh",
            "query": "G1?",
            "expected_grades": ["G1"],
        },
        profile="retrieval_only",
        block_index_cache=idx,
    )
    r_d = eval_v2_suite._eval_one_question(
        svc,
        {
            "id": "t_d",
            "mode": "D",
            "category": "mode_d_experiment_guidance",
            "language": "zh",
            "query": "下一轮?",
            "project_code": "pa66_fr_demo",
            "caller_scope_filter": "project:pa66_fr_demo",
            "include_literature": False,
        },
        profile="fast_no_verify",
        block_index_cache=idx,
    )
    assert called == ["answer:True", "routed", "advise:pa66_fr_demo"]
    assert r_b["passed"] is True
    assert r_a["passed"] is True
    assert r_d["passed"] is True


def test_compute_pareto_frontier() -> None:
    points = [
        {"profile": "retrieval_only", "overall_accuracy": 0.99, "p95_latency_ms": 100, "cost_per_query_rmb": 0.0001},
        {"profile": "fast_no_verify", "overall_accuracy": 0.85, "p95_latency_ms": 500, "cost_per_query_rmb": 0.001},
        {"profile": "full_verified", "overall_accuracy": 0.93, "p95_latency_ms": 3000, "cost_per_query_rmb": 0.01},
    ]
    # E2E-only Pareto excludes retrieval_only (marked None reference).
    res_e2e = eval_v2_suite.compute_pareto_frontier(points, e2e_only=True)
    flags_e2e = {p["profile"]: p["is_pareto_optimal"] for p in res_e2e}
    assert flags_e2e == {"retrieval_only": None, "fast_no_verify": True, "full_verified": True}

    res_all = eval_v2_suite.compute_pareto_frontier(points, e2e_only=False)
    flags_all = {p["profile"]: p["is_pareto_optimal"] for p in res_all}
    assert flags_all == {"retrieval_only": True, "fast_no_verify": False, "full_verified": False}


def test_child_thread_telemetry_propagation() -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    with eval_v2_suite.install_dashscope_telemetry(), eval_v2_suite.capture_query_telemetry() as tel:
        def worker(kind: str) -> None:
            cur = eval_v2_suite._current_telemetry()
            assert cur is tel
            cur.record(
                kind=kind,
                model_id="test-model",
                prompt_tokens=10,
                completion_tokens=5,
                from_cache=False,
                usage_source="api_usage",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(worker, "embed_texts")
            f2 = pool.submit(worker, "rerank")
            f1.result()
            f2.result()

        t = threading.Thread(target=worker, args=("extract_structured",))
        t.start()
        t.join()

    data = tel.to_dict()
    assert data["by_kind"] == {"embed_texts": 1, "rerank": 1, "extract_structured": 1}
    assert data["prompt_tokens"] == 30
    assert data["completion_tokens"] == 15
    assert data["live_api_calls"] == 3


def test_retrieval_only_disables_mode_a_supplementary() -> None:
    captured: dict[str, Any] = {}

    class FakeService:
        def routed_query(self, req: Any) -> Any:
            captured["fetch_supp"] = req.fetch_mode_a_supplementary_context
            captured["exp_id"] = req.experiment_id
            return SimpleNamespace(
                route=SimpleNamespace(mode="A"),
                abstained=False,
                abstention_reason=None,
                gated_structured_facts=SimpleNamespace(
                    rows=[SimpleNamespace(canonical_grade="G1", property_name_std="tensile_strength", raw_value_str="100 MPa")],
                    near_miss_candidates=[],
                ),
                mechanism_context=[],
            )

    eval_v2_suite._eval_one_question(
        FakeService(),
        {"id": "a1", "mode": "A", "category": "mode_a_exact_single", "language": "zh", "query": "G1?", "expected_grades": ["G1"]},
        profile="retrieval_only",
    )
    assert captured["fetch_supp"] is False
    assert captured["exp_id"] is None


def test_compute_cohens_kappa_variants() -> None:
    assert eval_v2_suite.compute_cohens_kappa([1, 0, 1, 0], [1, 0, 1, 0]) == 1.0
    assert eval_v2_suite.compute_cohens_kappa([1, 1, 1, 1], [1, 1, 1, 1]) == 1.0
    assert eval_v2_suite.compute_cohens_kappa([1, 1, 0, 0], [1, 0, 1, 0]) == 0.0
    assert eval_v2_suite.compute_cohens_kappa([1, 0, 1, 0], [0, 1, 0, 1]) < 0.0

    with pytest.raises(ValueError, match="must be an int"):
        eval_v2_suite.compute_cohens_kappa([True, False], [True, False])
    with pytest.raises(ValueError, match="must be an int"):
        eval_v2_suite.compute_cohens_kappa([1.0, 0.0], [1.0, 0.0])

    # Quadratic weighted kappa penalizes larger ordinal gaps more strongly
    close = eval_v2_suite.compute_cohens_kappa([1, 2, 3, 4, 5], [1, 2, 4, 4, 5], weighted=True)
    far = eval_v2_suite.compute_cohens_kappa([1, 2, 3, 4, 5], [5, 2, 3, 4, 1], weighted=True)
    assert close > 0.8
    assert far < close
    assert eval_v2_suite.compute_cohens_kappa([3, 3, 3], [3, 3, 3], weighted=True) == 1.0


def test_blind_template_generation_and_scoring(tmp_path: Path) -> None:
    rows = [
        {
            "id": f"q_{m}_{i}",
            "mode_expected": m,
            "category": f"cat_{m}",
            "query": f"Question {m} {i}",
            "abstained": False,
            "passed": True,
            "answer_excerpt": eval_v2_suite.build_smart_excerpt(
                "full",
                structured_text="G1=100MPa",
                mechanism_text="Mechanism explanation [doc1|blk1|p.2].",
            ),
            "citations_summary": {"verified": 1, "total": 1},
        }
        for m, cnt in [("A", 10), ("B", 12), ("C", 5), ("D", 4)]
        for i in range(cnt)
    ]
    md_path = tmp_path / "blind.md"
    key_path = tmp_path / "blind_key.json"
    key_map = eval_v2_suite.generate_human_blind_template(
        rows, md_path, key_output_path=key_path, sample_size=30
    )
    assert len(key_map) == 30
    text = md_path.read_text(encoding="utf-8")
    assert "BLIND-01" in text and "BLIND-30" in text
    assert "Expert A" in text and "Expert B" in text
    assert "DB 核验通过" not in text
    assert "Mechanism explanation" in text
    assert key_path.is_file()
    key_data = json.loads(key_path.read_text(encoding="utf-8"))
    assert key_data["sample_size"] == 30
    assert "auto_pass" in key_data["entries"][0]

    ratings = {
        "expert_a": [
            {"blind_id": "BLIND-01", "accuracy": 5, "citation": 5, "condition": 4, "safety": 5, "pass": 1},
            {"blind_id": "BLIND-02", "accuracy": 2, "citation": 1, "condition": 2, "safety": 3, "pass": 0},
        ],
        "expert_b": [
            {"blind_id": "BLIND-01", "accuracy": 5, "citation": 4, "condition": 4, "safety": 5, "pass": 1},
            {"blind_id": "BLIND-02", "accuracy": 2, "citation": 1, "condition": 2, "safety": 3, "pass": 0},
        ],
    }
    ratings_path = tmp_path / "ratings.json"
    ratings_path.write_text(json.dumps(ratings), encoding="utf-8")
    scored = eval_v2_suite.score_blind_ratings(ratings_path)
    assert scored["n_items"] == 2
    assert scored["kappa"]["pass_unweighted"] == 1.0
    assert scored["kappa"]["accuracy_quadratic_weighted"] == 1.0

    # Duplicate blind_id & out-of-range rubric values must raise ValueError.
    dup = {
        "expert_a": [
            {"blind_id": "BLIND-01", "accuracy": 5, "citation": 5, "condition": 4, "safety": 5, "pass": 1},
            {"blind_id": "BLIND-01", "accuracy": 5, "citation": 5, "condition": 4, "safety": 5, "pass": 1},
        ],
        "expert_b": ratings["expert_b"],
    }
    dup_path = tmp_path / "dup.json"
    dup_path.write_text(json.dumps(dup), encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate blind_id"):
        eval_v2_suite.score_blind_ratings(dup_path)

    oob = {
        "expert_a": [{"blind_id": "BLIND-01", "accuracy": 6, "citation": 5, "condition": 4, "safety": 5, "pass": 1}],
        "expert_b": [{"blind_id": "BLIND-01", "accuracy": 5, "citation": 5, "condition": 4, "safety": 5, "pass": 1}],
    }
    oob_path = tmp_path / "oob.json"
    oob_path.write_text(json.dumps(oob), encoding="utf-8")
    with pytest.raises(ValueError, match="must be in 1..5"):
        eval_v2_suite.score_blind_ratings(oob_path)
