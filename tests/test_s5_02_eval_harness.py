"""S5-02 evaluation harness: pure metrics, report guard, and the official archive.

Schema and hash checks may read ``test_dataset_v1.jsonl`` item ids. They must
not print question text and must not call the retriever on that file.
"""

from __future__ import annotations

import ast
import math
import os
import re
import subprocess
from pathlib import Path

import pytest
from eval.blind_eval import (
    DEV_REPORT_NAME,
    EXPECTED_CORPUS_LOCK_SHA256,
    EXPECTED_TEST_SHA256,
    EXPLORATORY_REPORT_NAME,
    OFFICIAL_REPORT_NAME,
    REPORT_MARKERS,
    TEST_DATASET_NAME,
    OfficialReportExistsError,
    assert_can_write_official,
    assert_dataset_allowed,
    file_is_read_only,
    main,
    mark_read_only,
    parse_verdict,
    render_report,
    resolve_report_path,
)
from eval.corpus_freeze import sha256_file
from eval.metrics import (
    EXPERIMENT_IDS,
    QUESTION_TYPES,
    aggregate_ir,
    answer_abstains,
    citation_validity,
    comparison_allowed_grades,
    continued_table_merge_scores,
    e4b_false_admission,
    grade_in_text,
    mrr_at_k,
    ndcg_at_k,
    rank_doc_and_block_ids,
    recall_at_k,
    retrieval_false_admission,
    review_gated_coverage,
    row_violates_predicate,
    safe_deferral_summary,
    select_audit_sample,
    single_variable_deltas,
    structured_exact_from_rows,
    summarize_false_admissions,
    summarize_retrieval_false_admissions,
    tds_gold_cells,
)

from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect

_ROOT = Path(__file__).resolve().parents[1]


def test_recall_mrr_and_ndcg_at_5() -> None:
    expected = ["a", "b"]
    ranked = ["b", "c", "a", "d", "e"]
    assert recall_at_k(expected, ranked, 5) == 1.0
    assert mrr_at_k(expected, ranked, 5) == 1.0
    dcg = 1.0 + (1.0 / math.log2(4))
    idcg = (1.0 / math.log2(2)) + (1.0 / math.log2(3))
    assert ndcg_at_k(expected, ranked, 5) == pytest.approx(dcg / idcg)
    assert ndcg_at_k(expected, ranked, 5) == pytest.approx(0.9197207891481876)

    missed = ["x", "y", "z", "q", "w", "a"]
    assert recall_at_k(["a"], missed, 5) == 0.0
    assert mrr_at_k(["a"], missed, 5) == 0.0
    assert ndcg_at_k(["a"], missed, 5) == 0.0
    assert recall_at_k([], ranked, 5) is None
    assert mrr_at_k([], ranked, 5) is None
    assert ndcg_at_k([], ranked, 5) is None


def test_ir_denominator_skips_blocked_and_abstention() -> None:
    items = [
        {
            "question_type": "lookup",
            "blocked_by_review": True,
            "should_abstain": False,
            "expected_doc_ids": ["a"],
            "ranked_doc_ids": ["a"],
        },
        {
            "question_type": "unanswerable_abstention",
            "blocked_by_review": False,
            "should_abstain": True,
            "expected_doc_ids": ["a"],
            "ranked_doc_ids": [],
        },
        {
            "question_type": "lookup",
            "blocked_by_review": False,
            "should_abstain": False,
            "expected_doc_ids": ["a"],
            "ranked_doc_ids": ["a"],
        },
        {
            "question_type": "lookup",
            "blocked_by_review": False,
            "should_abstain": False,
            "expected_doc_ids": [],
            "ranked_doc_ids": ["a"],
        },
    ]
    scores = aggregate_ir(items, ranked_field="ranked_doc_ids", expected_field="expected_doc_ids")
    assert scores["n"] == 1
    assert scores["excluded_blocked_or_abstain"] == 2
    assert scores["skipped_empty_expected"] == 1
    assert scores["recall_at_5"] == 1.0


