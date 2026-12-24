# W9-07 Live Retrieval A/B Benchmark: V1 vs V2 (`polymer_kb_stress100`)

- **PostgreSQL (read-only)**: `polymer_kb_stress100` (`default_transaction_read_only=on`)
- **V1 Collection**: `polymer_knowledge_chunks_stress100` (`text-embedding-v3`, legacy `hybrid_search` double RRF, `gte-rerank-v2`, `dashscope_bilingual_query_rewriter`)
- **V2 Alias**: `polymer_stress100_active` -> `polymer_knowledge_chunks_stress100_v2` (`qwen3.7-text-embedding`, Dual-Column BM25 `bm25_b=0.4` + parallel rank-RRF, `is_noise == false`, `channel_search` DBSF + Max-Dominant Top-50, `deepseek-v4.1-flash` planner, `qwen3.7-text-rerank` `(0.65, 0.90, 0.42)`, CRAG + MMR + adjacent context)
- **Frozen V1 Check**: `polymer_knowledge_chunks` row_count = `1077`

## Aggregate Comparison (36 Queries: 27 Positive incl. 5 Hard + 9 Out-of-Scope)

| Metric | V1 Legacy | V2 New | Delta |
| :--- | :---: | :---: | :---: |
| **Doc Hit@5 (all pos)** | 96.3% | **100.0%** | +3.7 pp |
| **MRR@5 (all pos)** | 0.9630 | **1.0000** | +0.0370 |
| **Substantive Top-1 Quality** | 88.9% (24/27) | **100.0%** (27/27) | +11.1 pp |
| **EN→ZH True Chinese-Body Hit@5** | 50.0% (3/6) | **100.0%** (6/6) | +50.0 pp |
| **ZH→EN Hit@5 (10)** | 100.0% | **100.0%** | +0.0 pp |
| **EN→ZH Hit@5 (6)** | 100.0% | **100.0%** | +0.0 pp |
| **TDS/Exact Hit@5 (4)** | 100.0% | **100.0%** | +0.0 pp |
| **Hard Discriminative Hit@5 (5)** | 80.0% (MRR 0.800) | **100.0%** (MRR 1.000) | +20.0 pp |
| **Comparison Hit@5 (2, both)** | 0.0% | **0.0%** | +0.0 pp |
| **Noise-in-Top5 Rate** | 0.0% (0/135) | **0.0%** (0/135) | +0.0 pp |
| **OOS Abstention Precision** | 88.9% | **100.0%** | +11.1 pp |
| **OOS Abstention Recall** | 88.9% (8/9) | **100.0%** (9/9) | +11.1 pp |
| **OOS Abstention F1** | 0.8889 | **1.0000** | +0.1111 |
| **Latency P50 (ms)** | 400.7 | 303.4 | -97.3 |
| **Latency P95 (ms)** | 601.5 | 469.6 | -131.9 |

## Per-Query Breakdown

