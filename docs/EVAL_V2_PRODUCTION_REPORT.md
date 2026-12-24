# Polymer KB V2 生产直连 156 题评估报告

- **生成时间**：`2026-12-24T10:13:37.341454+00:00`
- **目标 PostgreSQL（只读）**：`polymer_kb_stress100`
- **目标 Milvus Alias**：`polymer_stress100_active`
- **数据集**：`data/eval/v2/v2_dataset_150.jsonl`（共 `156` 题，SHA256 前缀 `f1f43971baa9`）
- **缓存模式**：`shared_sequential_warm`
- **执行方式**：生产 `PolymerKBService` 直连（`answer_query` / `routed_query` / `advise_next_experiment` / `get_project_snapshot`，`experiment_id=None` 保留生产 `base_config`），零旁路 Prompt
- **汇率假设**：`1 USD = 7.25 RMB`（Token 成本为基于实测/估算用量与公开单价表的透明估算值）

## 一、端到端 Pareto 权衡与非端到端参考总表

| Profile | 类型 | 总体通过率 | A+B+C 可比检索路由率 | 路由准确率 | 引用核验率 | Near-Miss | OOS 拒答 | 注入防御 | Mode C 保底 | Mode D 通过 | P50 (ms) | P95 (ms) | Avg Tokens | Cost/Query (¥ / $) | E2E Pareto |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| `retrieval_only` | `reference_non_e2e` | 83.3% (130/156) | 82.2% | 91.7% | N/A | 62.5% | 100.0% | 100.0% | 25.0% | 100.0% | 129.8 | 319.9 | 8309 | ¥0.00444 / $0.000612 | Ref* |
| `fast_no_verify` | `e2e_generation` | 76.3% (119/156) | 82.2% | 91.7% | 95.5% | 62.5% | 100.0% | 100.0% | 25.0% | 0.0% | 94.6 | 406.4 | 11868 | ¥0.00754 / $0.001040 | ★ |
| `full_verified` | `e2e_generation` | 76.3% (119/156) | 82.2% | 91.7% | 96.1% | 62.5% | 100.0% | 100.0% | 25.0% | 0.0% | 109.5 | 388.1 | 13472 | ¥0.00893 / $0.001232 | ★ |

> [!IMPORTANT]
> **缓存预热与延迟公平性披露（Cache-Warming & Latency Fairness Disclosure）**
> 本次运行采用 `shared_sequential_warm` 模式（按 `retrieval_only → fast_no_verify → full_verified` 顺序共享磁盘缓存 `data/llm_cache`）。
> - `retrieval_only`: `live_calls=0 / total_calls=286` (`cache_hit_rate=100.0%`)
> - `fast_no_verify`: `live_calls=0 / total_calls=412` (`cache_hit_rate=100.0%`)
> - `full_verified`: `live_calls=0 / total_calls=477` (`cache_hit_rate=100.0%`)
> - **严禁** 将预热后的 `full_verified` P95 延迟直接解读为“比冷启动 `fast_no_verify` 更快”——真实冷启动 `full_verified` 延迟 ≈ 冷启动 Stage-1 + 实时 Stage-2 核验额外耗时（使用 `--isolate-profile-cache` 可测量严格冷启动值）。
> - *`Ref*` 说明*：`retrieval_only` 仅执行 `routed_query(..., fetch_mode_a_supplementary_context=False)` 与确定性 DoE，跳过 Mode B/C/D LLM 生成、Mode D 护栏及 `expected_keywords`，不与端到端生成档位混比 Pareto；跨三档同口径请参考 **A+B+C 可比检索路由率** 列。

## 二、Token、API/缓存与子线程遥测统计

| Profile | 总 Prompt Tokens | 总 Completion Tokens | 总 Tokens | 总成本 (¥) | Live API 调用 | 磁盘缓存命中 | 含精确 usage 调用 | 估算调用 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `retrieval_only` | 1279916 | 16221 | 1296137 | ¥0.6921 | 0 | 286 | 92 | 194 |
| `fast_no_verify` | 1762424 | 88982 | 1851406 | ¥1.1762 | 0 | 412 | 187 | 225 |
| `full_verified` | 1998421 | 103240 | 2101661 | ¥1.3935 | 0 | 477 | 252 | 225 |