def test_review_gated_coverage_matches_the_published_shape() -> None:
    items: list[dict[str, object]] = []
    for index in range(28):
        items.append(
            {
                "item_id": f"ans-{index:02d}",
                "question_type": "lookup",
                "blocked_by_review": False,
            }
        )
    for index in range(2):
        items.append(
            {
                "item_id": f"blocked-{index}",
                "question_type": "lookup",
                "blocked_by_review": True,
                "should_abstain": False,
            }
        )
    for index in range(10):
        items.append(
            {
                "item_id": f"abs-{index}",
                "question_type": "unanswerable_abstention",
                "blocked_by_review": False,
                "should_abstain": True,
            }
        )
    coverage = review_gated_coverage(items)
    assert coverage["released_answerable"] == 28
    assert coverage["total_answerable"] == 30
    assert coverage["blocked_by_review_count"] == 2
    assert coverage["released_overall"] == 38
    assert coverage["total"] == 40
    assert coverage["answerable_coverage"] == pytest.approx(28 / 30)
    assert coverage["overall_coverage"] == pytest.approx(38 / 40)


def test_single_variable_deltas_keep_e0_doc_and_drop_missing_block() -> None:
    doc = {
        "E0": {"recall_at_5": 0.10},
        "E1": {"recall_at_5": 0.20},
        "E2a": {"recall_at_5": 0.30},
        "E2b": {"recall_at_5": 0.40},
        "E3": {"recall_at_5": 0.50},
        "E4a": {"recall_at_5": 0.60},
        "E4b": {"recall_at_5": 0.80},
    }
    block = {key: value for key, value in doc.items() if key != "E0"}
    doc_deltas = single_variable_deltas(doc, metric="recall_at_5")
    block_deltas = single_variable_deltas(block, metric="recall_at_5")
    assert doc_deltas["E1-E0"] == pytest.approx(0.10)
    assert doc_deltas["E2a-E1"] == pytest.approx(0.10)
    assert doc_deltas["E2b-E2a"] == pytest.approx(0.10)
    assert doc_deltas["E3-E2b"] == pytest.approx(0.10)
    assert doc_deltas["E4a-E3"] == pytest.approx(0.10)
    assert doc_deltas["E4b-E4a"] == pytest.approx(0.20)
    assert doc_deltas["E4b-E3"] == pytest.approx(0.30)
    assert block_deltas["E1-E0"] is None
    assert block_deltas["E2a-E1"] == pytest.approx(0.10)


def test_grade_boundaries_and_retrieval_false_admission() -> None:
    assert grade_in_text("70G33", "grade 70G33L tensile") is False
    assert grade_in_text("Makrolon 2405", "Makrolon 2405 NC010 density") is True
    leaked = retrieval_false_admission(
        {
            "question_type": "lookup",
            "blocked_by_review": False,
            "forbidden_grades": ["Makrolon 2405"],
            "expected_mode": "A",
            "should_abstain": False,
            "abstained": False,
        },
        ["header Makrolon 2405 NC010", "other"],
    )
    assert leaked["forbidden_grade_hits"] == 1
    assert leaked["item_false_admission"] is True
    clean = retrieval_false_admission(
        {
            "question_type": "lookup",
            "blocked_by_review": False,
            "forbidden_grades": ["70G33"],
            "abstained": True,
        },
        ["Zytel 70G33L"],
    )
    assert clean["forbidden_grade_hits"] == 0
    failed = retrieval_false_admission(
        {
            "question_type": "unanswerable_abstention",
            "expected_mode": "A",
            "should_abstain": True,
            "blocked_by_review": False,
            "forbidden_grades": [],
            "abstained": False,
        },
        ["some chunk"],
    )
    assert failed["failed_mode_a_abstention"] is True
    summary = summarize_retrieval_false_admissions([leaked, clean, failed])
    assert summary["items_with_forbidden_grade"] == 1
    assert summary["forbidden_grade_hits"] == 1
    assert summary["mode_a_unanswerable_failed"] == 1