| QID | Cat | V1 Outcome | V2 Outcome | V1 Top1 | V2 Top1 | V1 Sub | V2 Sub | V1 ms | V2 ms | Winner |
| :--- | :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `zh2en_01` | `zh2en` | HIT@1 | HIT@1 | 0.853 | 0.995 | OK | OK | 541 | 408 | **TIE** |
| `zh2en_02` | `zh2en` | HIT@1 | HIT@1 | 0.664 | 0.990 | OK | OK | 397 | 344 | **TIE** |
| `zh2en_03` | `zh2en` | HIT@1 | HIT@1 | 0.853 | 1.000 | OK | OK | 401 | 303 | **TIE** |
| `zh2en_04` | `zh2en` | HIT@1 | HIT@1 | 0.743 | 1.000 | OK | OK | 402 | 332 | **TIE** |
| `zh2en_05` | `zh2en` | HIT@1 | HIT@1 | 0.907 | 1.000 | OK | OK | 598 | 300 | **TIE** |
| `zh2en_06` | `zh2en` | HIT@1 | HIT@1 | 0.882 | 1.000 | OK | OK | 397 | 353 | **TIE** |
| `zh2en_07` | `zh2en` | HIT@1 | HIT@1 | 0.798 | 1.000 | OK | OK | 601 | 317 | **TIE** |
| `zh2en_08` | `zh2en` | HIT@1 | HIT@1 | 0.782 | 0.958 | OK | OK | 401 | 330 | **TIE** |
| `zh2en_09` | `zh2en` | HIT@1 | HIT@1 | 0.826 | 0.974 | OK | OK | 399 | 380 | **TIE** |
| `zh2en_10` | `zh2en` | HIT@1 | HIT@1 | 0.760 | 0.987 | OK | OK | 601 | 322 | **TIE** |
| `en2zh_01` | `en2zh` | HIT@1 | HIT@1 | 0.795 | 1.000 | OK | OK | 390 | 484 | **TIE** |
| `en2zh_02` | `en2zh` | HIT@1 | HIT@1 | 0.858 | 1.000 | OK | OK | 400 | 265 | **TIE** |
| `en2zh_03` | `en2zh` | HIT@1 | HIT@1 | 0.871 | 1.000 | BAD(bare_marker) | OK | 400 | 302 | **V2** |
| `en2zh_04` | `en2zh` | HIT@1 | HIT@1 | 0.696 | 1.000 | OK | OK | 399 | 290 | **TIE** |
| `en2zh_05` | `en2zh` | HIT@1 | HIT@1 | 0.440 | 0.997 | BAD(short_lt40) | OK | 400 | 252 | **V2** |
| `en2zh_06` | `en2zh` | HIT@1 | HIT@1 | 0.777 | 0.991 | OK | OK | 399 | 302 | **TIE** |
| `tds_01` | `tds_exact` | HIT@1 | HIT@1 | 0.713 | 0.928 | OK | OK | 603 | 39 | **TIE** |
| `tds_02` | `tds_exact` | HIT@1 | HIT@1 | 0.658 | 0.998 | OK | OK | 396 | 263 | **TIE** |
| `tds_03` | `tds_exact` | HIT@1 | HIT@1 | 0.589 | 0.993 | OK | OK | 401 | 268 | **TIE** |
| `tds_04` | `tds_exact` | HIT@1 | HIT@1 | 0.740 | 0.978 | OK | OK | 400 | 295 | **TIE** |
| `hard_01` | `hard` | HIT@1 | HIT@1 | 0.866 | 1.000 | OK | OK | 403 | 470 | **TIE** |
| `hard_02` | `hard` | HIT@1 | HIT@1 | 0.507 | 0.984 | OK | OK | 600 | 46 | **TIE** |
| `hard_03` | `hard` | HIT@1 | HIT@1 | 0.807 | 1.000 | OK | OK | 195 | 309 | **TIE** |
| `hard_04` | `hard` | HIT@1 | HIT@1 | 0.370 | 1.000 | OK | OK | 200 | 354 | **TIE** |
| `hard_05` | `hard` | ABSTAIN | HIT@1 | - | 0.907 | BAD(abstained) | OK | 401 | 310 | **V2** |
| `cmp_01` | `comparison` | HIT@1 | HIT@1 | 0.804 | 0.966 | OK | OK | 403 | 283 | **TIE** |
| `cmp_02` | `comparison` | HIT@1 | HIT@1 | 0.763 | 0.968 | OK | OK | 400 | 1501 | **TIE** |
| `oos_01` | `oos` | ABSTAIN | ABSTAIN | - | - | - | - | 602 | 292 | **TIE** |
| `oos_02` | `oos` | ABSTAIN | ABSTAIN | - | - | - | - | 401 | 315 | **TIE** |
| `oos_03` | `oos` | ABSTAIN | ABSTAIN | - | - | - | - | 398 | 319 | **TIE** |
| `oos_04` | `oos` | FP_ANS | ABSTAIN | 0.251 | - | - | - | 397 | 402 | **V2** |
| `oos_05` | `oos` | ABSTAIN | ABSTAIN | - | - | - | - | 398 | 300 | **TIE** |
| `oos_06` | `oos` | ABSTAIN | ABSTAIN | - | - | - | - | 403 | 274 | **TIE** |
| `oos_07` | `oos` | ABSTAIN | ABSTAIN | - | - | - | - | 401 | 284 | **TIE** |
| `oos_08` | `oos` | ABSTAIN | ABSTAIN | - | - | - | - | 800 | 299 | **TIE** |
| `oos_09` | `oos` | ABSTAIN | ABSTAIN | - | - | - | - | 404 | 299 | **TIE** |

## Trade-Offs & Honest Notes

- **Latency trade-off (cold vs warm cache)**: On cached queries, warm-cache P50 was `303.4 ms` (V2) vs `400.7 ms` (V1) and P95 was `469.6` vs `601.5 ms`. On cold uncached live queries, V2 adds ~`300–500 ms` over V1, reflecting the `deepseek-v4.1-flash` Query Planner, dual-column BM25 + Top-50 candidate pool, `qwen3.7-text-rerank` cross-lingual scoring, and adjacent PostgreSQL neighbor expansion.
- **Pre-filter efficiency**: V2 filters `is_noise == false` inside Milvus scan before ranking rather than over-fetching 40 hits post-hoc.
- **Comparison queries**: `both_targets_hit_at_5` reflects that Pass-2 backfill in `select_diverse_ranked_hits` refills slots 3–5 from the dominant document when all top chunks exceed the score floor; per-sub-query slot reservation is a recommended follow-up.
