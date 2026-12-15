"""Single-run blind evaluation for E0 through E4b.

``--official`` scores ``test_dataset_v1.jsonl`` once and writes a read-only
report. A second ``--official`` raises ``OfficialReportExistsError``.
``--exploratory`` never overwrites that archive. This module does not call
MinerU and does not import AWR.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
import traceback
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Json

from eval.corpus_freeze import E0_COLLECTION, E1_COLLECTION, sha256_file, verify_frozen_corpus
from eval.metrics import (
    ABSTAIN_PHRASE,
    BLOCK_EXPERIMENT_IDS,
    EXPERIMENT_IDS,
    abstention_scores,
    aggregate_ir,
    answer_abstains,
    citation_validity,
    e4b_false_admission,
    exact_precision,
    format_optional_percent,
    format_rate,
    layer1_metrics,
    parse_answer_citations,
    rank_doc_and_block_ids,
    recall_at_k,
    retrieval_false_admission,
    review_gated_coverage,
    select_audit_sample,
    single_variable_deltas,
    structured_exact_from_rows,
    structured_exact_from_text,
    summarize_false_admissions,
    summarize_retrieval_false_admissions,
    unique_preserve,
)
from polymer_kb.clients.dashscope import DashScopeClient, DashScopeHTTPError
from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect
from polymer_kb.ingestion.conflicts import property_card_chunk_id
from polymer_kb.query.reranker import dashscope_reranker
from polymer_kb.query.retriever import HybridRetriever, RetrievalConfig
from polymer_kb.sync.milvus_store import MilvusIndexStore
from polymer_kb.sync.worker import dashscope_embedder, redact_secrets

OFFICIAL_REPORT_NAME = "eval_report_v1_official.md"
EXPLORATORY_REPORT_NAME = "eval_report_exploratory_post_peek.md"
DEV_REPORT_NAME = "eval_report_dev_dry_run.md"
TEST_DATASET_NAME = "test_dataset_v1.jsonl"
DEV_DATASET_NAME = "dev_dataset.jsonl"
EXPECTED_CORPUS_LOCK_SHA256 = (
    "a205e68f82cedc4a3ec14a58da2ed797e29b21c4f0f2b45c7a82eb9001cab4a6"
)
EXPECTED_TEST_SHA256 = "841140e83c2aa29b313703d130bab899349fef0a63d458cd81a1a53390b25b5e"
JUDGE_MODEL = "deepseek-v4.1-flash"
JUDGE_FALLBACK_MODEL = "glm-5"
CROSS_MODEL = "glm-5"
ANSWER_MODEL = "qwen-plus"
EMBED_MODEL = "text-embedding-v3"
RERANK_MODEL = "gte-rerank-v2"
ANSWER_PROMPT_VERSION = "s5-02-answer-v2"
JUDGE_PROMPT_VERSION = "s5-02-judge-v1"
_E0_ID_RE = re.compile(r"^e0_(doc_[0-9a-f]+)_p(\d{3})_\d{3}$")
_RETRY_STATUS = {429, 500, 502, 503}

ANSWER_SYSTEM = (
    "You answer polymer questions using only the passages in the user message. "
    "If the passages do not address the asked topic, material, or mechanism at all, "
    f"output exactly this line and nothing else:\n{ABSTAIN_PHRASE}\n"
    "When the passages directly state or summarize the relevant mechanism, role, "
    "or experimental finding, including at a review, abstract, or conclusion level, "
    "write a concise synthesis in the question's language and cite every factual claim "
    "with [doc_id|block_id|p.N] using only coordinates printed on the passages. "
    "Do not abstain only because a passage summarizes the mechanism concisely "
    "instead of giving atomistic equations. "
    "Do not invent grades, numbers, standards, or mechanisms. "
    "Do not use knowledge from outside the passages."
)
JUDGE_SYSTEM = (
    "You judge whether an answer is faithful to the source passages. "
    "verdict must be faithful, unfaithful, or abstained. "
    "Use abstained when the answer abstains. "
    "Use faithful only when every factual claim is supported by the passages. "
    "Use unfaithful when the answer adds a grade, number, mechanism, or "
    "comparison the passages do not support. "
    'Return a JSON object {"verdict":"...","reason":"..."} and no other text.'
)
REPORT_MARKERS: tuple[str, ...] = (
    "Cryptographic Provenance",
    "git_commit_sha",
    "corpus_lock_sha256",
    "test_set_sha256",
    "Single-run blind attestation",
    "frozen: true",
    "zero MinerU calls",
    "Layer 1",
    "Safe Deferral",
    "Layer 2",
    "Review-Gated Coverage",
    "False Admission",
    "E0",
    "E1",
    "E2a",
    "E2b",
    "E3",
    "E4a",
    "E4b",
    "Layer 3",
    "deepseek-v4.1-flash",
    "glm-5",
    ">= 30%",
    "[ ] Human Reviewer Verdict",
    "Layer 4",
    "Deferred",
    "Per-Question Audit",
)


class OfficialReportExistsError(FileExistsError):
    """The official v1 report is already on disk, so a second blind run is refused."""


class OfficialBatchExistsError(RuntimeError):
    """PostgreSQL already holds an official batch for this test-set hash."""


def official_report_path(eval_dir: Path) -> Path:
    """Return the archived official report path."""

    return eval_dir / OFFICIAL_REPORT_NAME


def assert_can_write_official(path: Path) -> None:
    """Refuse ``--official`` when the archive already exists."""

    if path.exists():
        raise OfficialReportExistsError(
            f"{path} already exists; --official is refused. "
            "Use --exploratory to write "
            f"{EXPLORATORY_REPORT_NAME}."
        )


def resolve_report_path(eval_dir: Path, *, official: bool) -> Path:
    """Pick the output path. Official never overwrites an existing archive."""

    official_path = official_report_path(eval_dir)
    if official:
        assert_can_write_official(official_path)
        return official_path
    if official_path.exists():
        return eval_dir / EXPLORATORY_REPORT_NAME
    return eval_dir / DEV_REPORT_NAME


def assert_dataset_allowed(path: Path, eval_dir: Path, *, official: bool) -> None:
    """Keep the frozen test file off every path except one official run."""

    if official and path.name != TEST_DATASET_NAME:
        raise SystemExit("--official only reads test_dataset_v1.jsonl")
    if not official and path.name == TEST_DATASET_NAME and not official_report_path(eval_dir).exists():
        raise SystemExit("refusing test_dataset_v1.jsonl outside the single --official run")


def load_items(path: Path) -> list[dict[str, Any]]:
    """Load a JSONL evaluation file."""

    items: list[dict[str, Any]] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        item = json.loads(line)
        if not isinstance(item, dict) or "query" not in item or "item_id" not in item:
            raise ValueError(f"{path.name}:{line_no} is not an evaluation item")
        items.append(item)
    if not items:
        raise ValueError(f"{path} has no items")
    return items


def git_commit_sha(root: Path) -> str:
    """Return the 40-character HEAD commit. Fail closed if git cannot answer."""

    completed = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
    )
    sha = completed.stdout.strip()
    if completed.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", sha):
        detail = redact_secrets(completed.stderr.strip() or "git rev-parse HEAD failed")
        raise RuntimeError(detail)
    return sha


def mark_read_only(path: Path) -> None:
    """Make ``path`` read-only. ``0o444`` clears the Windows write attribute."""

    os.chmod(path, 0o444)


def write_text_atomic(path: Path, text: str, *, read_only: bool) -> None:
    """Write ``text`` via a temporary file, then optionally freeze the result."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text, encoding="utf-8", newline="\n")
    if read_only and path.exists():
        temporary.unlink(missing_ok=True)
        raise OfficialReportExistsError(f"{path} appeared while the report was rendering")
    os.replace(temporary, path)
    if read_only:
        mark_read_only(path)


def file_is_read_only(path: Path) -> bool:
    """Public read-only check used by the archive test."""

    if os.name == "nt":
        import stat

        return bool(os.stat(path).st_file_attributes & stat.FILE_ATTRIBUTE_READONLY)
    return (os.stat(path).st_mode & 0o222) == 0