def test_e4b_false_admission_allows_named_comparison_partner() -> None:
    item = {
        "question_type": "condition_grade_comparison",
        "expected_mode": "A",
        "should_abstain": False,
        "blocked_by_review": False,
        "expected_grades": ["Zytel 70G33L"],
        "forbidden_grades": [],
        "query": "Compare dry tensile of Zytel 70G33L and Zytel 70G30HSL",
        "reference_answer": "Zytel 70G33L is 195 MPa and Zytel 70G30HSL is 180 MPa.",
    }
    known = ["Zytel 70G33L", "Zytel 70G30HSL", "Ultramid A3WG6"]
    assert "Zytel 70G30HSL" in comparison_allowed_grades(item, known)
    partner = {"canonical_grade": "Zytel 70G30HSL", "condition_state": "dry"}
    assert row_violates_predicate(partner, item, known) is False
    stranger = {"canonical_grade": "Ultramid A3WG6", "condition_state": "dry"}
    assert row_violates_predicate(stranger, item, known) is True
    dry_conflict = {
        "canonical_grade": "Zytel 70G33L",
        "condition_state": "conditioned",
    }
    assert row_violates_predicate(dry_conflict, item, known) is True
    decision = e4b_false_admission(
        item,
        abstained=False,
        abstention_reason=None,
        rows=[partner, stranger],
        known_grades=known,
    )
    assert decision["false_admission"] is True
    assert decision["violating_rows"] == 1

    unanswerable = {
        "question_type": "unanswerable_abstention",
        "expected_mode": "A",
        "should_abstain": True,
        "blocked_by_review": False,
        "expected_grades": [],
        "forbidden_grades": [],
        "query": "unknown",
    }
    admitted = e4b_false_admission(
        unanswerable,
        abstained=False,
        abstention_reason=None,
        rows=[{"canonical_grade": "Zytel 70G33L"}],
        known_grades=known,
    )
    assert admitted["false_admission"] is True
    assert admitted["unanswerable_admitted_rows"] == 1
    blocked = {
        "question_type": "lookup",
        "expected_mode": "A",
        "should_abstain": False,
        "blocked_by_review": True,
        "expected_grades": ["Zytel 70G33L"],
        "forbidden_grades": [],
        "query": "flexural",
    }
    held = e4b_false_admission(
        blocked,
        abstained=True,
        abstention_reason="empty_intersection",
        rows=[],
        known_grades=known,
    )
    assert held["in_formal_denominator"] is False
    assert held["deferral_holds"] is True
    leaked_block = e4b_false_admission(
        blocked,
        abstained=False,
        abstention_reason=None,
        rows=[{"canonical_grade": "Zytel 70G33L"}],
        known_grades=known,
    )
    summary = summarize_false_admissions([decision, admitted, held, leaked_block])
    assert summary["false_admission_items"] == 2
    assert summary["false_admission_rows"] == 2
    assert summary["blocked_items"] == 2
    assert summary["blocked_deferral_holds"] == 1
    assert summary["blocked_with_facts"] == 1