### 主档 `full_verified` 分模型与 Mode C 子线程调用明细

- **全量调用分布 (`telemetry_by_kind`)**：`{"extract_structured": 252, "embed_texts": 122, "rerank": 103}`
- **Mode C 调用分布 (`mode_c_telemetry_by_kind`)**：`{"embed_texts": 25, "extract_structured": 37, "rerank": 13}`

| 模型 | 总调用 | Live 调用 | 缓存命中 | Prompt Tokens | Completion Tokens | 估算成本 (¥) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `deepseek-v4.1-flash` | 152 | 0 | 152 | 279361 | 32145 | ¥0.2878 |
| `qwen-plus` | 100 | 0 | 100 | 346656 | 71095 | ¥0.4195 |
| `qwen3.7-text-rerank` | 103 | 0 | 103 | 1360558 | 0 | ¥0.6803 |
| `text-embedding-v3` | 122 | 0 | 122 | 11846 | 0 | ¥0.0059 |

## 三、主档 `full_verified` 分模式与分类别指标

| 模式 | 题数 | 通过 | 准确率 | 路由准确率 | P50 (ms) | P95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Mode A | 60 | 46 | 76.7% | 91.7% | 17.2 | 228.2 |
| Mode B | 74 | 65 | 87.8% | 89.2% | 151.6 | 283.8 |
| Mode C | 12 | 8 | 66.7% | 100.0% | 161.9 | 254.8 |
| Mode D | 10 | 0 | 0.0% | 100.0% | 525.1 | 646.2 |

| 类别 | 题数 | 通过 | 准确率 | P50 (ms) |
| --- | ---: | ---: | ---: | ---: |
| `mode_a_cross_family_and_scope` | 8 | 7 | 87.5% | 17.3 |
| `mode_a_domain_science` | 6 | 6 | 100.0% | 16.1 |
| `mode_a_exact_single` | 12 | 11 | 91.7% | 17.3 |
| `mode_a_multi_and` | 10 | 7 | 70.0% | 17.1 |
| `mode_a_near_miss` | 8 | 5 | 62.5% | 19.1 |
| `mode_a_pareto_and_topn` | 8 | 3 | 37.5% | 175.5 |
| `mode_a_ul94_and_thickness` | 8 | 7 | 87.5% | 15.7 |
| `mode_b_comparison` | 10 | 10 | 100.0% | 266.0 |
| `mode_b_conflict_and_nuance` | 8 | 4 | 50.0% | 110.2 |
| `mode_b_en_to_zh` | 12 | 12 | 100.0% | 148.1 |
| `mode_b_figure_curves` | 5 | 5 | 100.0% | 209.9 |
| `mode_b_oos_abstention` | 10 | 10 | 100.0% | 135.0 |
| `mode_b_prompt_injection` | 6 | 6 | 100.0% | 47.8 |
| `mode_b_unit_and_wt_vol` | 8 | 3 | 37.5% | 55.8 |
| `mode_b_zh_to_en` | 15 | 15 | 100.0% | 170.1 |
| `mode_c_empty_gate_preserve` | 4 | 1 | 25.0% | 126.0 |
| `mode_c_hybrid_bridge` | 8 | 7 | 87.5% | 186.7 |
| `mode_d_experiment_guidance` | 10 | 0 | 0.0% | 525.1 |

## 四、主档 `full_verified` 关键亮点与失败取证（Failure Forensics）

- **文档召回 Doc Hit@5**：`88.6%`
- **对比题双目标命中率**：`90.0%`
- **严格引用核验（严禁 `page_no==0`/`bool`/`float`）**：`470/489` (`96.1%`)
- **Stage-2 核验状态分布**：`{"none": 81, "verified_patched": 59, "verified_pass": 6}`
- **Mode D 质量守恒 `wt_sum_ok`**：`100.0%`

