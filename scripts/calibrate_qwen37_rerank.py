"""Read-only live calibration for ``qwen3.7-text-rerank`` on ``polymer_kb_stress100``.

Queries ONLY ``polymer_kb_stress100`` and ``polymer_knowledge_chunks_stress100``
(NEVER writes to frozen ``polymer_kb`` or ``polymer_knowledge_chunks``).

Uses the exact production pipeline:
``channel_search -> fuse_channel_hits -> is_literature_noise_hit -> merge_cross_lingual_hits -> format_rerank_document``

Evaluates 29 curated queries (10 ZH->EN, 6 EN->ZH, 3 grade/exact, 10 OOS),
computes empirical score distributions and F1 sweep for
``(tau_low, tau_high, tau_floor)``, and writes
``docs/w9_06_qwen37_rerank_calibration.json``.
"""

from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path
from typing import Any

from polymer_kb.clients.dashscope import DashScopeClient
from polymer_kb.config import get_settings
from polymer_kb.domain.bilingual import build_deterministic_query_plan
from polymer_kb.query.reranker import DEFAULT_POLYMER_RERANK_INSTRUCT, format_rerank_document
from polymer_kb.query.retriever import (
    _channel_weights,
    fuse_channel_hits,
    is_literature_noise_hit,
    merge_cross_lingual_hits,
)
from polymer_kb.runtime import resolve_profile_target
from polymer_kb.sync.filter_builder import RetrievalFilter
from polymer_kb.sync.milvus_store import MilvusIndexStore, SearchHit
from polymer_kb.sync.worker import dashscope_embedder

# Curated calibration queries against stress100 (107 docs).
# Label: "pos" (expected answerable in stress100), "neg" (out-of-scope / abstain).
CALIBRATION_QUERIES: tuple[tuple[str, str, str], ...] = (
    # ZH -> EN mechanism queries (10)
    ("zh2en", "pos", "退役消防防护服回收芳纶纤维增强PA6复合材料的界面结合机理是什么？"),
    ("zh2en", "pos", "主链型苯并噁嗪含DOPO阻燃剂在环氧树脂中的阻燃机理是什么？"),
    ("zh2en", "pos", "氨基化多壁碳纳米管如何改善聚合物复合材料的性能？"),
    ("zh2en", "pos", "无卤阻燃聚碳酸酯的凝聚相与气相阻燃作用机理是什么？"),
    ("zh2en", "pos", "二乙基次磷酸铝形貌调控对环氧树脂阻燃与增韧性能的影响？"),
    ("zh2en", "pos", "碳纤维增强聚醚醚酮复合材料上浆剂的界面增强作用？"),
    ("zh2en", "pos", "聚乳酸水热全量解聚的特性与影响因素是什么？"),
    ("zh2en", "pos", "氮磷超支化阻燃剂在环氧树脂中的阻燃机理是什么？"),
    ("zh2en", "pos", "双螺杆挤出机出口熔压预测模型及其影响因素？"),
    ("zh2en", "pos", "含磷POSS交联剂对硅橡胶热稳定性和阻燃性的影响？"),
    # EN -> ZH queries (6)
    ("en2zh", "pos", "microcapsule self-healing carbon fiber reinforced epoxy composite molding properties"),
    ("en2zh", "pos", "twin-screw extrusion melt pressure prediction BiLSTM attention model"),
    ("en2zh", "pos", "arylamide nucleating agent effect on rPET crystallization and thermal aging"),
    ("en2zh", "pos", "LLDPE blown cast film thickness effect on structure and mechanical properties"),
    ("en2zh", "pos", "hot-melt welding mechanical properties of thick-wall polyethylene pipe"),
    ("en2zh", "pos", "addition-cure two-component liquid silicone rubber crosslinking vulcanization"),
    # Grade / exact lookup queries (3)
    ("grade", "pos", "Zytel 70G33L PA66 tensile strength modulus"),
    ("grade", "pos", "Makrolon 2405 polycarbonate properties"),
    ("grade", "pos", "Ultramid A3WG6 PA66 glass fiber"),
    # Out-of-scope / unanswerable abstention queries (10)
    ("oos", "neg", "PVC 增塑剂迁移到食品包装中的法规限量标准是多少？"),
    ("oos", "neg", "石墨烯超导临界温度Tc与扭角的关系机理是什么？"),
    ("oos", "neg", "硅橡胶长期医疗植入ISO 10993生物相容性灭菌降解标准？"),
    ("oos", "neg", "lithium-ion battery solid-state sulfide electrolyte ionic conductivity mechanism"),
    ("oos", "neg", "perovskite solar cell halide segregation photostability mechanism"),
    ("oos", "neg", "PTFE 聚四氟乙烯核反应堆辐射耐受剂量极限是多少？"),
    ("oos", "neg", "航空航天钛合金Ti-6Al-4V激光选区熔化残余应力调控机理？"),
    ("oos", "neg", "sodium-ion battery hard carbon anode SEI film formation mechanism"),
    ("oos", "neg", "混凝土钢筋锈蚀氯离子扩散寿命预测模型是什么？"),
    ("oos", "neg", "高温超导钇钡铜氧YBCO薄膜磁通钉扎机制是什么？"),
)


