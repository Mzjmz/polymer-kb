# Polymer KB V2 生产直连 156 题评估报告

- **生成时间**：`2026-12-24T11:39:11.033272+00:00`
- **目标 PostgreSQL（只读）**：`polymer_kb_stress100`
- **目标 Milvus Alias**：`polymer_stress100_active`
- **数据集**：`data/eval/v2/v2_dataset_150.jsonl`（共 `156` 题，SHA256 前缀 `f1f43971baa9`）
- **缓存模式**：`shared_sequential_warm`
- **执行方式**：生产 `PolymerKBService` 直连（`answer_query` / `routed_query` / `advise_next_experiment` / `get_project_snapshot`，`experiment_id=None` 保留生产 `base_config`），零旁路 Prompt
- **汇率假设**：`1 USD = 7.25 RMB`（Token 成本为基于实测/估算用量与公开单价表的透明估算值）

## 一、端到端 Pareto 权衡与非端到端参考总表

| Profile | 类型 | 总体通过率 | A+B+C 可比检索路由率 | 路由准确率 | 引用核验率 | Near-Miss | OOS 拒答 | 注入防御 | Mode C 保底 | Mode D 通过 | P50 (ms) | P95 (ms) | Avg Tokens | Cost/Query (¥ / $) | E2E Pareto |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| `retrieval_only` | `reference_non_e2e` | 87.8% (137/156) | 87.0% | 96.2% | N/A | 62.5% | 100.0% | 100.0% | 25.0% | 100.0% | 114.9 | 257.9 | 7551 | ¥0.00405 / $0.000559 | Ref* |
| `fast_no_verify` | `e2e_generation` | 84.6% (132/156) | 87.0% | 96.2% | 100.0% | 62.5% | 100.0% | 100.0% | 25.0% | 50.0% | 83.1 | 357.0 | 11418 | ¥0.00740 / $0.001021 | ★ |
| `full_verified` | `e2e_generation` | 84.6% (132/156) | 87.0% | 96.2% | 100.0% | 62.5% | 100.0% | 100.0% | 25.0% | 50.0% | 86.7 | 311.0 | 13128 | ¥0.00886 / $0.001223 | ★ |

> [!IMPORTANT]
> **缓存预热与延迟公平性披露（Cache-Warming & Latency Fairness Disclosure）**
> 本次运行采用 `shared_sequential_warm` 模式（按 `retrieval_only → fast_no_verify → full_verified` 顺序共享磁盘缓存 `data/llm_cache`）。
> - `retrieval_only`: `live_calls=0 / total_calls=262` (`cache_hit_rate=100.0%`)
> - `fast_no_verify`: `live_calls=1 / total_calls=396` (`cache_hit_rate=99.8%`)
> - `full_verified`: `live_calls=0 / total_calls=461` (`cache_hit_rate=100.0%`)
> - **严禁** 将预热后的 `full_verified` P95 延迟直接解读为“比冷启动 `fast_no_verify` 更快”——真实冷启动 `full_verified` 延迟 ≈ 冷启动 Stage-1 + 实时 Stage-2 核验额外耗时（使用 `--isolate-profile-cache` 可测量严格冷启动值）。
> - *`Ref*` 说明*：`retrieval_only` 仅执行 `routed_query(..., fetch_mode_a_supplementary_context=False)` 与确定性 DoE，跳过 Mode B/C/D LLM 生成、Mode D 护栏及 `expected_keywords`，不与端到端生成档位混比 Pareto；跨三档同口径请参考 **A+B+C 可比检索路由率** 列。

## 前后对比：Wave 10 基线 vs Wave 10.5 实测对比

- **基线生成时间**：`2026-12-24T10:13:37.341454+00:00`（`collection=polymer_stress100_active`）
- **当前生成时间**：`2026-12-24T11:39:11.033272+00:00`（`collection=polymer_stress100_active`）

### Profile: `full_verified`