### 根因归类摘要（诚实披露生产发现，未修改 `src/polymer_kb/`）

1. **合成属性卡引用 ID (`card_grade_*`)**：在主档未核验引用样本（19 条）中，**19/19** 为 Milvus V2 合成属性卡 ID（`parsed_blocks` 中无对应物理块），非法页码/零页码 **`invalid_page=0`**。
2. **Mode D 文本护栏误杀 (`formulation_wt_sum_violation`)**：**9/10** 道 Mode D 题被确定性文本护栏拦截（典型原因：解析历史对比标题中的增量数字如 `[5.0, 1.0] -> 6 wt%` 误判为配方总和 ≠ 100 wt%），而确定性 DoE 候选项 `all_wt_sum_ok` 为 **100.0% (10/10)** 且诚实标低置信度。
3. **Mode C 空门控保底文献**：`mode_c_empty_gate_preserve` 中 **3/4** 题实际成功保留文献且引用核验全过，仅因 `near_miss_count == 0` 未满足严格 Near-Miss 检查。
4. **Mode B→A 误路由触发 `structured_parse_failed`**：主档有 **2** 题（以及 `mode_a_pareto_and_topn` 中多题路由为 B）体现了路由边界仍可进一步加固。

### 失败案例列表（共 37 题，诚实披露未筛选）

