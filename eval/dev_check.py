"""Dev-only calibration against ``data/eval/dev_dataset.jsonl``.

This runner never opens ``test_dataset_v1.jsonl`` and refuses any other path.
It scores the production router, the PostgreSQL hard gate, abstention, and
retrieval recall on the dev set only.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from eval.corpus_freeze import E0_COLLECTION, E1_COLLECTION
from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.config import get_settings
from polymer_kb.query.reranker import dashscope_reranker
from polymer_kb.query.retriever import HybridRetriever, QueryResponse, RetrievalConfig
from polymer_kb.query.router import route_query
from polymer_kb.sync.milvus_store import MilvusIndexStore
from polymer_kb.sync.worker import dashscope_embedder, redact_secrets

_DEV_NAME = "dev_dataset.jsonl"
_FORBIDDEN_NAME = "test_dataset_v1.jsonl"


def assert_dev_dataset(path: Path) -> None:
    """Reject every path except the isolated dev JSONL."""

    if path.name == _FORBIDDEN_NAME or path.name != _DEV_NAME:
        raise SystemExit(
            f"dev_check only reads {_DEV_NAME} and refuses {_FORBIDDEN_NAME}"
        )


def load_dev_items(path: Path) -> list[dict[str, Any]]:
    """Load the dev JSONL after the path guard."""

    assert_dev_dataset(path)
    items: list[dict[str, Any]] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        item = json.loads(line)
        if not isinstance(item, dict) or "query" not in item:
            raise ValueError(f"dev item on line {line_no} is not an object with query")
        items.append(item)
    if not 16 <= len(items) <= 18:
        raise ValueError(f"dev dataset must contain 16 to 18 items, found {len(items)}")
    return items


def _grades(response: QueryResponse) -> set[str]:
    gated = response.gated_structured_facts
    if gated is None:
        return set()
    return {str(row.canonical_grade) for row in gated.rows if row.canonical_grade}


def _block_ids(response: QueryResponse) -> list[str]:
    found: list[str] = []
    gated = response.gated_structured_facts
    if gated is not None:
        found.extend(str(row.block_id) for row in gated.rows)
        found.extend(gated.allowed_block_ids)
    for item in [*response.supplementary_context, *response.mechanism_context]:
        found.append(str(item.block_id))
    return found


def _doc_ids(response: QueryResponse) -> list[str]:
    found: list[str] = []
    for item in [*response.supplementary_context, *response.mechanism_context]:
        found.append(str(item.doc_id))
    gated = response.gated_structured_facts
    if gated is not None:
        found.extend(str(row.doc_id) for row in gated.rows)
    return found


def _recall(expected: list[str], retrieved: list[str]) -> float | None:
    wanted = [item for item in expected if item]
    if not wanted:
        return None
    hit = set(retrieved)
    return sum(1 for item in wanted if item in hit) / len(wanted)


def run_dev_check(path: Path) -> dict[str, Any]:
    """Score router, gate, abstention, and recall. Never reads the test set."""

    items = load_dev_items(path)
    settings = get_settings()
    dashscope = DashScopeClient(
        settings.llm_cache_dir,
        api_key=settings.dashscope_api_key,
        base_url=settings.dashscope_base_url,
    )
    embed_fn = dashscope_embedder(dashscope, model_id="text-embedding-v3", dimensions=1024)
    rerank_fn = dashscope_reranker(dashscope)
    main_store = MilvusIndexStore(settings.milvus_uri, E1_COLLECTION, timeout=120)
    e0_store = MilvusIndexStore(settings.milvus_uri, E0_COLLECTION, timeout=120)
    e4b = HybridRetriever(
        main_store,
        embed_fn,
        rerank_fn=rerank_fn,
        database_url=settings.database_url,
    )
    e0 = HybridRetriever(e0_store, embed_fn, database_url=settings.database_url)
    e4b_config = RetrievalConfig.for_experiment("E4b")
    e0_config = RetrievalConfig.for_experiment("E0")
    mode_hits = 0
    mode_misses: list[str] = []
    false_admissions: list[str] = []
    abstain_hits = 0
    abstain_expected = 0
    abstain_misses: list[str] = []
    e4b_recalls: list[float] = []
    e0_recalls: list[float] = []
    try:
        for item in items:
            item_id = str(item.get("item_id") or item["query"][:40])
            decision = route_query(item["query"], enable_mode_a_routing=True)
            if decision.mode == item.get("expected_mode"):
                mode_hits += 1
            else:
                mode_misses.append(
                    f"{item_id} expected {item.get('expected_mode')} got {decision.mode}"
                )
            response = e4b.query(item["query"], config=e4b_config)
            admitted = _grades(response)
            forbidden = set(item.get("forbidden_grades") or [])
            leaked = sorted(admitted & forbidden)
            if leaked:
                false_admissions.append(f"{item_id} admitted {leaked}")
            if item.get("should_abstain") and item.get("expected_mode") in {"A", "C"}:
                abstain_expected += 1
                if response.abstained or not admitted:
                    abstain_hits += 1
                else:
                    abstain_misses.append(f"{item_id} admitted {sorted(admitted)}")
            if not item.get("should_abstain") and not item.get("blocked_by_review"):
                block_recall = _recall(
                    list(item.get("expected_block_ids") or []),
                    _block_ids(response),
                )
                if block_recall is not None:
                    e4b_recalls.append(block_recall)
            e0_response = e0.query(item["query"], config=e0_config)
            if e0_response.route.mode != "B" or e0_response.route.routing_enabled:
                false_admissions.append(f"{item_id} E0 left Mode B")
            if not item.get("should_abstain"):
                doc_recall = _recall(
                    list(item.get("expected_doc_ids") or []),
                    _doc_ids(e0_response),
                )
                if doc_recall is not None:
                    e0_recalls.append(doc_recall)
    finally:
        dashscope.close()
        main_store.close()
        e0_store.close()
    summary = {
        "dataset": _DEV_NAME,
        "items": len(items),
        "router_mode_hits": mode_hits,
        "router_mode_misses": mode_misses,
        "false_admissions": false_admissions,
        "structured_abstain_hits": abstain_hits,
        "structured_abstain_expected": abstain_expected,
        "structured_abstain_misses": abstain_misses,
        "e4b_block_recall_mean": _mean(e4b_recalls),
        "e0_doc_recall_mean": _mean(e0_recalls),
        "test_dataset_queried": False,
    }
    return summary


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Calibrate the frozen corpus on the dev set")
    parser.add_argument(
        "--dataset",
        default="",
        help="Must be data/eval/dev_dataset.jsonl. The test JSONL is refused.",
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    path = Path(args.dataset) if args.dataset else settings.eval_dir / _DEV_NAME
    try:
        assert_dev_dataset(path)
        summary = run_dev_check(path)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001 - CLI boundary redacts secrets
        print(redact_secrets(f"{type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    if summary["false_admissions"]:
        return 2
    if summary["router_mode_misses"] or summary["structured_abstain_misses"]:
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