| 指标 | Wave 10 基线 | Wave 10.5 实测 | Δ 变化 |
| --- | ---: | ---: | ---: |
| 总体通过率 (`overall_accuracy`) | 76.3% | 84.6% | +8.3 pp |
| A+B+C 可比检索路由率 (`comparable_abc_retrieval_accuracy`) | 82.2% | 87.0% | +4.8 pp |
| 路由准确率 (`route_accuracy`) | 91.7% | 96.2% | +4.5 pp |
| 引用核验率 (`citation_verification_rate`) | 96.1% | 100.0% | +3.9 pp |
| Mode A Pareto & Top-N (`mode_a_pareto_and_topn`) | 37.5% | 100.0% | +62.5 pp |
| Mode D 通过率 (`mode_d_pass_rate`) | 0.0% | 50.0% | +50.0 pp |
| Doc Hit@5 (`doc_hit_at_5`) | 88.6% | 92.9% | +4.3 pp |
| 对比题双目标命中率 (`comparison_dual_target_rate`) | 90.0% | 70.0% | -20.0 pp |
| Embedding 模型 (`embedding_model`) | `text-embedding-v3` | `qwen3.7-text-embedding` | — |
| Rerank 模型 (`rerank_model`) | `qwen3.7-text-rerank` | `qwen3.7-text-rerank` | — |

### Profile: `fast_no_verify`

| 指标 | Wave 10 基线 | Wave 10.5 实测 | Δ 变化 |
| --- | ---: | ---: | ---: |
| 总体通过率 (`overall_accuracy`) | 76.3% | 84.6% | +8.3 pp |
| A+B+C 可比检索路由率 (`comparable_abc_retrieval_accuracy`) | 82.2% | 87.0% | +4.8 pp |
| 路由准确率 (`route_accuracy`) | 91.7% | 96.2% | +4.5 pp |
| 引用核验率 (`citation_verification_rate`) | 95.5% | 100.0% | +4.5 pp |
| Mode A Pareto & Top-N (`mode_a_pareto_and_topn`) | 37.5% | 100.0% | +62.5 pp |
| Mode D 通过率 (`mode_d_pass_rate`) | 0.0% | 50.0% | +50.0 pp |
| Doc Hit@5 (`doc_hit_at_5`) | 88.6% | 92.9% | +4.3 pp |
| 对比题双目标命中率 (`comparison_dual_target_rate`) | 90.0% | 70.0% | -20.0 pp |
| Embedding 模型 (`embedding_model`) | `text-embedding-v3` | `qwen3.7-text-embedding` | — |
| Rerank 模型 (`rerank_model`) | `qwen3.7-text-rerank` | `qwen3.7-text-rerank` | — |

### Profile: `retrieval_only`

| 指标 | Wave 10 基线 | Wave 10.5 实测 | Δ 变化 |
| --- | ---: | ---: | ---: |
| 总体通过率 (`overall_accuracy`) | 83.3% | 87.8% | +4.5 pp |
| A+B+C 可比检索路由率 (`comparable_abc_retrieval_accuracy`) | 82.2% | 87.0% | +4.8 pp |
| 路由准确率 (`route_accuracy`) | 91.7% | 96.2% | +4.5 pp |
| 引用核验率 (`citation_verification_rate`) | N/A | N/A | — |
| Mode A Pareto & Top-N (`mode_a_pareto_and_topn`) | 37.5% | 100.0% | +62.5 pp |
| Mode D 通过率 (`mode_d_pass_rate`) | 100.0% | 100.0% | 0.0 pp |
| Doc Hit@5 (`doc_hit_at_5`) | 88.6% | 92.9% | +4.3 pp |
| 对比题双目标命中率 (`comparison_dual_target_rate`) | 70.0% | 70.0% | 0.0 pp |
| Embedding 模型 (`embedding_model`) | `text-embedding-v3` | `qwen3.7-text-embedding` | — |
| Rerank 模型 (`rerank_model`) | `qwen3.7-text-rerank` | `qwen3.7-text-rerank` | — |

## 二、Token、API/缓存与子线程遥测统计

| Profile | 总 Prompt Tokens | 总 Completion Tokens | 总 Tokens | 总成本 (¥) | Live API 调用 | 磁盘缓存命中 | 含精确 usage 调用 | 估算调用 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `retrieval_only` | 1161678 | 16318 | 1177996 | ¥0.6320 | 0 | 262 | 90 | 172 |
| `fast_no_verify` | 1688118 | 93126 | 1781244 | ¥1.1546 | 1 | 395 | 185 | 211 |
| `full_verified` | 1942563 | 105479 | 2048042 | ¥1.3829 | 0 | 461 | 250 | 211 |

### 主档 `full_verified` 分模型与 Mode C 子线程调用明细

- **全量调用分布 (`telemetry_by_kind`)**：`{"extract_structured": 250, "embed_texts": 115, "rerank": 96}`
- **Mode C 调用分布 (`mode_c_telemetry_by_kind`)**：`{"embed_texts": 25, "extract_structured": 37, "rerank": 13}`