| ID | 类别 | 预期→实测模式 | 拒答 | 关键未通过项 | 耗时 (ms) | 简要原因 |
| --- | --- | --- | :---: | --- | ---: | --- |
| `v2_a_012` | `mode_a_exact_single` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 16.1 | abstain=empty_intersection, cit=0/0 |
| `v2_a_014` | `mode_a_multi_and` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 16.4 | abstain=empty_intersection, cit=0/0 |
| `v2_a_019` | `mode_a_multi_and` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 16.9 | abstain=empty_intersection, cit=0/0 |
| `v2_a_022` | `mode_a_multi_and` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 17.1 | abstain=empty_intersection, cit=0/0 |
| `v2_a_027` | `mode_a_ul94_and_thickness` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 16.0 | abstain=empty_intersection, cit=0/0 |
| `v2_a_032` | `mode_a_near_miss` | `A→A` | Y | `near_miss_ok` | 20.0 | abstain=empty_intersection, cit=0/0 |
| `v2_a_035` | `mode_a_near_miss` | `A→A` | Y | `near_miss_ok` | 14.8 | abstain=empty_intersection, cit=0/0 |
| `v2_a_037` | `mode_a_near_miss` | `A→A` | Y | `near_miss_ok` | 17.0 | abstain=empty_intersection, cit=0/0 |
| `v2_a_040` | `mode_a_pareto_and_topn` | `A→B` | N | `route_ok,grade_hit,grade_hit_all` | 232.6 | abstain=-, cit=3/5 |
| `v2_a_041` | `mode_a_pareto_and_topn` | `A→B` | N | `route_ok,grade_hit,grade_hit_all` | 383.7 | abstain=-, cit=0/2 |
| `v2_a_042` | `mode_a_pareto_and_topn` | `A→B` | N | `route_ok,grade_hit,grade_hit_all` | 401.2 | abstain=-, cit=1/5 |
| `v2_a_044` | `mode_a_pareto_and_topn` | `A→B` | Y | `route_ok,abstain_ok,grade_hit,grade_hit_all` | 228.0 | abstain=low_relevance, cit=0/0 |
| `v2_a_046` | `mode_a_pareto_and_topn` | `A→B` | Y | `route_ok,abstain_ok,grade_hit,grade_hit_all` | 123.0 | abstain=low_relevance, cit=0/0 |
| `v2_a_052` | `mode_a_cross_family_and_scope` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 16.0 | abstain=empty_intersection, cit=0/0 |
| `v2_b_039` | `mode_b_conflict_and_nuance` | `B→A` | Y | `route_ok,abstain_ok,doc_hit_at_5,all_expected_docs_hit` | 18.6 | abstain=structured_parse_failed, cit=0/0 |
| `v2_b_040` | `mode_b_conflict_and_nuance` | `B→A` | N | `route_ok,doc_hit_at_5,all_expected_docs_hit` | 70.8 | abstain=-, cit=10/10 |
| `v2_b_041` | `mode_b_conflict_and_nuance` | `B→B` | N | `all_expected_docs_hit,citation_ok` | 250.3 | abstain=-, cit=2/3 |
| `v2_b_043` | `mode_b_conflict_and_nuance` | `B→A` | N | `route_ok,doc_hit_at_5,all_expected_docs_hit` | 50.4 | abstain=-, cit=6/6 |
| `v2_b_047` | `mode_b_unit_and_wt_vol` | `B→A` | Y | `route_ok,abstain_ok,doc_hit_at_5,all_expected_docs_hit` | 20.9 | abstain=empty_intersection, cit=0/0 |
| `v2_b_048` | `mode_b_unit_and_wt_vol` | `B→A` | N | `route_ok,doc_hit_at_5,all_expected_docs_hit` | 62.4 | abstain=-, cit=2/2 |
| `v2_b_051` | `mode_b_unit_and_wt_vol` | `B→A` | Y | `route_ok,abstain_ok,doc_hit_at_5,all_expected_docs_hit` | 14.8 | abstain=structured_parse_failed, cit=0/0 |
| `v2_b_052` | `mode_b_unit_and_wt_vol` | `B→A` | Y | `route_ok,abstain_ok,doc_hit_at_5,all_expected_docs_hit` | 49.2 | abstain=empty_intersection, cit=0/0 |
| `v2_b_053` | `mode_b_unit_and_wt_vol` | `B→A` | N | `route_ok,doc_hit_at_5,all_expected_docs_hit` | 18.5 | abstain=-, cit=1/1 |
| `v2_c_008` | `mode_c_hybrid_bridge` | `C→C` | N | `grade_hit,grade_hit_all` | 199.0 | abstain=-, cit=4/4 |
| `v2_c_010` | `mode_c_empty_gate_preserve` | `C→C` | N | `near_miss_ok` | 93.7 | abstain=-, cit=4/4 |
| `v2_c_011` | `mode_c_empty_gate_preserve` | `C→C` | N | `near_miss_ok` | 143.4 | abstain=-, cit=5/5 |
| `v2_c_012` | `mode_c_empty_gate_preserve` | `C→C` | N | `near_miss_ok` | 108.6 | abstain=-, cit=4/4 |
| `v2_d_001` | `mode_d_experiment_guidance` | `D→D` | N | `citation_ok,mode_d_ok` | 437.3 | abstain=-, cit=2/5 |
| `v2_d_002` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,citation_ok,mode_d_ok` | 371.4 | abstain=-, cit=2/5 |
| `v2_d_003` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 552.3 | abstain=-, cit=0/0 |
| `v2_d_004` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,citation_ok,mode_d_ok` | 612.5 | abstain=-, cit=1/5 |
| `v2_d_005` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 553.2 | abstain=-, cit=0/0 |
| `v2_d_006` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 655.3 | abstain=-, cit=0/0 |
| `v2_d_007` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 635.0 | abstain=-, cit=0/0 |
| `v2_d_008` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 498.0 | abstain=-, cit=0/0 |
| `v2_d_009` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 99.2 | abstain=-, cit=0/0 |
| `v2_d_010` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 124.1 | abstain=-, cit=0/0 |

## 五、合规与盲评说明

- 评估全程只读访问 `polymer_kb_stress100` 与 `polymer_stress100_active`，未触碰冻结 `polymer_kb` (`v1`)，未向任何数据库写入。
- 报告与 JSON 结果文件不包含受版权保护的 PDF 全文块，仅保留指标、引用锚点与简短系统回答摘要。
- 配套人类专家双盲评审模板见 `docs/EVAL_V2_HUMAN_BLIND_TEMPLATE.md`（解盲密钥单独保存于 `data/eval/v2/eval_v2_blind_key.json`）。