def test_structured_exact_ignores_counterexample_values() -> None:
    known = [
        "Zytel 70G33L",
        "Zytel 70G30HSL",
        "Ultramid A3EG6",
        "Ultramid A3WG6",
        "Makrolon 2405",
        "Makrolon 2805",
    ]
    interval = {
        "question_type": "interval_filter",
        "expected_mode": "A",
        "should_abstain": False,
        "blocked_by_review": False,
        "expected_grades": ["Ultramid A3EG6", "Zytel 70G33L"],
        "forbidden_grades": ["Ultramid A3WG6", "Zytel 70G30HSL"],
        "query": "筛选干态拉伸强度不低于 190 MPa 且拉伸模量不低于 10000 MPa 的 PA66 牌号",
        "reference_answer": (
            "牌号是 Zytel 70G33L（195 MPa，10500 MPa）和 Ultramid A3EG6（190 MPa，10200 MPa）。"
            "Zytel 70G30HSL（180 MPa，9600 MPa）和 Ultramid A3WG6（185 MPa，10000 MPa）不满足。"
        ),
    }
    rows = [
        {"canonical_grade": "Zytel 70G33L", "raw_value_str": "195"},
        {"canonical_grade": "Zytel 70G33L", "raw_value_str": "10500"},
        {"canonical_grade": "Ultramid A3EG6", "raw_value_str": "190"},
        {"canonical_grade": "Ultramid A3EG6", "raw_value_str": "10200"},
    ]
    assert structured_exact_from_rows(interval, rows, known) is True
    ul94 = {
        "question_type": "interval_filter",
        "expected_mode": "A",
        "should_abstain": False,
        "blocked_by_review": False,
        "expected_grades": ["Makrolon 2805"],
        "forbidden_grades": ["Makrolon 2405"],
        "query": "筛选 1.6 mm 下 UL94 为 V-0 的 PC 牌号",
        "reference_answer": "1.6 mm 下 UL94 为 V-0 的 PC 牌号是 Makrolon 2805。Makrolon 2405 在 1.6 mm 下为 V-2。",
    }
    assert structured_exact_from_rows(
        ul94,
        [{"canonical_grade": "Makrolon 2805", "enum_value_std": "V-0", "raw_value_str": "V-0"}],
        known,
    ) is True
    comparison = {
        "question_type": "condition_grade_comparison",
        "expected_mode": "A",
        "should_abstain": False,
        "blocked_by_review": False,
        "expected_grades": ["Zytel 70G33L"],
        "forbidden_grades": [],
        "query": "Compare the dry tensile strength of Zytel 70G33L with Zytel 70G30HSL",
        "reference_answer": "Dry tensile strength is 195 MPa for Zytel 70G33L and 180 MPa for Zytel 70G30HSL.",
    }
    assert structured_exact_from_rows(
        comparison,
        [{"canonical_grade": "Zytel 70G33L", "raw_value_str": "195"}],
        known,
    ) is True
    assert structured_exact_from_rows(
        comparison,
        [{"canonical_grade": "Zytel 70G33L", "raw_value_str": "180"}],
        known,
    ) is False


def test_rank_doc_and_block_ids_puts_gate_and_cards_first() -> None:
    docs, blocks = rank_doc_and_block_ids(
        gated_rows=[{"doc_id": "doc-gate", "block_id": "blk-gate"}],
        allowed_block_ids=["blk-allowed", "blk-gate"],
        chunks=[
            {
                "doc_id": "doc-card",
                "chunk_kind": "property_card",
                "canonical_grade": "Grade A",
                "block_id": "",
            },
            {"doc_id": "doc-chunk", "chunk_kind": "text", "block_id": "blk-chunk"},
        ],
        card_blocks={("doc-card", "Grade A"): ["blk-card-1", "blk-card-2"]},
    )
    assert docs == ["doc-gate", "doc-card", "doc-chunk"]
    assert blocks == ["blk-gate", "blk-allowed", "blk-card-1", "blk-card-2", "blk-chunk"]