def _summarize(values: list[float]) -> dict[str, float]:
    if not values:
        return {}
    s = sorted(values)
    return {
        "count": float(len(s)),
        "min": round(s[0], 4),
        "p25": round(s[max(0, int(0.25 * (len(s) - 1)))], 4),
        "median": round(statistics.median(s), 4),
        "p75": round(s[max(0, int(0.75 * (len(s) - 1)))], 4),
        "max": round(s[-1], 4),
        "mean": round(statistics.mean(s), 4),
    }


def _f1_sweep(pos_top1: list[float], neg_top1: list[float]) -> dict[str, Any]:
    best_f1 = -1.0
    best_tau = 0.5
    best_detail: dict[str, Any] = {}
    for step in range(5, 96):
        tau = round(step * 0.01, 2)
        tp = sum(1 for s in pos_top1 if s >= tau)
        fn = len(pos_top1) - tp
        fp = sum(1 for s in neg_top1 if s >= tau)
        tn = len(neg_top1) - fp
        prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        rec = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        if f1 > best_f1 or (abs(f1 - best_f1) < 1e-9 and prec == 1.0 and rec == 1.0):
            best_f1 = f1
            best_tau = tau
            best_detail = {
                "tau": tau,
                "f1": round(f1, 4),
                "precision": round(prec, 4),
                "recall": round(rec, 4),
                "tp": tp,
                "fp": fp,
                "fn": fn,
                "tn": tn,
            }
    safe_taus = []
    for step in range(5, 96):
        tau = round(step * 0.01, 2)
        tp = sum(1 for s in pos_top1 if s >= tau)
        fp = sum(1 for s in neg_top1 if s >= tau)
        prec = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        rec = tp / len(pos_top1) if pos_top1 else 0.0
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        if abs(f1 - best_f1) < 1e-9:
            safe_taus.append(tau)
    return {
        "best": best_detail,
        "optimal_band": [min(safe_taus), max(safe_taus)] if safe_taus else [best_tau, best_tau],
    }