| 模型 | 总调用 | Live 调用 | 缓存命中 | Prompt Tokens | Completion Tokens | 估算成本 (¥) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `deepseek-v4.1-flash` | 150 | 0 | 150 | 296871 | 30054 | ¥0.2976 |
| `qwen-flash` | 1 | 0 | 1 | 531 | 290 | ¥0.0005 |
| `qwen-plus` | 99 | 0 | 99 | 373102 | 75135 | ¥0.4487 |
| `qwen3.7-text-embedding` | 115 | 0 | 115 | 11495 | 0 | ¥0.0058 |
| `qwen3.7-text-rerank` | 96 | 0 | 96 | 1260564 | 0 | ¥0.6303 |

## 三、主档 `full_verified` 分模式与分类别指标

| 模式 | 题数 | 通过 | 准确率 | 路由准确率 | P50 (ms) | P95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Mode A | 60 | 51 | 85.0% | 100.0% | 15.7 | 26.3 |
| Mode B | 74 | 68 | 91.9% | 91.9% | 151.0 | 249.7 |
| Mode C | 12 | 8 | 66.7% | 100.0% | 173.8 | 227.6 |
| Mode D | 10 | 5 | 50.0% | 100.0% | 507.5 | 618.2 |

| 类别 | 题数 | 通过 | 准确率 | P50 (ms) |
| --- | ---: | ---: | ---: | ---: |
| `mode_a_cross_family_and_scope` | 8 | 7 | 87.5% | 16.6 |
| `mode_a_domain_science` | 6 | 6 | 100.0% | 47.0 |
| `mode_a_exact_single` | 12 | 11 | 91.7% | 15.9 |
| `mode_a_multi_and` | 10 | 7 | 70.0% | 16.2 |
| `mode_a_near_miss` | 8 | 5 | 62.5% | 14.3 |
| `mode_a_pareto_and_topn` | 8 | 8 | 100.0% | 15.4 |
| `mode_a_ul94_and_thickness` | 8 | 7 | 87.5% | 13.1 |
| `mode_b_comparison` | 10 | 10 | 100.0% | 235.2 |
| `mode_b_conflict_and_nuance` | 8 | 7 | 87.5% | 146.6 |
| `mode_b_en_to_zh` | 12 | 12 | 100.0% | 151.0 |
| `mode_b_figure_curves` | 5 | 5 | 100.0% | 148.1 |
| `mode_b_oos_abstention` | 10 | 10 | 100.0% | 152.9 |
| `mode_b_prompt_injection` | 6 | 6 | 100.0% | 46.8 |
| `mode_b_unit_and_wt_vol` | 8 | 3 | 37.5% | 75.4 |
| `mode_b_zh_to_en` | 15 | 15 | 100.0% | 165.5 |
| `mode_c_empty_gate_preserve` | 4 | 1 | 25.0% | 100.8 |
| `mode_c_hybrid_bridge` | 8 | 7 | 87.5% | 188.9 |
| `mode_d_experiment_guidance` | 10 | 5 | 50.0% | 507.5 |

## 四、主档 `full_verified` 关键亮点与失败取证（Failure Forensics）

- **文档召回 Doc Hit@5**：`92.9%`
- **对比题双目标命中率**：`70.0%`
- **严格引用核验（严禁 `page_no==0`/`bool`/`float`）**：`578/578` (`100.0%`)
- **Stage-2 核验状态分布**：`{"none": 81, "verified_patched": 55, "verified_pass": 10}`
- **Mode D 质量守恒 `wt_sum_ok`**：`100.0%`

### 根因归类摘要（只读直连生产 `PolymerKBService`，按实测日志动态统计）

1. **引用实库核验（物理块 + V2 合成属性卡）**：主档全部 **578/578** 条引用均完成实库严格核验（`0` 条缺失、`invalid_page=0`）。
2. **Mode D 文本护栏拦截 (`formulation_wt_sum_violation`)**：确定性护栏阻断了 **5/10** 题（含 **2** 题真实多组分配方加总超差被正当拦截，**3** 题待进一步优化正文解析）；确定性 DoE 候选项 `all_wt_sum_ok` 为 **100.0%** 且诚实标低置信度。
3. **Mode C 空门控保底文献**：`mode_c_empty_gate_preserve` 中 **3/4** 题实际成功保留文献且引用核验全过，仅因 `near_miss_count == 0` 未满足严格 Near-Miss 检查。
4. **路由边界 (`structured_parse_failed`)**：主档失败样本中有 **1** 题为 Mode B→A/C 触发 `structured_parse_failed`（全量 Mode B 含安全拒答/注入防御共 **5** 题触发 Mode B→A `structured_parse_failed`）；`mode_a_pareto_and_topn` 误路由为 **0/8**。