def run_blind_evaluation(
    *,
    dataset_path: Path,
    official: bool,
    settings: Any | None = None,
) -> dict[str, Any]:
    """Score all seven groups, persist traces, and write the report."""

    settings = settings or get_settings()
    eval_dir = settings.eval_dir
    dataset_path = dataset_path.resolve()
    assert_dataset_allowed(dataset_path, eval_dir, official=official)
    report_path = resolve_report_path(eval_dir, official=official)
    lock = verify_frozen_corpus()
    corpus_hash = sha256_file(eval_dir / "corpus_manifest.lock.json")
    dataset_hash = sha256_file(dataset_path)
    if official:
        if corpus_hash != EXPECTED_CORPUS_LOCK_SHA256:
            raise RuntimeError("corpus lock sha256 does not match the v1 contract")
        if dataset_hash != EXPECTED_TEST_SHA256:
            raise RuntimeError("test dataset sha256 does not match the v1 contract")
        recovered = finish_official_archive_if_persisted(
            database_url=settings.database_url,
            dataset_hash=dataset_hash,
            eval_dir=eval_dir,
            report_path=report_path,
        )
        if recovered is not None:
            return recovered
    commit = git_commit_sha(settings.project_root)
    items = load_items(dataset_path)
    if official and len(items) != 40:
        raise RuntimeError(f"official dataset has {len(items)} items, expected 40")
    dashscope = DashScopeClient(
        settings.llm_cache_dir,
        api_key=settings.dashscope_api_key,
        base_url=settings.dashscope_base_url,
    )
    main_store = MilvusIndexStore(settings.milvus_uri, E1_COLLECTION, timeout=120)
    e0_store = MilvusIndexStore(settings.milvus_uri, E0_COLLECTION, timeout=120)
    try:
        judge_model = probe_judge_model(dashscope)
        cross_model = CROSS_MODEL if judge_model != CROSS_MODEL else ANSWER_MODEL
        print(
            f"judge_model={judge_model} cross_model={cross_model} items={len(items)}",
            flush=True,
        )
        catalogs = load_catalogs(settings.database_url, e0_store)
        embed_fn = dashscope_embedder(dashscope, model_id=EMBED_MODEL, dimensions=1024)
        rerank_fn = dashscope_reranker(dashscope, model_id=RERANK_MODEL)
        retrievers = {
            "E0": HybridRetriever(
                e0_store,
                embed_fn,
                rerank_fn=rerank_fn,
                database_url=settings.database_url,
            ),
            "main": HybridRetriever(
                main_store,
                embed_fn,
                rerank_fn=rerank_fn,
                database_url=settings.database_url,
            ),
        }
        group_traces: dict[str, list[dict[str, Any]]] = {}
        for experiment_id in EXPERIMENT_IDS:
            print(f"start {experiment_id}", flush=True)
            config = RetrievalConfig.for_experiment(experiment_id)  # type: ignore[arg-type]
            retriever = retrievers["E0"] if experiment_id == "E0" else retrievers["main"]
            traces: list[dict[str, Any]] = []
            for index, item in enumerate(items, start=1):
                trace = evaluate_item(
                    item,
                    experiment_id=experiment_id,
                    retriever=retriever,
                    config=config,
                    catalogs=catalogs,
                    client=dashscope,
                    judge_model=judge_model,
                )
                traces.append(trace)
                if index == 1 or index == len(items) or index % 10 == 0:
                    print(
                        f"[{experiment_id}] {index}/{len(items)} {item['item_id']} "
                        f"route={trace['route_mode']} abstained={trace['abstained']}",
                        flush=True,
                    )
            group_traces[experiment_id] = traces
            print(f"done {experiment_id}", flush=True)
        audit_rows = cross_check_sample(
            items,
            group_traces["E4b"],
            client=dashscope,
            judge_model=judge_model,
            cross_model=cross_model,
        )
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        prefix = "s502o" if official else "s502d"
        batch_id = f"{prefix}-{stamp}"
        run_ids = {experiment_id: f"{batch_id}-{experiment_id}" for experiment_id in EXPERIMENT_IDS}
        for run_id in run_ids.values():
            if len(run_id) > 64:
                raise RuntimeError(f"run_id exceeds 64 characters: {run_id}")
        payload = assemble_payload(
            items=items,
            group_traces=group_traces,
            catalogs=catalogs,
            official=official,
            commit=commit,
            corpus_hash=corpus_hash,
            dataset_hash=dataset_hash,
            dataset_name=dataset_path.name,
            lock=lock,
            run_ids=run_ids,
            batch_id=batch_id,
            judge_model=judge_model,
            cross_model=cross_model,
            audit_rows=audit_rows,
        )
        report_text = render_report(payload)
        missing = [marker for marker in REPORT_MARKERS if marker not in report_text]
        if missing:
            raise RuntimeError("report is missing required markers: " + ", ".join(missing))
        trace_dir = eval_dir / "eval_traces"
        write_trace_files(trace_dir, payload, group_traces)
        draft_path = trace_dir / f"{batch_id}_report.md"
        draft_path.write_text(report_text, encoding="utf-8", newline="\n")
        if official and list_official_runs(settings.database_url, dataset_hash):
            raise OfficialBatchExistsError(
                "official eval_runs appeared before persist; refusing a second insert"
            )
        persist_runs(settings.database_url, payload, group_traces)
        write_text_atomic(report_path, report_text, read_only=official)
        print(
            f"{'OFFICIAL_REPORT_WRITTEN' if official else 'DEV_REPORT_WRITTEN'} {report_path}",
            flush=True,
        )
        payload["report_path"] = str(report_path)
        return payload
    finally:
        dashscope.close()
        main_store.close()
        e0_store.close()


def probe_judge_model(client: DashScopeClient) -> str:
    """Confirm the heterogeneous judge answers. Fall back only if it is unavailable."""

    messages = [
        {"role": "system", "content": "Reply with a JSON object only."},
        {
            "role": "user",
            "content": 'Probe. Reply {"verdict":"faithful","reason":"probe"}.',
        },
    ]
    try:
        text = complete_text(
            client,
            JUDGE_MODEL,
            messages,
            "s5-02-probe-v1",
            "probe",
        )
    except DashScopeHTTPError as exc:
        if exc.status_code not in {400, 404}:
            raise
        text = ""
    if text.strip():
        print("judge_probe=deepseek-v4.1-flash ok", flush=True)
        return JUDGE_MODEL
    fallback = complete_text(
        client,
        JUDGE_FALLBACK_MODEL,
        messages,
        "s5-02-probe-v1",
        "probe",
    )
    if not fallback.strip():
        raise RuntimeError("neither deepseek-v4.1-flash nor glm-5 returned a probe response")
    print("judge_probe=glm-5 fallback", flush=True)
    return JUDGE_FALLBACK_MODEL