def main() -> int:
    settings = get_settings()
    target = resolve_profile_target(profile="stress100", settings=settings)
    assert target.db_name == "polymer_kb_stress100", f"Refusing non-stress DB: {target.db_name}"
    assert target.collection_name == "polymer_knowledge_chunks_stress100"

    store = MilvusIndexStore(
        settings.milvus_uri,
        collection_name=target.collection_name,
    )
    client = DashScopeClient(
        settings.llm_cache_dir,
        api_key=settings.dashscope_api_key,
        base_url=settings.dashscope_base_url,
        rerank_url=settings.dashscope_rerank_url,
        rerank_api_format=settings.rerank_api_format,
    )
    embed_fn = dashscope_embedder(client, model_id=settings.embedding_model)
    rfilter = RetrievalFilter(
        is_searchable=True,
        caller_scope_filter="public",
        chunk_kinds=("parsed_chunk", "property_card"),
    )

    models_to_eval = ("qwen3.7-text-rerank", "qwen3-rerank")
    results_by_model: dict[str, list[dict[str, Any]]] = {m: [] for m in models_to_eval}

    try:
        for cat, label, query in CALIBRATION_QUERIES:
            plan = build_deterministic_query_plan(query)
            branch_queries = [q for q in dict.fromkeys((query, plan.zh_query, plan.en_query)) if q]
            vectors = embed_fn(branch_queries)
            branches: list[list[SearchHit]] = []
            for bq, bvec in zip(branch_queries, vectors, strict=True):
                ch = store.channel_search(
                    bq,
                    query_vector=bvec,
                    retrieval_filter=rfilter,
                    dense_limit=50,
                    bm25_limit=50,
                    exact_limit=20,
                )
                fused = fuse_channel_hits(
                    ch,
                    weights=_channel_weights(bq),
                    rrf_k=25,
                    dbsf_min_hits=8,
                    soft_families=plan.soft_families,
                    soft_family_boost=0.08,
                    limit=50,
                )
                clean = [h for h in fused if not is_literature_noise_hit(h)]
                branches.append(clean if clean else fused)

            candidates = merge_cross_lingual_hits(
                branches,
                secondary_weight=0.15,
                sparse_branch_min_hits=3,
                pre_rerank_doc_cap=5,
                limit=50,
            )
            docs = [format_rerank_document(h) for h in candidates]

            for model_id in models_to_eval:
                if not docs:
                    results_by_model[model_id].append(
                        {"category": cat, "label": label, "query": query, "top_scores": []}
                    )
                    continue
                resp = client.rerank(
                    query,
                    docs,
                    model_id=model_id,
                    top_n=min(10, len(docs)),
                    instruct=DEFAULT_POLYMER_RERANK_INSTRUCT,
                )
                top_scores = [round(r.relevance_score, 4) for r in resp.results]
                top_docs = [
                    {
                        "score": round(r.relevance_score, 4),
                        "doc_id": candidates[r.index].doc_id,
                        "family": candidates[r.index].polymer_family,
                        "snippet": (candidates[r.index].body_text or "")[:80].replace("\n", " "),
                    }
                    for r in resp.results[:5]
                ]
                results_by_model[model_id].append(
                    {
                        "category": cat,
                        "label": label,
                        "query": query,
                        "branch_queries": branch_queries,
                        "num_candidates": len(candidates),
                        "top_scores": top_scores,
                        "top5": top_docs,
                    }
                )
    finally:
        client.close()
        store.close()

    report: dict[str, Any] = {
        "profile": "stress100",
        "db_name": target.db_name,
        "collection_name": target.collection_name,
        "pipeline": "channel_search -> fuse_channel_hits -> is_literature_noise_hit -> merge_cross_lingual_hits -> format_rerank_document",
        "num_queries": len(CALIBRATION_QUERIES),
        "num_pos": sum(1 for _c, lbl, _q in CALIBRATION_QUERIES if lbl == "pos"),
        "num_neg": sum(1 for _c, lbl, _q in CALIBRATION_QUERIES if lbl == "neg"),
        "instruct": DEFAULT_POLYMER_RERANK_INSTRUCT,
        "models": {},
    }

    for model_id in models_to_eval:
        rows = results_by_model[model_id]
        pos_top1 = [r["top_scores"][0] for r in rows if r["label"] == "pos" and r["top_scores"]]
        neg_top1 = [r["top_scores"][0] for r in rows if r["label"] == "neg" and r["top_scores"]]
        pos_top2_5 = [s for r in rows if r["label"] == "pos" for s in r["top_scores"][1:5]]
        pos_tail = [s for r in rows if r["label"] == "pos" for s in r["top_scores"][5:10]]
        sweep = _f1_sweep(pos_top1, neg_top1)
        band_lo, band_hi = sweep["optimal_band"]
        tau_low = round((band_lo + band_hi) / 2.0, 2) if band_hi > band_lo else band_lo
        pos_sorted = sorted(pos_top1)
        # tau_high sits near lower-15% quantile so ~85%+ confident queries take fast path
        tau_high = round(
            min(0.90, max(tau_low + 0.15, pos_sorted[max(0, int(0.10 * len(pos_sorted)))])),
            2,
        )
        neg_max = max(neg_top1) if neg_top1 else 0.15
        tau_floor = round(
            max(0.10, min(tau_low - 0.10, max(neg_max + 0.01, (neg_max + min(pos_top1)) / 2.0 * 0.65))),
            2,
        )

        report["models"][model_id] = {
            "pos_top1": _summarize(pos_top1),
            "neg_top1": _summarize(neg_top1),
            "pos_top2_5": _summarize(pos_top2_5),
            "pos_top6_10": _summarize(pos_tail),
            "f1_sweep": sweep,
            "recommended_thresholds": {
                "tau_low": tau_low,
                "tau_high": tau_high,
                "tau_floor": tau_floor,
            },
            "queries": rows,
        }

        print(f"\n=== {model_id} ===")
        print("  pos Top-1 :", report["models"][model_id]["pos_top1"])
        print("  neg Top-1 :", report["models"][model_id]["neg_top1"])
        print("  pos Top2-5:", report["models"][model_id]["pos_top2_5"])
        print("  pos Top6-10:", report["models"][model_id]["pos_top6_10"])
        print("  F1 sweep  :", sweep)
        print("  recommend :", report["models"][model_id]["recommended_thresholds"])
        print("  Per-query Top-1:")
        for r in rows:
            t1 = r["top_scores"][0] if r["top_scores"] else None
            t2 = r["top_scores"][1] if len(r["top_scores"]) > 1 else None
            print(f"    [{r['label']}|{r['category']:5s}] t1={t1} t2={t2} | {r['query'][:60]}")

    out_path = Path("docs/w9_06_qwen37_rerank_calibration.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSaved calibration report to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