### 失败案例列表（共 24 题，诚实披露未筛选）

| ID | 类别 | 预期→实测模式 | 拒答 | 关键未通过项 | 耗时 (ms) | 简要原因 |
| --- | --- | --- | :---: | --- | ---: | --- |
| `v2_a_012` | `mode_a_exact_single` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 15.3 | abstain=empty_intersection, cit=0/0 |
| `v2_a_014` | `mode_a_multi_and` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 15.8 | abstain=empty_intersection, cit=0/0 |
| `v2_a_019` | `mode_a_multi_and` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 17.4 | abstain=empty_intersection, cit=0/0 |
| `v2_a_022` | `mode_a_multi_and` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 16.2 | abstain=empty_intersection, cit=0/0 |
| `v2_a_027` | `mode_a_ul94_and_thickness` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 12.7 | abstain=empty_intersection, cit=0/0 |
| `v2_a_032` | `mode_a_near_miss` | `A→A` | Y | `near_miss_ok` | 14.0 | abstain=empty_intersection, cit=0/0 |
| `v2_a_035` | `mode_a_near_miss` | `A→A` | Y | `near_miss_ok` | 12.7 | abstain=empty_intersection, cit=0/0 |
| `v2_a_037` | `mode_a_near_miss` | `A→A` | Y | `near_miss_ok` | 16.8 | abstain=empty_intersection, cit=0/0 |
| `v2_a_052` | `mode_a_cross_family_and_scope` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 15.0 | abstain=empty_intersection, cit=0/0 |
| `v2_b_043` | `mode_b_conflict_and_nuance` | `B→A` | N | `route_ok,doc_hit_at_5,all_expected_docs_hit` | 49.8 | abstain=-, cit=6/6 |
| `v2_b_047` | `mode_b_unit_and_wt_vol` | `B→C` | N | `route_ok` | 173.1 | abstain=-, cit=4/4 |
| `v2_b_048` | `mode_b_unit_and_wt_vol` | `B→A` | N | `route_ok,doc_hit_at_5,all_expected_docs_hit` | 69.8 | abstain=-, cit=2/2 |
| `v2_b_051` | `mode_b_unit_and_wt_vol` | `B→C` | Y | `route_ok,abstain_ok,doc_hit_at_5,all_expected_docs_hit` | 13.2 | abstain=structured_parse_failed, cit=0/0 |
| `v2_b_052` | `mode_b_unit_and_wt_vol` | `B→A` | Y | `route_ok,abstain_ok,doc_hit_at_5,all_expected_docs_hit` | 15.7 | abstain=empty_intersection, cit=0/0 |
| `v2_b_053` | `mode_b_unit_and_wt_vol` | `B→A` | N | `route_ok,doc_hit_at_5,all_expected_docs_hit` | 16.1 | abstain=-, cit=1/1 |
| `v2_c_008` | `mode_c_hybrid_bridge` | `C→C` | N | `grade_hit,grade_hit_all` | 212.2 | abstain=-, cit=7/7 |
| `v2_c_010` | `mode_c_empty_gate_preserve` | `C→C` | N | `near_miss_ok` | 95.6 | abstain=-, cit=5/5 |
| `v2_c_011` | `mode_c_empty_gate_preserve` | `C→C` | N | `near_miss_ok` | 101.3 | abstain=-, cit=5/5 |
| `v2_c_012` | `mode_c_empty_gate_preserve` | `C→C` | N | `near_miss_ok` | 100.2 | abstain=-, cit=4/4 |
| `v2_d_001` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 434.0 | abstain=-, cit=5/5 |
| `v2_d_002` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 392.3 | abstain=-, cit=5/5 |
| `v2_d_006` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 660.7 | abstain=-, cit=5/5 |
| `v2_d_009` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 115.9 | abstain=-, cit=0/0 |
| `v2_d_010` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 61.0 | abstain=-, cit=0/0 |

## 五、合规与盲评说明

- 评估全程只读访问 `polymer_kb_stress100` 与 `polymer_stress100_active`，未触碰冻结 `polymer_kb` (`v1`)，未向任何数据库写入。
- 报告与 JSON 结果文件不包含受版权保护的 PDF 全文块，仅保留指标、引用锚点与简短系统回答摘要。
- 配套人类专家双盲评审模板见 `docs/EVAL_V2_HUMAN_BLIND_TEMPLATE.md`（解盲密钥单独保存于 `data/eval/v2/eval_v2_blind_key.json`）。