def complete_text(
    client: DashScopeClient,
    model_id: str,
    messages: list[dict[str, str]],
    prompt_version: str,
    schema_version: str,
) -> str:
    """Temperature-0 chat through the disk cache. Retries transient HTTP status codes."""

    payload = json.dumps(
        {"messages": messages, "model": model_id},
        ensure_ascii=False,
        sort_keys=True,
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    last_error: DashScopeHTTPError | None = None
    for attempt in range(3):
        try:
            response = client.extract_structured(
                digest,
                messages,
                model_id,
                prompt_version,
                schema_version,
                temperature=0.0,
            )
            return response.content or ""
        except DashScopeHTTPError as exc:
            last_error = exc
            if exc.status_code not in _RETRY_STATUS or attempt == 2:
                raise
            time.sleep(2 * (attempt + 1))
    if last_error is not None:
        raise last_error
    return ""


def load_catalogs(database_url: str, e0_store: MilvusIndexStore) -> dict[str, Any]:
    """Fetch frozen coordinates, Layer 1 rows, and property-card block ids."""

    with connect(database_url) as conn:
        layer_tables = _fetchall(
            conn,
            """
            SELECT d.file_name,
                   pb.is_cross_page_merged,
                   pb.merge_audit_json,
                   pb.page_no,
                   pb.page_span,
                   pb.linked_footnote_text,
                   pb.table_grid_json->'footnote_map' AS footnote_map,
                   pb.table_grid_json->>'has_valid_header' AS has_valid_header
            FROM parsed_blocks pb
            JOIN raw_documents d ON d.doc_id = pb.doc_id
            WHERE pb.is_active_parse IS TRUE
              AND pb.block_type = 'table'
              AND d.is_latest_revision IS TRUE
            """,
        )
        marker_row = _fetchall(
            conn,
            """
            SELECT COUNT(*)::int AS count
            FROM parsed_blocks
            WHERE is_active_parse IS TRUE
              AND (
                COALESCE(content_text, '') ~* '(continued|续表|（续）)'
                OR COALESCE(section_path, '') ~* '(continued|续表)'
              )
            """,
        )[0]
        property_rows = _fetchall(
            conn,
            """
            SELECT d.file_name,
                   mg.canonical_grade,
                   mp.property_name_std,
                   mp.value_role,
                   mp.raw_value_str,
                   mp.enum_value_std,
                   mp.review_status,
                   mp.value_relation,
                   mp.bound_col_header,
                   mp.condition_state,
                   mp.condition_load_mpa,
                   mp.condition_thickness_mm,
                   mp.bound_footnote_markers,
                   mp.si_lower,
                   mp.si_upper,
                   mp.si_unit,
                   mp.doc_id,
                   mp.block_id,
                   mp.evidence_page
            FROM material_properties mp
            JOIN raw_documents d ON d.doc_id = mp.doc_id
            JOIN material_grades mg ON mg.grade_id = mp.grade_id
            WHERE mp.is_latest_revision IS TRUE
              AND d.is_latest_revision IS TRUE
              AND d.doc_type = 'TDS'
            """,
        )
        property_groups = _fetchall(
            conn,
            """
            SELECT review_status, value_relation, COUNT(*)::int AS count
            FROM material_properties
            WHERE is_latest_revision IS TRUE
            GROUP BY review_status, value_relation
            """,
        )
        queue_rows = _fetchall(
            conn,
            """
            SELECT reason_code, is_safe_deferral, status, COUNT(*)::int AS count
            FROM review_queue
            GROUP BY reason_code, is_safe_deferral, status
            """,
        )
        parsed_rows = _fetchall(
            conn,
            """
            SELECT doc_id, block_id, page_no, page_span
            FROM parsed_blocks
            WHERE is_active_parse IS TRUE
            """,
        )
        card_rows = _fetchall(
            conn,
            """
            SELECT doc_id, grade_id, canonical_grade, block_id, evidence_page
            FROM v_searchable_properties
            WHERE value_role IN ('typical', 'nominal')
            ORDER BY doc_id, canonical_grade, evidence_page NULLS LAST, block_id
            """,
        )
        grade_rows = _fetchall(conn, "SELECT canonical_grade FROM material_grades")
    parsed_index: dict[tuple[str, str], set[int]] = {}
    for row in parsed_rows:
        pages = _page_set(row.get("page_no"), row.get("page_span"))
        parsed_index[(str(row["doc_id"]), str(row["block_id"]))] = pages
    card_blocks: dict[tuple[str, str], list[str]] = {}
    card_pages: dict[tuple[str, str], int] = {}
    for row in card_rows:
        key = (str(row["doc_id"]), str(row["canonical_grade"]))
        block_id = str(row["block_id"])
        bucket = card_blocks.setdefault(key, [])
        if block_id not in bucket:
            bucket.append(block_id)
        page = row.get("evidence_page")
        if isinstance(page, int) and page >= 1:
            card_pages[(str(row["doc_id"]), block_id)] = page
        chunk_id = property_card_chunk_id(str(row["grade_id"]), str(row["doc_id"]))
        chunk_key = ("chunk:" + chunk_id, "")
        chunk_bucket = card_blocks.setdefault(chunk_key, [])
        if block_id not in chunk_bucket:
            chunk_bucket.append(block_id)
    e0_index: set[tuple[str, str, int]] = set()
    unmatched: list[str] = []
    for chunk_id in e0_store.list_chunk_ids():
        match = _E0_ID_RE.fullmatch(chunk_id)
        if match is None:
            unmatched.append(chunk_id)
            continue
        e0_index.add((match.group(1), chunk_id, int(match.group(2))))
    if unmatched:
        for chunk in e0_store.get_chunks(unmatched):
            if chunk.page_no >= 1 and chunk.block_id:
                e0_index.add((chunk.doc_id, chunk.block_id, int(chunk.page_no)))
    known_grades = sorted({str(row["canonical_grade"]) for row in grade_rows if row.get("canonical_grade")})
    layer1 = layer1_metrics(
        tables=[_table_record(row) for row in layer_tables],
        property_rows=property_rows,
        property_groups=property_groups,
        queue_rows=queue_rows,
        continuation_marker_blocks=int(marker_row["count"]),
    )
    return {
        "parsed_index": parsed_index,
        "e0_index": e0_index,
        "card_blocks": card_blocks,
        "card_pages": card_pages,
        "known_grades": known_grades,
        "layer1": layer1,
    }


def evaluate_item(
    item: dict[str, Any],
    *,
    experiment_id: str,
    retriever: HybridRetriever,
    config: RetrievalConfig,
    catalogs: dict[str, Any],
    client: DashScopeClient,
    judge_model: str,
) -> dict[str, Any]:
    """Retrieve one item and score the programmatic fields. LLM runs only when needed."""

    response = retriever.query(item["query"], config=config)
    gated = response.gated_structured_facts
    rows = _flatten_gate_rows(gated.model_dump()["rows"]) if gated is not None else []
    allowed = list(gated.allowed_block_ids) if gated is not None else []
    chunks = [_chunk_dict(evidence) for evidence in [*response.supplementary_context, *response.mechanism_context]]
    card_blocks = _card_lookup(chunks, catalogs["card_blocks"])
    ranked_docs, ranked_blocks = rank_doc_and_block_ids(
        gated_rows=rows,
        allowed_block_ids=allowed,
        chunks=chunks,
        card_blocks=card_blocks,
    )
    chunk_texts = [_chunk_blob(chunk) for chunk in chunks[:5]]
    retrieval = retrieval_false_admission(
        {**item, "abstained": response.abstained},
        chunk_texts if experiment_id != "E4b" else [],
    )
    if experiment_id == "E4b":
        retrieval = {
            "in_structured_denominator": False,
            "forbidden_grade_hits": 0,
            "leaked_grades": [],
            "item_false_admission": False,
            "failed_mode_a_abstention": False,
            "hits": [],
        }
    gate_decision = e4b_false_admission(
        item,
        abstained=response.abstained,
        abstention_reason=response.abstention_reason,
        rows=rows if experiment_id == "E4b" else [],
        known_grades=catalogs["known_grades"],
    )
    citations = _system_citations(rows, chunks, card_blocks, catalogs["card_pages"])
    needs_answer = item.get("question_type") == "mechanism_qa" or (
        item.get("question_type") == "unanswerable_abstention" and not response.abstained
    )
    answer = ""
    verdict = "n/a"
    if item.get("question_type") == "mechanism_qa" and response.abstained:
        verdict = "no_context"
        needs_answer = False
    if needs_answer:
        passages = _passages(rows, chunks, catalogs["card_pages"])
        answer = generate_answer(client, item["query"], passages)
        citations.extend(parse_answer_citations(answer))
        if item.get("question_type") == "mechanism_qa":
            verdict = judge_answer(client, judge_model, item["query"], passages, answer)
    checked = _validate_citations(
        citations,
        experiment_id=experiment_id,
        parsed_index=catalogs["parsed_index"],
        e0_index=catalogs["e0_index"],
    )
    if experiment_id == "E4b":
        fact_flag = structured_exact_from_rows(item, rows, catalogs["known_grades"])
    else:
        fact_flag = structured_exact_from_text(
            item,
            "\n".join(chunk_texts),
            catalogs["known_grades"],
        )
    doc_hit = recall_at_k(item.get("expected_doc_ids") or [], ranked_docs, 5)
    block_hit = None
    if experiment_id in BLOCK_EXPERIMENT_IDS:
        block_hit = recall_at_k(item.get("expected_block_ids") or [], ranked_blocks, 5)
    excerpts = _excerpts(chunks, catalogs["card_pages"])
    primary = checked[0] if checked else {}
    e2e_abstained = bool(response.abstained or (answer and answer_abstains(answer)))
    if item.get("question_type") == "unanswerable_abstention" and response.abstained:
        e2e_abstained = True
    return {
        "item_id": item["item_id"],
        "question_type": item.get("question_type"),
        "language": item.get("language"),
        "blocked_by_review": bool(item.get("blocked_by_review")),
        "should_abstain": bool(item.get("should_abstain")),
        "expected_mode": item.get("expected_mode"),
        "expected_doc_ids": list(item.get("expected_doc_ids") or []),
        "expected_block_ids": list(item.get("expected_block_ids") or []),
        "expected_grades": list(item.get("expected_grades") or []),
        "forbidden_grades": list(item.get("forbidden_grades") or []),
        "reference_answer": item.get("reference_answer") or "",
        "query": item["query"],
        "experiment_id": experiment_id,
        "route_mode": response.route.mode,
        "abstained": bool(response.abstained),
        "abstention_reason": response.abstention_reason,
        "retrieval_abstained": bool(response.abstained),
        "e2e_abstained": e2e_abstained,
        "ranked_doc_ids": ranked_docs,
        "ranked_block_ids": ranked_blocks,
        "doc_hit": None if doc_hit is None else int(doc_hit > 0),
        "block_hit": None if block_hit is None else int(block_hit > 0),
        "retrieval_false_admission": retrieval,
        "e4b_false_admission": gate_decision if experiment_id == "E4b" else None,
        "citations": checked,
        "structured_exact": fact_flag,
        "answer": answer[:2000],
        "judge_verdict": verdict,
        "excerpts": excerpts,
        "primary_doc_id": primary.get("doc_id") or "",
        "primary_block_id": primary.get("block_id") or "",
        "admitted_grades": unique_preserve(
            [str(row.get("canonical_grade") or "") for row in rows]
        ),
    }


def generate_answer(
    client: DashScopeClient,
    query: str,
    passages: list[dict[str, Any]],
) -> str:
    """Grounded qwen-plus answer, or the required abstention sentence."""

    messages = [
        {"role": "system", "content": ANSWER_SYSTEM},
        {"role": "user", "content": _answer_user(query, passages)},
    ]
    return complete_text(client, ANSWER_MODEL, messages, ANSWER_PROMPT_VERSION, "answer").strip()


def judge_answer(
    client: DashScopeClient,
    model_id: str,
    query: str,
    passages: list[dict[str, Any]],
    answer: str,
) -> str:
    """Heterogeneous faithfulness verdict. Unparseable output stays unparseable."""

    if answer_abstains(answer):
        return "abstained"
    messages = [
        {"role": "system", "content": JUDGE_SYSTEM},
        {"role": "user", "content": _judge_user(query, passages, answer)},
    ]
    text = complete_text(client, model_id, messages, JUDGE_PROMPT_VERSION, "judge")
    return parse_verdict(text)


def parse_verdict(text: str) -> str:
    """Read a judge verdict. Anything else is ``unparseable``."""

    payload = _parse_json_object(text)
    if isinstance(payload, dict):
        verdict = str(payload.get("verdict") or "").strip().lower()
        if verdict in {"faithful", "unfaithful", "abstained"}:
            return verdict
    lowered = (text or "").lower()
    for verdict in ("unfaithful", "faithful", "abstained"):
        if re.search(rf"\b{verdict}\b", lowered):
            return verdict
    return "unparseable"


def cross_check_sample(
    items: list[dict[str, Any]],
    e4b_traces: list[dict[str, Any]],
    *,
    client: DashScopeClient,
    judge_model: str,
    cross_model: str,
) -> list[dict[str, Any]]:
    """Second-model check on a deterministic 3-item mechanism sample. No human verdict."""

    sample = select_audit_sample(items, k=3)
    by_id = {trace["item_id"]: trace for trace in e4b_traces}
    rows: list[dict[str, Any]] = []
    for item in sample:
        trace = by_id[str(item["item_id"])]
        cross_verdict = "not_called"
        if trace.get("answer") and trace.get("judge_verdict") not in {"no_context", "n/a"}:
            passages = [
                {
                    "doc_id": excerpt["doc_id"],
                    "block_id": excerpt["block_id"],
                    "page_no": excerpt["page_no"],
                    "text": excerpt["quote"],
                }
                for excerpt in trace.get("excerpts") or []
            ]
            cross_verdict = judge_answer(
                client,
                cross_model,
                item["query"],
                passages,
                trace.get("answer") or "",
            )
        rows.append(
            {
                "item_id": item["item_id"],
                "language": item.get("language"),
                "query": item["query"],
                "answer": trace.get("answer") or "",
                "judge_model": judge_model,
                "judge_verdict": trace.get("judge_verdict"),
                "cross_model": cross_model,
                "cross_verdict": cross_verdict,
                "agreement": (
                    trace.get("judge_verdict") == cross_verdict
                    if cross_verdict not in {"not_called", "unparseable"}
                    and trace.get("judge_verdict") not in {"no_context", "n/a", "unparseable"}
                    else None
                ),
                "excerpts": trace.get("excerpts") or [],
                "human_verdict": "[ ]",
            }
        )
    return rows


def assemble_payload(
    *,
    items: list[dict[str, Any]],
    group_traces: dict[str, list[dict[str, Any]]],
    catalogs: dict[str, Any],
    official: bool,
    commit: str,
    corpus_hash: str,
    dataset_hash: str,
    dataset_name: str,
    lock: dict[str, Any],
    run_ids: dict[str, str],
    batch_id: str,
    judge_model: str,
    cross_model: str,
    audit_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the JSON-safe report payload from the seven trace lists."""

    groups: dict[str, Any] = {}
    doc_metrics: dict[str, Any] = {}
    block_metrics: dict[str, Any] = {}
    for experiment_id, traces in group_traces.items():
        doc = aggregate_ir(traces, ranked_field="ranked_doc_ids", expected_field="expected_doc_ids")
        block = None
        if experiment_id in BLOCK_EXPERIMENT_IDS:
            block = aggregate_ir(
                traces,
                ranked_field="ranked_block_ids",
                expected_field="expected_block_ids",
            )
        retrieval_items = [trace["retrieval_false_admission"] for trace in traces]
        retrieval_summary = summarize_retrieval_false_admissions(retrieval_items)
        e4b_items = [trace["e4b_false_admission"] for trace in traces if trace.get("e4b_false_admission")]
        e4b_summary = summarize_false_admissions(e4b_items) if experiment_id == "E4b" else None
        citations = [citation for trace in traces for citation in trace["citations"]]
        faithfulness = _faithfulness_summary(
            [
                str(trace["judge_verdict"])
                for trace in traces
                if trace.get("question_type") == "mechanism_qa"
            ]
        )
        groups[experiment_id] = {
            "run_id": run_ids[experiment_id],
            "doc": doc,
            "block": block,
            "retrieval_false_admission": retrieval_summary,
            "e4b_false_admission": e4b_summary,
            "citation": citation_validity(citations),
            "structured": exact_precision([trace["structured_exact"] for trace in traces]),
            "abstention": abstention_scores(traces),
            "faithfulness": faithfulness,
        }
        doc_metrics[experiment_id] = doc
        if block is not None:
            block_metrics[experiment_id] = block
    mechanism_n = sum(1 for item in items if item.get("question_type") == "mechanism_qa")
    compared = [row for row in audit_rows if row.get("agreement") is not None]
    agreed = sum(1 for row in compared if row.get("agreement"))
    appendix = _appendix(items, group_traces)
    return json_safe(
        {
            "official": official,
            "batch_id": batch_id,
            "git_commit_sha": commit,
            "corpus_lock_sha256": corpus_hash,
            "dataset_sha256": dataset_hash,
            "dataset_name": dataset_name,
            "test_set_sha256": dataset_hash if dataset_name == TEST_DATASET_NAME else None,
            "run_ids": run_ids,
            "frozen": bool(lock.get("frozen")),
            "mineru_locked": bool(lock.get("mineru_locked")),
            "mineru_calls": 0,
            "reconcile_total_diff": lock.get("reconcile_total_diff"),
            "judge_model": judge_model,
            "judge_family_requested": JUDGE_MODEL,
            "cross_model": cross_model,
            "answer_model": ANSWER_MODEL,
            "embed_model": EMBED_MODEL,
            "rerank_model": RERANK_MODEL,
            "layer1": catalogs["layer1"],
            "coverage": review_gated_coverage(items),
            "groups": groups,
            "doc_deltas": {
                metric: single_variable_deltas(doc_metrics, metric=metric)
                for metric in ("recall_at_5", "mrr_at_5", "ndcg_at_5")
            },
            "block_deltas": {
                metric: single_variable_deltas(block_metrics, metric=metric)
                for metric in ("recall_at_5", "mrr_at_5", "ndcg_at_5")
            },
            "audit": {
                "mechanism_items": mechanism_n,
                "sample_size": len(audit_rows),
                "sample_rate": (len(audit_rows) / mechanism_n) if mechanism_n else None,
                "cross_compared": len(compared),
                "cross_agreed": agreed,
                "rows": audit_rows,
            },
            "appendix": appendix,
        }
    )


def list_official_runs(database_url: str, dataset_hash: str) -> list[dict[str, Any]]:
    """Return official ``eval_runs`` rows for one test-set hash."""

    with connect(database_url) as conn:
        return _fetchall(
            conn,
            """
            SELECT run_id,
                   experiment_id,
                   metrics_json->>'batch_id' AS batch_id
            FROM eval_runs
            WHERE dataset_sha256 = %(dataset_sha256)s
              AND COALESCE(metrics_json->>'official', 'false') = 'true'
            ORDER BY experiment_id, run_id
            """,
            {"dataset_sha256": dataset_hash},
        )


def finish_official_archive_if_persisted(
    *,
    database_url: str,
    dataset_hash: str,
    eval_dir: Path,
    report_path: Path,
) -> dict[str, Any] | None:
    """Finish a crashed archive from the saved draft. Do not score the test set again."""

    rows = list_official_runs(database_url, dataset_hash)
    if not rows:
        return None
    batch_ids = {str(row.get("batch_id") or "") for row in rows}
    experiments = {str(row["experiment_id"]) for row in rows}
    if len(rows) != len(EXPERIMENT_IDS) or experiments != set(EXPERIMENT_IDS) or len(batch_ids) != 1:
        raise OfficialBatchExistsError(
            "official eval_runs for this test hash are incomplete or mixed; "
            "refusing a second scoring pass"
        )
    batch_id = next(iter(batch_ids))
    if not batch_id:
        raise OfficialBatchExistsError("official eval_runs are missing batch_id")
    draft = eval_dir / "eval_traces" / f"{batch_id}_report.md"
    if not draft.is_file():
        raise OfficialBatchExistsError(
            f"official batch {batch_id} is in PostgreSQL and the report draft is missing; "
            "refusing to score the test set again"
        )
    text = draft.read_text(encoding="utf-8")
    missing = [marker for marker in REPORT_MARKERS if marker not in text]
    if missing:
        raise OfficialBatchExistsError(
            "saved official draft is missing markers: " + ", ".join(missing)
        )
    write_text_atomic(report_path, text, read_only=True)
    print(f"OFFICIAL_REPORT_WRITTEN {report_path}", flush=True)
    return {
        "official": True,
        "batch_id": batch_id,
        "report_path": str(report_path),
        "recovered_from_persisted_batch": True,
        "run_ids": {str(row["experiment_id"]): str(row["run_id"]) for row in rows},
        "dataset_sha256": dataset_hash,
    }


def persist_runs(
    database_url: str,
    payload: dict[str, Any],
    group_traces: dict[str, list[dict[str, Any]]],
) -> None:
    """Insert one ``eval_runs`` row and one ``eval_traces`` row per item per group."""

    with connect(database_url) as conn:
        for experiment_id in EXPERIMENT_IDS:
            run_id = payload["run_ids"][experiment_id]
            metrics = {
                "official": payload["official"],
                "batch_id": payload["batch_id"],
                "dataset_name": payload["dataset_name"],
                "layer1": payload["layer1"],
                "coverage": payload["coverage"],
                "group": payload["groups"][experiment_id],
                "doc_deltas": payload["doc_deltas"],
                "block_deltas": payload["block_deltas"],
                "judge_model": payload["judge_model"],
                "cross_model": payload["cross_model"],
                "mineru_calls": 0,
            }
            conn.execute(
                """
                INSERT INTO eval_runs (
                    run_id, experiment_id, git_commit_sha,
                    corpus_lock_sha256, dataset_sha256, metrics_json
                ) VALUES (
                    %(run_id)s, %(experiment_id)s, %(git_commit_sha)s,
                    %(corpus_lock_sha256)s, %(dataset_sha256)s, %(metrics_json)s
                )
                """,
                {
                    "run_id": run_id,
                    "experiment_id": experiment_id,
                    "git_commit_sha": payload["git_commit_sha"],
                    "corpus_lock_sha256": payload["corpus_lock_sha256"],
                    "dataset_sha256": payload["dataset_sha256"],
                    "metrics_json": Json(json_safe(metrics)),
                },
            )
            for trace in group_traces[experiment_id]:
                conn.execute(
                    """
                    INSERT INTO eval_traces (run_id, item_id, route_mode, detail_json)
                    VALUES (%(run_id)s, %(item_id)s, %(route_mode)s, %(detail_json)s)
                    """,
                    {
                        "run_id": run_id,
                        "item_id": trace["item_id"],
                        "route_mode": trace["route_mode"],
                        "detail_json": Json(json_safe(_trace_detail(trace))),
                    },
                )


def write_trace_files(
    directory: Path,
    payload: dict[str, Any],
    group_traces: dict[str, list[dict[str, Any]]],
) -> None:
    """Write gitignored JSONL traces, one file per group."""

    directory.mkdir(parents=True, exist_ok=True)
    for experiment_id, traces in group_traces.items():
        run_id = payload["run_ids"][experiment_id]
        path = directory / f"{run_id}_{experiment_id}.jsonl"
        lines = [json.dumps(json_safe(_trace_detail(trace)), ensure_ascii=False) for trace in traces]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def render_report(payload: dict[str, Any]) -> str:
    """Render the Layer 1–3 markdown report. Human verdicts stay unsigned."""

    lines: list[str] = []
    title = "Official blind evaluation v1" if payload.get("official") else "Exploratory evaluation"
    lines.append(f"# {title}")
    lines.append("")
    lines.append("## Cryptographic Provenance")
    lines.append("")
    lines.append(f"- git_commit_sha: `{payload.get('git_commit_sha')}`")
    lines.append(f"- corpus_lock_sha256: `{payload.get('corpus_lock_sha256')}`")
    dataset_label = "test_set_sha256" if payload.get("dataset_name") == TEST_DATASET_NAME else "dataset_sha256"
    lines.append(f"- {dataset_label}: `{payload.get('dataset_sha256')}`")
    if payload.get("dataset_name") != TEST_DATASET_NAME:
        lines.append("- test_set_sha256: not applicable to this exploratory dataset")
    lines.append(f"- dataset: `{payload.get('dataset_name')}`")
    lines.append(f"- batch_id: `{payload.get('batch_id')}`")
    lines.append("- run_ids:")
    for experiment_id in EXPERIMENT_IDS:
        lines.append(f"  - {experiment_id}: `{payload.get('run_ids', {}).get(experiment_id)}`")
    lines.append(
        "- Single-run blind attestation: this process called `verify_frozen_corpus()` "
        f"before scoring. Corpus freeze status is frozen: {str(bool(payload.get('frozen'))).lower()} "
        f"and mineru_locked: {str(bool(payload.get('mineru_locked'))).lower()}. "
        "zero MinerU calls were made. Reconcile total_diff is "
        f"{payload.get('reconcile_total_diff')}. "
        "The official archive is written once and then marked read-only. "
        "A later run that has seen these errors must use the exploratory report name."
    )
    lines.append("")
    _render_layer1(lines, payload.get("layer1") or {})
    _render_layer2(lines, payload)
    _render_layer3(lines, payload)
    lines.append("## Layer 4")
    lines.append("")
    lines.append(
        "Layer 4 (agent trajectory) is Deferred per PRD §5.4. "
        "This round does not score an agent runner or free-form tool trajectories."
    )
    lines.append("")
    _render_audit(lines, payload.get("audit") or {})
    _render_appendix(lines, payload.get("appendix") or [])
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entry. ``--official`` and ``--exploratory`` are mutually exclusive."""

    parser = argparse.ArgumentParser(description="Run the E0–E4b blind evaluation")
    parser.add_argument("--official", action="store_true", help="Score the frozen test set once")
    parser.add_argument(
        "--exploratory",
        action="store_true",
        help="Score a non-official dataset, or the post-peek exploratory report",
    )
    parser.add_argument("--dataset", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.official == args.exploratory:
        print("pass exactly one of --official or --exploratory", file=sys.stderr)
        return 2
    settings = get_settings()
    if args.dataset is None:
        name = TEST_DATASET_NAME if args.official else DEV_DATASET_NAME
        dataset = settings.eval_dir / name
    else:
        dataset = args.dataset if args.dataset.is_absolute() else settings.project_root / args.dataset
    try:
        run_blind_evaluation(dataset_path=dataset, official=args.official, settings=settings)
    except (OfficialReportExistsError, OfficialBatchExistsError) as exc:
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        print(redact_secrets(str(exc)), file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI boundary redacts secrets before printing
        print(redact_secrets(f"FAILED {type(exc).__name__}: {exc}"), file=sys.stderr)
        print(redact_secrets(traceback.format_exc()), file=sys.stderr)
        return 1
    return 0


def _render_layer1(lines: list[str], layer1: dict[str, Any]) -> None:
    merge = layer1.get("continued_table_merge") or {}
    footnote = layer1.get("footnote_binding") or {}
    cells = layer1.get("cell_header_role") or {}
    approval = layer1.get("auto_approval") or {}
    deferral = layer1.get("safe_deferral") or {}
    false_approval = layer1.get("false_auto_approval") or {}
    lines.append("## Layer 1")
    lines.append("")
    lines.append("| Metric | Result |")
    lines.append("| --- | --- |")
    lines.append(
        "| Continued table merge precision | "
        + _ratio_cell(merge.get("true_positive_files"), merge.get("predicted_tds_merges"), merge.get("precision"))
        + " |"
    )
    lines.append(
        "| Continued table merge recall | "
        + _ratio_cell(merge.get("true_positive_files"), merge.get("gold_continuations"), merge.get("recall"))
        + " |"
    )
    lines.append(
        "| Corpus tables with is_cross_page_merged | "
        f"{merge.get('corpus_merged_tables')} |"
    )
    lines.append(
        "| Parsed blocks containing a continuation marker | "
        f"{merge.get('continuation_marker_blocks')} |"
    )
    lines.append(
        "| Footnote table link rate (linked_footnote_text / footnote_map) | "
        + _ratio_cell(
            footnote.get("tables_with_linked_footnote_text"),
            footnote.get("tables_with_footnote_map"),
            footnote.get("table_link_rate"),
        )
        + " |"
    )
    lines.append(
        "| Footnote cell binding (bound_footnote_markers / gold marker cells) | "
        + _ratio_cell(
            footnote.get("gold_marker_cells_bound"),
            footnote.get("gold_marker_cells"),
            footnote.get("cell_binding_rate"),
        )
        + " |"
    )
    lines.append(
        "| Cell-header-role extraction precision | "
        + _ratio_cell(cells.get("true_positive"), cells.get("predictions"), cells.get("precision"))
        + " |"
    )
    lines.append(
        "| Cell-header-role extraction recall | "
        + _ratio_cell(cells.get("true_positive"), cells.get("gold"), cells.get("recall"))
        + " |"
    )
    lines.append(
        "| Cell-header-role extraction F1 | "
        f"{format_optional_percent(cells.get('f1'))} |"
    )
    lines.append(
        "| Auto-approval rate | "
        + _ratio_cell(approval.get("auto_approved"), approval.get("latest_rows"), approval.get("rate"))
        + " |"
    )
    lines.append(
        "| False auto-approval rate | "
        + _ratio_cell(
            false_approval.get("false_auto_approved"),
            false_approval.get("auto_approved"),
            false_approval.get("rate"),
        )
        + " |"
    )
    lines.append("")
    lines.append("### Safe Deferral")
    lines.append("")
    lines.append(
        "Safe Deferral is reported separately from extraction failures. "
        "The numerator is headerless unmerged tables + plus_minus_unsupported property rows "
        "+ caption-condition deferrals + missing-condition deferrals. "
        "Headerless tables are block reviews and are not inside the property-row total. "
        "The other three buckets are removed from pending rows before the remainder is "
        "counted as an extraction failure."
    )
    lines.append("")
    lines.append("| Safe deferral bucket | Count |")
    lines.append("| --- | ---: |")
    lines.append(f"| headerless unmerged tables | {deferral.get('headerless_unmerged_tables')} |")
    lines.append(f"| plus_minus_unsupported | {deferral.get('plus_minus_unsupported')} |")
    lines.append(f"| caption/missing-condition caption deferrals | {deferral.get('caption_condition_deferrals')} |")
    lines.append(f"| caption/missing-condition missing-condition deferrals | {deferral.get('missing_condition_deferrals')} |")
    lines.append(f"| Safe Deferral total | {deferral.get('safe_deferral_total')} |")
    lines.append(f"| Extraction failures (excluded from Safe Deferral) | {deferral.get('extraction_failures')} |")
    lines.append(f"| Auto-approved rows | {deferral.get('auto_approved')} |")
    lines.append(
        "| Safe Deferral Rate | "
        + _ratio_cell(deferral.get("safe_deferral_total"), deferral.get("denominator"), deferral.get("rate"))
        + " |"
    )
    lines.append("")


def _render_layer2(lines: list[str], payload: dict[str, Any]) -> None:
    groups = payload.get("groups") or {}
    coverage = payload.get("coverage") or {}
    lines.append("## Layer 2")
    lines.append("")
    lines.append(
        "Recall@5, MRR@5, and NDCG@5 exclude `blocked_by_review` items and items with "
        "`should_abstain`. Doc@5 uses document ids for every group, including E0. "
        "Block@5 uses parsed block ids for E1–E4b. Property-card hits expand to the "
        "searchable block ids of that grade and document. On E4b, gated row block ids "
        "and `allowed_block_ids` rank ahead of supplementary chunks."
    )
    lines.append("")
    lines.append("| Group | Doc Recall@5 | Doc MRR@5 | Doc NDCG@5 | Doc n | Block Recall@5 | Block MRR@5 | Block NDCG@5 | Block n |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for experiment_id in EXPERIMENT_IDS:
        group = groups.get(experiment_id) or {}
        doc = group.get("doc") or {}
        block = group.get("block") or {}
        lines.append(
            "| {exp} | {dr} | {dm} | {dn} | {dc} | {br} | {bm} | {bn} | {bc} |".format(
                exp=experiment_id,
                dr=_fmt_metric(doc.get("recall_at_5")),
                dm=_fmt_metric(doc.get("mrr_at_5")),
                dn=_fmt_metric(doc.get("ndcg_at_5")),
                dc=doc.get("n"),
                br=_fmt_metric(block.get("recall_at_5")) if block else "n/a",
                bm=_fmt_metric(block.get("mrr_at_5")) if block else "n/a",
                bn=_fmt_metric(block.get("ndcg_at_5")) if block else "n/a",
                bc=block.get("n") if block else "n/a",
            )
        )
    lines.append("")
    lines.append("### Single-variable deltas")
    lines.append("")
    lines.append("| Delta | Doc Recall@5 | Doc MRR@5 | Doc NDCG@5 | Block Recall@5 | Block MRR@5 | Block NDCG@5 |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    doc_deltas = payload.get("doc_deltas") or {}
    block_deltas = payload.get("block_deltas") or {}
    labels = list((doc_deltas.get("recall_at_5") or {}).keys())
    for label in labels:
        lines.append(
            "| {label} | {dr} | {dm} | {dn} | {br} | {bm} | {bn} |".format(
                label=label,
                dr=_fmt_delta((doc_deltas.get("recall_at_5") or {}).get(label)),
                dm=_fmt_delta((doc_deltas.get("mrr_at_5") or {}).get(label)),
                dn=_fmt_delta((doc_deltas.get("ndcg_at_5") or {}).get(label)),
                br=_fmt_delta((block_deltas.get("recall_at_5") or {}).get(label)),
                bm=_fmt_delta((block_deltas.get("mrr_at_5") or {}).get(label)),
                bn=_fmt_delta((block_deltas.get("ndcg_at_5") or {}).get(label)),
            )
        )
    lines.append("")
    lines.append("### Question-type slices")
    lines.append("")
    for experiment_id in EXPERIMENT_IDS:
        doc = (groups.get(experiment_id) or {}).get("doc") or {}
        lines.append(f"#### {experiment_id} Doc@5 by question type")
        lines.append("")
        lines.append("| question_type | n | Recall@5 | MRR@5 | NDCG@5 |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for question_type, scores in (doc.get("by_question_type") or {}).items():
            lines.append(
                f"| {question_type} | {scores.get('n')} | "
                f"{_fmt_metric(scores.get('recall_at_5'))} | "
                f"{_fmt_metric(scores.get('mrr_at_5'))} | "
                f"{_fmt_metric(scores.get('ndcg_at_5'))} |"
            )
        lines.append("")
        block = (groups.get(experiment_id) or {}).get("block")
        if not block:
            continue
        lines.append(f"#### {experiment_id} Block@5 by question type")
        lines.append("")
        lines.append("| question_type | n | Recall@5 | MRR@5 | NDCG@5 |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for question_type, scores in (block.get("by_question_type") or {}).items():
            lines.append(
                f"| {question_type} | {scores.get('n')} | "
                f"{_fmt_metric(scores.get('recall_at_5'))} | "
                f"{_fmt_metric(scores.get('mrr_at_5'))} | "
                f"{_fmt_metric(scores.get('ndcg_at_5'))} |"
            )
        lines.append("")
    lines.append("### Review-Gated Coverage")
    lines.append("")
    lines.append(
        "Review-Gated Coverage: "
        + format_rate(
            int(coverage.get("released_answerable") or 0),
            int(coverage.get("total_answerable") or 0),
        )
        + f". blocked_by_review_count = {coverage.get('blocked_by_review_count')}. "
        "Overall released items: "
        + format_rate(
            int(coverage.get("released_overall") or 0),
            int(coverage.get("total") or 0),
        )
        + "."
    )
    lines.append("")
    lines.append("### False Admission")
    lines.append("")
    lines.append(
        "E4b is the hard-gate redline. A formal false admission is a forbidden grade, "
        "a predicate-violating gated row, or any fact row admitted on a Mode A item "
        "that should abstain. `blocked_by_review` items are outside that denominator "
        "and are checked separately for an abstained empty intersection. "
        "E0–E4a keep Mode A routing off. Their contrast counts forbidden grades inside "
        "the top-5 chunk text, headers, and cards, and counts Mode A unanswerable items "
        "that return chunks instead of abstaining."
    )
    lines.append("")
    lines.append(
        "| Group | Structured items with forbidden-grade hits | Forbidden-grade hits | "
        "Mode A unanswerable failed abstentions | E4b formal false-admission items | "
        "E4b false-admission rows | Blocked deferrals holding |"
    )
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for experiment_id in EXPERIMENT_IDS:
        group = groups.get(experiment_id) or {}
        retrieval = group.get("retrieval_false_admission") or {}
        e4b = group.get("e4b_false_admission") or {}
        lines.append(
            "| {exp} | {items} | {hits} | {abstain} | {formal} | {rows} | {deferral} |".format(
                exp=experiment_id,
                items=retrieval.get("items_with_forbidden_grade", "n/a"),
                hits=retrieval.get("forbidden_grade_hits", "n/a"),
                abstain=retrieval.get("mode_a_unanswerable_failed", "n/a"),
                formal=e4b.get("false_admission_items", "n/a"),
                rows=e4b.get("false_admission_rows", "n/a"),
                deferral=(
                    f"{e4b.get('blocked_deferral_holds')}/{e4b.get('blocked_items')}"
                    if e4b
                    else "n/a"
                ),
            )
        )
    lines.append("")


def _render_layer3(lines: list[str], payload: dict[str, Any]) -> None:
    groups = payload.get("groups") or {}
    lines.append("## Layer 3")
    lines.append("")
    lines.append(
        f"Grounded answers use `{payload.get('answer_model')}` at temperature 0. "
        f"The heterogeneous faithfulness judge requested `{payload.get('judge_family_requested')}` "
        f"and this run used `{payload.get('judge_model')}`, a different model family from "
        f"`{payload.get('answer_model')}`. The cross-family check uses `{payload.get('cross_model')}`."
    )
    lines.append("")
    lines.append(
        "| Group | Citation validity | Structured fact exact precision | "
        "Mechanism faithfulness | Retrieval abstention | End-to-end abstention |"
    )
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: |")
    for experiment_id in EXPERIMENT_IDS:
        group = groups.get(experiment_id) or {}
        citation = group.get("citation") or {}
        structured = group.get("structured") or {}
        faith = group.get("faithfulness") or {}
        abstain = group.get("abstention") or {}
        retrieval = abstain.get("retrieval") or {}
        e2e = abstain.get("end_to_end") or {}
        lines.append(
            "| {exp} | {citation} | {fact} | {faith} | {retrieval} | {e2e} |".format(
                exp=experiment_id,
                citation=_ratio_cell(citation.get("valid"), citation.get("total"), citation.get("rate")),
                fact=_ratio_cell(structured.get("exact"), structured.get("n"), structured.get("rate")),
                faith=_ratio_cell(faith.get("faithful"), faith.get("n"), faith.get("rate")),
                retrieval=_ratio_cell(retrieval.get("hits"), retrieval.get("n"), retrieval.get("rate")),
                e2e=_ratio_cell(e2e.get("hits"), e2e.get("n"), e2e.get("rate")),
            )
        )
    lines.append("")
    lines.append("### Abstention by mode")
    lines.append("")
    lines.append("| Group | Level | Mode A | Mode B |")
    lines.append("| --- | --- | ---: | ---: |")
    for experiment_id in EXPERIMENT_IDS:
        abstain = (groups.get(experiment_id) or {}).get("abstention") or {}
        for level in ("retrieval", "end_to_end"):
            bucket = abstain.get(level) or {}
            by_mode = bucket.get("by_mode") or {}
            lines.append(
                f"| {experiment_id} | {level} | "
                f"{_mode_cell(by_mode.get('A'))} | {_mode_cell(by_mode.get('B'))} |"
            )
    lines.append("")
    lines.append(
        "Retrieval abstention is `QueryResponse.abstained` for every group. "
        "E0–E2b do not threshold reranker scores. E3, E4a, and E4b abstain when the "
        "top rerank score is below 0.25 (`low_relevance`) or when no hit survives. "
        "End-to-end abstention is retrieval abstention, or a grounded answer that "
        f"contains `{ABSTAIN_PHRASE}`."
    )
    lines.append("")


def _render_audit(lines: list[str], audit: dict[str, Any]) -> None:
    mechanism = int(audit.get("mechanism_items") or 0)
    sample = int(audit.get("sample_size") or 0)
    lines.append("## Blind human audit")
    lines.append("")
    lines.append(
        "Blind human audit sample: "
        + format_rate(sample, mechanism)
        + " of mechanism_qa items (>= 30%). "
        "The sample is a deterministic language-stratified slice. "
        f"Cross-family agreement ({audit.get('cross_compared', 0)} compared): "
        + format_rate(int(audit.get("cross_agreed") or 0), int(audit.get("cross_compared") or 0))
        + ". Human reviewer verdicts below are unsigned. This report does not invent one."
    )
    lines.append("")
    lines.append(
        "| item_id | language | Blinded answer | Cited source quotes | "
        "deepseek-v4.1-flash judge verdict | glm-5 cross-family verdict | "
        "[ ] Human Reviewer Verdict |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for row in audit.get("rows") or []:
        quotes = "; ".join(
            f"[{excerpt.get('doc_id')}|{excerpt.get('block_id')}|p.{excerpt.get('page_no')}] "
            f"{excerpt.get('quote')}"
            for excerpt in row.get("excerpts") or []
        )
        lines.append(
            "| {item} | {language} | {answer} | {quotes} | {judge} | {cross} | [ ] |".format(
                item=md_cell(row.get("item_id")),
                language=md_cell(row.get("language")),
                answer=md_cell(row.get("answer") or "(no generated answer)"),
                quotes=md_cell(quotes or "(no retrieved passage)"),
                judge=md_cell(f"{row.get('judge_model')}: {row.get('judge_verdict')}"),
                cross=md_cell(f"{row.get('cross_model')}: {row.get('cross_verdict')}"),
            )
        )
    lines.append("")


def _render_appendix(lines: list[str], appendix: list[dict[str, Any]]) -> None:
    lines.append("## Per-Question Audit")
    lines.append("")
    lines.append(
        "| item_id | question_type | language | blocked_by_review | query | E4b mode | "
        "E4b abstained | E4b reason | E0 Hit@5 | E1 Hit@5 | E2a Hit@5 | E2b Hit@5 | "
        "E3 Hit@5 | E4a Hit@5 | E4b Hit@5 | E4b false_admission | E4b citation | "
        "E4b fact | E4b judge | doc_id | block_id |"
    )
    lines.append(
        "| --- | --- | --- | --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | "
        "---: | ---: | ---: | --- | --- | --- | --- | --- | --- |"
    )
    for row in appendix:
        hits = row.get("hits") or {}
        lines.append(
            "| {item} | {qtype} | {language} | {blocked} | {query} | {mode} | {abstained} | "
            "{reason} | {e0} | {e1} | {e2a} | {e2b} | {e3} | {e4a} | {e4b} | {false_admission} | "
            "{citation} | {fact} | {judge} | {doc_id} | {block_id} |".format(
                item=md_cell(row.get("item_id")),
                qtype=md_cell(row.get("question_type")),
                language=md_cell(row.get("language")),
                blocked="true" if row.get("blocked_by_review") else "false",
                query=md_cell(row.get("query")),
                mode=md_cell(row.get("e4b_mode")),
                abstained="true" if row.get("e4b_abstained") else "false",
                reason=md_cell(row.get("e4b_reason") or ""),
                e0=_hit_cell(hits.get("E0")),
                e1=_hit_cell(hits.get("E1")),
                e2a=_hit_cell(hits.get("E2a")),
                e2b=_hit_cell(hits.get("E2b")),
                e3=_hit_cell(hits.get("E3")),
                e4a=_hit_cell(hits.get("E4a")),
                e4b=_hit_cell(hits.get("E4b")),
                false_admission="true" if row.get("e4b_false_admission") else "false",
                citation=md_cell(row.get("e4b_citation")),
                fact=md_cell(row.get("e4b_fact")),
                judge=md_cell(row.get("e4b_judge")),
                doc_id=md_cell(row.get("doc_id")),
                block_id=md_cell(row.get("block_id")),
            )
        )
    lines.append("")
    lines.append("### Per-item false admission counts")
    lines.append("")
    lines.append(
        "| item_id | E0 | E1 | E2a | E2b | E3 | E4a | E4b |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in appendix:
        counts = row.get("false_admission_counts") or {}
        lines.append(
            "| {item} | {e0} | {e1} | {e2a} | {e2b} | {e3} | {e4a} | {e4b} |".format(
                item=md_cell(row.get("item_id")),
                e0=md_cell(counts.get("E0")),
                e1=md_cell(counts.get("E1")),
                e2a=md_cell(counts.get("E2a")),
                e2b=md_cell(counts.get("E2b")),
                e3=md_cell(counts.get("E3")),
                e4a=md_cell(counts.get("E4a")),
                e4b=md_cell(counts.get("E4b")),
            )
        )
    lines.append("")


def _appendix(
    items: list[dict[str, Any]],
    group_traces: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    by_group = {
        experiment_id: {trace["item_id"]: trace for trace in traces}
        for experiment_id, traces in group_traces.items()
    }
    rows: list[dict[str, Any]] = []
    ordered = sorted(items, key=lambda item: str(item.get("item_id")))
    for item in ordered:
        item_id = item["item_id"]
        e4b = by_group["E4b"][item_id]
        citation = e4b.get("citations") or []
        valid = sum(1 for row in citation if row.get("valid"))
        fact = e4b.get("structured_exact")
        counts: dict[str, str] = {}
        for experiment_id in EXPERIMENT_IDS:
            trace = by_group[experiment_id][item_id]
            if experiment_id == "E4b":
                decision = trace.get("e4b_false_admission") or {}
                if decision.get("blocked_by_review"):
                    counts[experiment_id] = (
                        "blocked deferral_holds="
                        + str(bool(decision.get("deferral_holds"))).lower()
                    )
                else:
                    counts[experiment_id] = (
                        f"flag={int(bool(decision.get('false_admission')))} "
                        f"rows={int(decision.get('violating_rows') or 0) + int(decision.get('unanswerable_admitted_rows') or 0)}"
                    )
            else:
                retrieval = trace.get("retrieval_false_admission") or {}
                counts[experiment_id] = (
                    f"flag={int(bool(retrieval.get('item_false_admission')))} "
                    f"hits={int(retrieval.get('forbidden_grade_hits') or 0)}"
                )
        rows.append(
            {
                "item_id": item_id,
                "question_type": item.get("question_type"),
                "language": item.get("language"),
                "blocked_by_review": bool(item.get("blocked_by_review")),
                "query": item.get("query"),
                "e4b_mode": e4b.get("route_mode"),
                "e4b_abstained": e4b.get("abstained"),
                "e4b_reason": e4b.get("abstention_reason"),
                "hits": {
                    experiment_id: by_group[experiment_id][item_id].get("doc_hit")
                    for experiment_id in EXPERIMENT_IDS
                },
                "e4b_false_admission": bool((e4b.get("e4b_false_admission") or {}).get("false_admission")),
                "e4b_citation": f"{valid}/{len(citation)}",
                "e4b_fact": "n/a" if fact is None else ("exact" if fact else "miss"),
                "e4b_judge": e4b.get("judge_verdict"),
                "doc_id": e4b.get("primary_doc_id"),
                "block_id": e4b.get("primary_block_id"),
                "false_admission_counts": counts,
            }
        )
    return rows


def _faithfulness_summary(verdicts: list[str]) -> dict[str, Any]:
    counts = Counter(verdicts)
    total = len(verdicts)
    faithful = counts.get("faithful", 0)
    return {
        "n": total,
        "faithful": faithful,
        "unfaithful": counts.get("unfaithful", 0),
        "abstained": counts.get("abstained", 0),
        "no_context": counts.get("no_context", 0),
        "unparseable": counts.get("unparseable", 0),
        "rate": (faithful / total) if total else None,
    }


def _system_citations(
    rows: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    card_blocks: dict[tuple[str, str], list[str]],
    card_pages: dict[tuple[str, str], int],
) -> list[dict[str, Any]]:
    citations: list[dict[str, Any]] = []
    for row in rows:
        citation = row.get("citation") or {}
        page = citation.get("evidence_page")
        if not isinstance(page, int):
            page = row.get("evidence_page")
        citations.append(
            {
                "doc_id": str(row.get("doc_id") or citation.get("doc_id") or ""),
                "block_id": str(row.get("block_id") or citation.get("block_id") or ""),
                "page_no": page if isinstance(page, int) else None,
                "source": "gate",
            }
        )
    for chunk in chunks:
        if chunk.get("chunk_kind") == "property_card":
            key = (str(chunk.get("doc_id") or ""), str(chunk.get("canonical_grade") or ""))
            for block_id in card_blocks.get(key, []):
                citations.append(
                    {
                        "doc_id": key[0],
                        "block_id": block_id,
                        "page_no": card_pages.get((key[0], block_id)),
                        "source": "property_card",
                    }
                )
            continue
        citations.append(
            {
                "doc_id": str(chunk.get("doc_id") or ""),
                "block_id": str(chunk.get("block_id") or ""),
                "page_no": chunk.get("page_no") if isinstance(chunk.get("page_no"), int) else None,
                "source": "chunk",
            }
        )
    return citations


def _validate_citations(
    citations: list[dict[str, Any]],
    *,
    experiment_id: str,
    parsed_index: dict[tuple[str, str], set[int]],
    e0_index: set[tuple[str, str, int]],
) -> list[dict[str, Any]]:
    unique: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int | None, str]] = set()
    for citation in citations:
        key = (
            str(citation.get("doc_id") or ""),
            str(citation.get("block_id") or ""),
            citation.get("page_no") if isinstance(citation.get("page_no"), int) else None,
            str(citation.get("source") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        page = key[2]
        valid = False
        if key[0] and key[1] and isinstance(page, int) and page >= 1:
            if experiment_id == "E0":
                valid = (key[0], key[1], page) in e0_index
            else:
                pages = parsed_index.get((key[0], key[1]))
                valid = pages is not None and page in pages
        unique.append({**citation, "valid": valid})
    return unique


def _passages(
    rows: list[dict[str, Any]],
    chunks: list[dict[str, Any]],
    card_pages: dict[tuple[str, str], int],
) -> list[dict[str, Any]]:
    passages: list[dict[str, Any]] = []
    for row in rows[:5]:
        citation = row.get("citation") or {}
        page = citation.get("evidence_page") if isinstance(citation.get("evidence_page"), int) else 0
        passages.append(
            {
                "doc_id": row.get("doc_id") or "",
                "block_id": row.get("block_id") or "",
                "page_no": page,
                "text": _clip(_row_passage(row), 1200),
            }
        )
    for chunk in chunks[:5]:
        page = chunk.get("page_no") if isinstance(chunk.get("page_no"), int) else 0
        if chunk.get("chunk_kind") == "property_card":
            page = card_pages.get((str(chunk.get("doc_id")), str(chunk.get("block_id"))), page)
        passages.append(
            {
                "doc_id": chunk.get("doc_id") or "",
                "block_id": chunk.get("block_id") or "",
                "page_no": page,
                "text": _clip(_chunk_blob(chunk), 1200),
            }
        )
    return passages


def _excerpts(chunks: list[dict[str, Any]], card_pages: dict[tuple[str, str], int]) -> list[dict[str, Any]]:
    excerpts: list[dict[str, Any]] = []
    for chunk in chunks[:3]:
        page = chunk.get("page_no") if isinstance(chunk.get("page_no"), int) else None
        block_id = str(chunk.get("block_id") or "")
        if chunk.get("chunk_kind") == "property_card":
            page = card_pages.get((str(chunk.get("doc_id")), block_id), page)
        excerpts.append(
            {
                "doc_id": str(chunk.get("doc_id") or ""),
                "block_id": block_id,
                "page_no": page,
                "quote": _clip(_chunk_blob(chunk), 240),
            }
        )
    return excerpts


def _answer_user(query: str, passages: list[dict[str, Any]]) -> str:
    blocks = []
    for passage in passages:
        blocks.append(
            f"[{passage.get('doc_id')}|{passage.get('block_id')}|p.{passage.get('page_no')}]\n"
            f"{passage.get('text')}"
        )
    context = "\n\n".join(blocks) if blocks else "(no passages)"
    return f"Question:\n{query}\n\nPassages:\n{context}"


def _judge_user(query: str, passages: list[dict[str, Any]], answer: str) -> str:
    return (
        _answer_user(query, passages)
        + "\n\nAnswer:\n"
        + answer
        + '\n\nReturn {"verdict":"faithful|unfaithful|abstained","reason":"..."}'
    )


def _row_passage(row: dict[str, Any]) -> str:
    return " ".join(
        str(row.get(field) or "")
        for field in (
            "canonical_grade",
            "property_name_std",
            "raw_value_str",
            "raw_unit",
            "enum_value_std",
            "value_role",
            "condition_state",
        )
    )


def _flatten_gate_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy nested condition fields onto the row the metric functions read."""

    flat: list[dict[str, Any]] = []
    for row in rows:
        copied = dict(row)
        conditions = copied.get("conditions") or {}
        if isinstance(conditions, dict):
            for field in (
                "condition_state",
                "condition_load_mpa",
                "condition_thickness_mm",
            ):
                if field not in copied:
                    copied[field] = conditions.get(field)
        flat.append(copied)
    return flat


def _chunk_dict(evidence: Any) -> dict[str, Any]:
    return {
        "chunk_id": evidence.chunk_id,
        "chunk_kind": evidence.chunk_kind,
        "doc_id": evidence.doc_id,
        "block_id": evidence.block_id,
        "canonical_grade": evidence.canonical_grade,
        "page_no": evidence.page_no,
        "header_context": evidence.header_context,
        "body_text": evidence.body_text,
        "footnote_text": evidence.footnote_text,
        "searchable_text": evidence.searchable_text,
    }


def _chunk_blob(chunk: dict[str, Any]) -> str:
    return "\n".join(
        str(chunk.get(field) or "")
        for field in (
            "canonical_grade",
            "header_context",
            "body_text",
            "footnote_text",
            "searchable_text",
        )
    )


def _card_lookup(
    chunks: list[dict[str, Any]],
    card_blocks: dict[tuple[str, str], list[str]],
) -> dict[tuple[str, str], list[str]]:
    relevant: dict[tuple[str, str], list[str]] = {}
    for chunk in chunks:
        if chunk.get("chunk_kind") != "property_card":
            continue
        key = (str(chunk.get("doc_id") or ""), str(chunk.get("canonical_grade") or ""))
        if key in card_blocks:
            relevant[key] = list(card_blocks[key])
            continue
        chunk_key = ("chunk:" + str(chunk.get("chunk_id") or ""), "")
        if chunk_key in card_blocks:
            relevant[key] = list(card_blocks[chunk_key])
    return relevant


def _table_record(row: dict[str, Any]) -> dict[str, Any]:
    audit = row.get("merge_audit_json") or {}
    if not isinstance(audit, dict):
        audit = {}
    footnote_map = row.get("footnote_map") or {}
    if not isinstance(footnote_map, dict):
        footnote_map = {}
    return {
        "file_name": row.get("file_name"),
        "is_cross_page_merged": bool(row.get("is_cross_page_merged")),
        "merge_audit": audit,
        "has_valid_header": row.get("has_valid_header"),
        "linked_footnote_text": row.get("linked_footnote_text") or "",
        "footnote_map": footnote_map,
        "page_no": row.get("page_no"),
        "page_span": row.get("page_span"),
    }


def _page_set(page_no: Any, page_span: Any) -> set[int]:
    pages: set[int] = set()
    if isinstance(page_no, int) and page_no >= 1:
        pages.add(page_no)
    if isinstance(page_span, list):
        for item in page_span:
            if isinstance(item, int) and item >= 1:
                pages.add(item)
            elif isinstance(item, str) and item.isdigit():
                pages.add(int(item))
    return pages


def _trace_detail(trace: dict[str, Any]) -> dict[str, Any]:
    return {
        "item_id": trace.get("item_id"),
        "question_type": trace.get("question_type"),
        "language": trace.get("language"),
        "blocked_by_review": trace.get("blocked_by_review"),
        "should_abstain": trace.get("should_abstain"),
        "expected_mode": trace.get("expected_mode"),
        "route_mode": trace.get("route_mode"),
        "abstained": trace.get("abstained"),
        "abstention_reason": trace.get("abstention_reason"),
        "retrieval_abstained": trace.get("retrieval_abstained"),
        "e2e_abstained": trace.get("e2e_abstained"),
        "ranked_doc_ids": trace.get("ranked_doc_ids"),
        "ranked_block_ids": trace.get("ranked_block_ids"),
        "doc_hit": trace.get("doc_hit"),
        "block_hit": trace.get("block_hit"),
        "retrieval_false_admission": trace.get("retrieval_false_admission"),
        "e4b_false_admission": trace.get("e4b_false_admission"),
        "citation_valid": sum(1 for row in trace.get("citations") or [] if row.get("valid")),
        "citation_total": len(trace.get("citations") or []),
        "structured_exact": trace.get("structured_exact"),
        "judge_verdict": trace.get("judge_verdict"),
        "answer": trace.get("answer"),
        "excerpts": trace.get("excerpts"),
        "primary_doc_id": trace.get("primary_doc_id"),
        "primary_block_id": trace.get("primary_block_id"),
        "admitted_grades": trace.get("admitted_grades"),
        "query": trace.get("query"),
    }


def _fetchall(conn: Any, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, params or {})
        return [dict(row) for row in cursor.fetchall()]


def _parse_json_object(text: str) -> dict[str, Any] | None:
    stripped = (text or "").strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?", "", stripped).strip()
        stripped = re.sub(r"```$", "", stripped).strip()
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start < 0 or end <= start:
            return None
        try:
            payload = json.loads(stripped[start : end + 1])
        except json.JSONDecodeError:
            return None
    if isinstance(payload, dict):
        return payload
    return None


def json_safe(value: Any) -> Any:
    """Convert a report tree into JSON-safe objects."""

    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return value
    if isinstance(value, dict):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    return str(value)


def _clip(text: str, limit: int) -> str:
    folded = " ".join(str(text).split())
    if len(folded) <= limit:
        return folded
    return folded[: limit - 1].rstrip() + "…"


def md_cell(value: Any) -> str:
    """Collapse a table cell so Markdown column separators survive."""

    return " ".join(str(value if value is not None else "").replace("|", "\\|").split())


def _fmt_metric(value: Any) -> str:
    if value is None:
        return "n/a"
    return f"{float(value):.4f}"


def _fmt_delta(value: Any) -> str:
    if value is None:
        return "n/a"
    return f"{float(value):+.4f}"


def _ratio_cell(numerator: Any, denominator: Any, rate: Any) -> str:
    if numerator is None or denominator is None:
        return format_optional_percent(rate if isinstance(rate, (int, float)) else None)
    return format_rate(int(numerator), int(denominator))


def _mode_cell(bucket: Any) -> str:
    if not isinstance(bucket, dict):
        return "n/a"
    return format_rate(int(bucket.get("hits") or 0), int(bucket.get("n") or 0))


def _hit_cell(value: Any) -> str:
    if value is None:
        return "n/a"
    return str(int(value))


if __name__ == "__main__":
    raise SystemExit(main())