def test_layer1_formulas_separate_safe_deferral() -> None:
    groups = [
        {"review_status": "auto_approved", "value_relation": "exact", "count": 86},
        {"review_status": "pending_review", "value_relation": "plus_minus_unsupported", "count": 86},
        {"review_status": "pending_review", "value_relation": "exact", "count": 104},
        {"review_status": "conflict", "value_relation": "exact", "count": 0},
    ]
    queue = [
        {"status": "open", "reason_code": "headerless_table_unmerged", "count": 5},
        {"status": "open", "reason_code": "missing_mandatory_condition", "count": 30},
        {"status": "dismissed", "reason_code": "headerless_table_unmerged", "count": 2},
        {"status": "open", "reason_code": "unsupported_unit", "count": 38},
    ]
    summary = safe_deferral_summary(groups, queue)
    assert summary["plus_minus_unsupported"] == 86
    assert summary["headerless_unmerged_tables"] == 5
    assert summary["missing_condition_deferrals"] == 30
    assert summary["caption_condition_deferrals"] == 0
    assert summary["safe_deferral_total"] == 121
    assert summary["extraction_failures"] == 74
    assert summary["denominator"] == 281
    assert summary["rate"] == pytest.approx(121 / 281)
    merge = continued_table_merge_scores(
        [
            {
                "file_name": "tds_pa66_zytel_70g33l.pdf",
                "is_cross_page_merged": False,
                "merge_audit": {},
            }
        ]
    )
    assert merge["precision"] is None
    assert merge["recall"] == 0.0
    assert merge["false_negatives"] == 3


def test_gold_cells_still_appear_in_the_generator_source() -> None:
    source = (_ROOT / "eval" / "tds_generator.py").read_text(encoding="utf-8")
    cells = tds_gold_cells()
    assert cells
    for cell in cells:
        assert cell.grade in source
        if cell.kind == "plus_minus" or len(cell.value) >= 4:
            assert cell.value in source


def test_audit_sample_is_stratified_and_verdicts_parse() -> None:
    items = [
        {"item_id": "b-en", "question_type": "mechanism_qa", "language": "en"},
        {"item_id": "a-zh", "question_type": "mechanism_qa", "language": "zh"},
        {"item_id": "c-zh", "question_type": "mechanism_qa", "language": "zh"},
        {"item_id": "d-lookup", "question_type": "lookup", "language": "zh"},
    ]
    sample = select_audit_sample(items, k=3)
    assert [item["item_id"] for item in sample] == ["a-zh", "b-en", "c-zh"]
    assert parse_verdict('{"verdict":"faithful","reason":"ok"}') == "faithful"
    assert parse_verdict("The answer is unfaithful.") == "unfaithful"
    assert parse_verdict("```json\n{\"verdict\":\"abstained\"}\n```") == "abstained"
    assert parse_verdict("no verdict here") == "unparseable"
    phrase = "ABSTAIN: insufficient evidence in provided context"
    assert answer_abstains(phrase) is True
    assert answer_abstains("ABSTAIN: something else") is False
    validity = citation_validity([{"valid": True}, {"valid": False}])
    assert validity == {"valid": 1, "total": 2, "rate": 0.5}


def test_official_overwrite_and_dataset_guards(tmp_path: Path) -> None:
    assert resolve_report_path(tmp_path, official=False) == tmp_path / DEV_REPORT_NAME
    official = tmp_path / OFFICIAL_REPORT_NAME
    official.write_text("archive", encoding="utf-8")
    with pytest.raises(OfficialReportExistsError):
        assert_can_write_official(official)
    with pytest.raises(OfficialReportExistsError):
        resolve_report_path(tmp_path, official=True)
    assert resolve_report_path(tmp_path, official=False).name == EXPLORATORY_REPORT_NAME
    with pytest.raises(SystemExit):
        assert_dataset_allowed(tmp_path / TEST_DATASET_NAME, tmp_path / "missing", official=False)
    assert_dataset_allowed(tmp_path / TEST_DATASET_NAME, tmp_path, official=False)
    with pytest.raises(SystemExit):
        assert_dataset_allowed(tmp_path / "dev_dataset.jsonl", tmp_path, official=True)
    assert main([]) == 2
    assert main(["--official", "--exploratory"]) == 2


def test_mark_read_only_uses_the_windows_attribute(tmp_path: Path) -> None:
    path = tmp_path / "report.md"
    path.write_text("frozen", encoding="utf-8")
    mark_read_only(path)
    try:
        assert file_is_read_only(path) is True
    finally:
        os.chmod(path, 0o644)


def test_v1_hash_constants_match_the_frozen_files() -> None:
    eval_dir = _ROOT / "data" / "eval"
    assert sha256_file(eval_dir / "corpus_manifest.lock.json") == EXPECTED_CORPUS_LOCK_SHA256
    assert sha256_file(eval_dir / TEST_DATASET_NAME) == EXPECTED_TEST_SHA256


def test_eval_traces_directory_is_gitignored() -> None:
    gitignore = (_ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "data/eval/eval_traces/" in gitignore


def test_render_report_contains_the_required_sections() -> None:
    report = render_report(_synthetic_payload())
    for marker in REPORT_MARKERS:
        assert marker in report
    assert "28/30 = 93.3%" in report
    assert "38/40 = 95.0%" in report
    assert "3/7 = 42.9%" in report
    assert "| E4b | 0 | 0 | 0 | 0 | 0 | 2/2 |" in report
    assert "| E0 | 1 | 2 | 1 | n/a | n/a | n/a |" in report
    assert "### Per-item false admission counts" in report
    assert "deepseek-v4.1-flash" in report
    assert "glm-5" in report
    for index in range(1, 41):
        assert f"test-{index:02d}" in report
    for question_type in QUESTION_TYPES:
        assert question_type in report


def test_product_code_does_not_import_awr() -> None:
    offenders: list[str] = []
    for folder in (_ROOT / "src" / "polymer_kb", _ROOT / "eval"):
        for path in folder.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [alias.name.split(".", 1)[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [] if node.module is None else [node.module.split(".", 1)[0]]
                else:
                    continue
                if "awr" in names:
                    offenders.append(str(path))
    assert offenders == []


def test_official_archive_is_read_only_and_complete() -> None:
    report_path = _ROOT / "data" / "eval" / OFFICIAL_REPORT_NAME
    assert report_path.is_file()
    assert file_is_read_only(report_path) is True
    report = report_path.read_text(encoding="utf-8")
    for marker in REPORT_MARKERS:
        assert marker in report
    assert f"corpus_lock_sha256: `{EXPECTED_CORPUS_LOCK_SHA256}`" in report
    assert f"test_set_sha256: `{EXPECTED_TEST_SHA256}`" in report
    archived_sha = _archived_git_sha(report)
    assert re.fullmatch(r"[0-9a-f]{40}", archived_sha)
    assert re.search(rf"git_commit_sha: `{archived_sha}`", report)
    assert "Review-Gated Coverage" in report
    assert "28/30 = 93.3%" in report
    assert "38/40 = 95.0%" in report
    assert "Safe Deferral" in report
    assert "Extraction failures" in report
    assert "| E4b | 0 | 0 | 0 | 0 | 0 |" in report
    assert "### Per-item false admission counts" in report
    assert "deepseek-v4.1-flash" in report
    assert "glm-5" in report
    assert ">= 30%" in report
    assert "[ ] Human Reviewer Verdict" in report
    assert "Layer 4" in report
    assert "Deferred" in report
    for experiment_id in EXPERIMENT_IDS:
        assert experiment_id in report
    for item_id in _test_item_ids():
        assert item_id in report


def test_postgres_official_batch_has_seven_runs_and_280_traces() -> None:
    settings = get_settings()
    with connect(settings.database_url) as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT run_id, experiment_id, git_commit_sha,
                   corpus_lock_sha256, dataset_sha256
            FROM eval_runs
            WHERE dataset_sha256 = %(dataset_sha256)s
              AND COALESCE(metrics_json->>'official', 'false') = 'true'
            ORDER BY experiment_id
            """,
            {"dataset_sha256": EXPECTED_TEST_SHA256},
        )
        runs = cursor.fetchall()
        run_ids = [row[0] for row in runs]
        cursor.execute(
            """
            SELECT run_id, COUNT(*)
            FROM eval_traces
            WHERE run_id = ANY(%(run_ids)s)
            GROUP BY run_id
            """,
            {"run_ids": run_ids},
        )
        counts = dict(cursor.fetchall())
    assert len(runs) == 7
    assert {row[1] for row in runs} == set(EXPERIMENT_IDS)
    assert {row[3] for row in runs} == {EXPECTED_CORPUS_LOCK_SHA256}
    assert {row[4] for row in runs} == {EXPECTED_TEST_SHA256}
    archived_sha = _archived_git_sha()
    assert {row[2] for row in runs} == {archived_sha}
    assert all(re.fullmatch(r"[0-9a-f]{40}", row[2]) for row in runs)
    assert sum(counts.values()) == 280
    assert set(counts) == set(run_ids)
    assert all(count == 40 for count in counts.values())
    report = (_ROOT / "data" / "eval" / OFFICIAL_REPORT_NAME).read_text(encoding="utf-8")
    for run_id in run_ids:
        assert run_id in report


def _synthetic_payload() -> dict[str, object]:
    scores = {
        "recall_at_5": 1.0,
        "mrr_at_5": 1.0,
        "ndcg_at_5": 1.0,
        "n": 28,
        "by_question_type": {
            question_type: {
                "recall_at_5": None,
                "mrr_at_5": None,
                "ndcg_at_5": None,
                "n": 0,
            }
            for question_type in QUESTION_TYPES
        },
    }
    groups: dict[str, object] = {}
    doc_metrics: dict[str, dict[str, float]] = {}
    block_metrics: dict[str, dict[str, float]] = {}
    for experiment_id in EXPERIMENT_IDS:
        doc_metrics[experiment_id] = {"recall_at_5": 0.5}
        group: dict[str, object] = {
            "doc": scores,
            "block": None,
            "retrieval_false_admission": {
                "items_with_forbidden_grade": 0 if experiment_id == "E4b" else 1,
                "forbidden_grade_hits": 0 if experiment_id == "E4b" else 2,
                "mode_a_unanswerable_failed": 0 if experiment_id == "E4b" else 1,
            },
            "e4b_false_admission": None,
            "citation": {"valid": 4, "total": 4, "rate": 1.0},
            "structured": {"exact": 3, "n": 4, "rate": 0.75},
            "abstention": {
                "retrieval": {
                    "hits": 4,
                    "n": 10,
                    "rate": 0.4,
                    "by_mode": {
                        "A": {"hits": 2, "n": 5},
                        "B": {"hits": 2, "n": 5},
                    },
                },
                "end_to_end": {
                    "hits": 8,
                    "n": 10,
                    "rate": 0.8,
                    "by_mode": {
                        "A": {"hits": 4, "n": 5},
                        "B": {"hits": 4, "n": 5},
                    },
                },
            },
            "faithfulness": {"faithful": 5, "n": 7, "rate": 5 / 7},
        }
        if experiment_id != "E0":
            group["block"] = scores
            block_metrics[experiment_id] = {"recall_at_5": 0.4}
        if experiment_id == "E4b":
            group["e4b_false_admission"] = {
                "false_admission_items": 0,
                "false_admission_rows": 0,
                "blocked_deferral_holds": 2,
                "blocked_items": 2,
            }
        groups[experiment_id] = group
    appendix = []
    for index in range(1, 41):
        appendix.append(
            {
                "item_id": f"test-{index:02d}",
                "question_type": "lookup",
                "language": "en",
                "blocked_by_review": False,
                "query": f"synthetic query {index}",
                "e4b_mode": "B",
                "e4b_abstained": False,
                "e4b_reason": "",
                "hits": {experiment_id: 1 for experiment_id in EXPERIMENT_IDS},
                "e4b_false_admission": False,
                "e4b_citation": "1/1",
                "e4b_fact": "n/a",
                "e4b_judge": "n/a",
                "doc_id": "doc",
                "block_id": "blk",
                "false_admission_counts": {experiment_id: "flag=0 hits=0" for experiment_id in EXPERIMENT_IDS},
            }
        )
    return {
        "official": True,
        "batch_id": "synthetic",
        "git_commit_sha": "a" * 40,
        "corpus_lock_sha256": EXPECTED_CORPUS_LOCK_SHA256,
        "dataset_sha256": EXPECTED_TEST_SHA256,
        "dataset_name": TEST_DATASET_NAME,
        "run_ids": {experiment_id: f"synthetic-{experiment_id}" for experiment_id in EXPERIMENT_IDS},
        "frozen": True,
        "mineru_locked": True,
        "reconcile_total_diff": 0,
        "judge_model": "deepseek-v4.1-flash",
        "judge_family_requested": "deepseek-v4.1-flash",
        "cross_model": "glm-5",
        "answer_model": "qwen-plus",
        "layer1": {
            "continued_table_merge": {
                "true_positive_files": 0,
                "predicted_tds_merges": 0,
                "gold_continuations": 3,
                "precision": None,
                "recall": 0.0,
                "corpus_merged_tables": 0,
                "continuation_marker_blocks": 0,
            },
            "footnote_binding": {},
            "cell_header_role": {},
            "auto_approval": {},
            "false_auto_approval": {},
            "safe_deferral": {
                "headerless_unmerged_tables": 5,
                "plus_minus_unsupported": 86,
                "caption_condition_deferrals": 0,
                "missing_condition_deferrals": 30,
                "safe_deferral_total": 121,
                "extraction_failures": 74,
                "auto_approved": 86,
                "denominator": 281,
                "rate": 121 / 281,
            },
        },
        "coverage": {
            "released_answerable": 28,
            "total_answerable": 30,
            "blocked_by_review_count": 2,
            "released_overall": 38,
            "total": 40,
        },
        "groups": groups,
        "doc_deltas": {
            "recall_at_5": single_variable_deltas(doc_metrics, metric="recall_at_5"),
            "mrr_at_5": single_variable_deltas(doc_metrics, metric="recall_at_5"),
            "ndcg_at_5": single_variable_deltas(doc_metrics, metric="recall_at_5"),
        },
        "block_deltas": {
            "recall_at_5": single_variable_deltas(block_metrics, metric="recall_at_5"),
            "mrr_at_5": single_variable_deltas(block_metrics, metric="recall_at_5"),
            "ndcg_at_5": single_variable_deltas(block_metrics, metric="recall_at_5"),
        },
        "audit": {
            "mechanism_items": 7,
            "sample_size": 3,
            "cross_compared": 3,
            "cross_agreed": 2,
            "rows": [
                {
                    "item_id": "test-01",
                    "language": "zh",
                    "answer": "blinded answer",
                    "judge_model": "deepseek-v4.1-flash",
                    "judge_verdict": "faithful",
                    "cross_model": "glm-5",
                    "cross_verdict": "faithful",
                    "excerpts": [
                        {
                            "doc_id": "doc",
                            "block_id": "blk",
                            "page_no": 1,
                            "quote": "short quote",
                        }
                    ],
                }
            ],
        },
        "appendix": appendix,
    }


def _test_item_ids() -> list[str]:
    path = _ROOT / "data" / "eval" / TEST_DATASET_NAME
    return re.findall(r'"item_id"\s*:\s*"([^"]+)"', path.read_text(encoding="utf-8"))


def _archived_git_sha(report: str | None = None) -> str:
    """40-hex SHA written in the official report, still an ancestor of HEAD."""

    if report is None:
        report = (_ROOT / "data" / "eval" / OFFICIAL_REPORT_NAME).read_text(encoding="utf-8")
    found = re.search(r"git_commit_sha: `([0-9a-f]{40})`", report)
    assert found is not None
    sha = found.group(1)
    assert re.fullmatch(r"[0-9a-f]{40}", sha)
    completed = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, "HEAD"],
        cwd=_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0
    return sha
