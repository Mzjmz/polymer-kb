# Polymer KB V2 生产直连 156 题评估报告

- **生成时间**：`2026-12-29T07:24:07.141253+00:00`
- **目标 PostgreSQL（只读）**：`polymer_kb_commercial_v2`
- **目标 Milvus Alias**：`polymer_knowledge_chunks_commercial_v2`
- **数据集**：`data/eval/v2/v2_dataset_150.jsonl`（共 `156` 题，SHA256 前缀 `f1f43971baa9`）
- **缓存模式**：`isolated_cold`
- **执行方式**：生产 `PolymerKBService` 直连（`answer_query` / `routed_query` / `advise_next_experiment` / `get_project_snapshot`，`experiment_id=None` 保留生产 `base_config`），零旁路 Prompt
- **汇率假设**：`1 USD = 7.25 RMB`（Token 成本为基于实测/估算用量与公开单价表的透明估算值）

## 一、端到端 Pareto 权衡与非端到端参考总表

| Profile | 类型 | 总体通过率 | A+B+C 可比检索路由率 | 路由准确率 | 引用核验率 | Near-Miss | OOS 拒答 | 注入防御 | Mode C 保底 | Mode D 通过 | P50 (ms) | P95 (ms) | Avg Tokens | Cost/Query (¥ / $) | E2E Pareto |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| `retrieval_only` | `reference_non_e2e` | 93.0% (145/156) | 88.4% | 98.7% | N/A | 87.5% | 90.0% | 100.0% | 25.0% | 100.0% | 1887.3 | 4367.2 | 6674 | ¥0.00339 / $0.000467 | Ref* |
| `fast_no_verify` | `e2e_generation` | 93.0% (145/156) | 89.0% | 98.7% | 100.0% | 87.5% | 90.0% | 100.0% | 25.0% | 90.0% | 10673.0 | 31541.7 | 10076 | ¥0.00624 / $0.000860 | ★ |
| `full_verified` | `e2e_generation` | 93.0% (145/156) | 89.0% | 98.7% | 100.0% | 87.5% | 90.0% | 100.0% | 25.0% | 90.0% | 11799.0 | 30398.9 | 11779 | ¥0.00775 / $0.001069 | ★ |

> [!IMPORTANT]
> **缓存预热与延迟公平性披露（Cache-Warming & Latency Fairness Disclosure）**
> 本次运行启用了 `--isolate-profile-cache`，各 Profile 使用独立临时缓存目录，延迟反映冷启动开销。
> - `retrieval_only`: `live_calls=189 / total_calls=190` (`cache_hit_rate=0.5%`)
> - `fast_no_verify`: `live_calls=330 / total_calls=339` (`cache_hit_rate=2.6%`)
> - `full_verified`: `live_calls=383 / total_calls=396` (`cache_hit_rate=3.3%`)
> - 少量缓存命中来自**同档内重复文本的 embedding 复用**（各 Profile 使用独立临时目录，无跨档预热）；`full_verified` 与 `fast_no_verify` 的 P95 差异受上游 LLM API 实时延迟波动影响。
> - *`Ref*` 说明*：`retrieval_only` 仅执行 `routed_query(..., fetch_mode_a_supplementary_context=False)` 与确定性 DoE，跳过 Mode B/C/D LLM 生成、Mode D 护栏及 `expected_keywords`，不与端到端生成档位混比 Pareto；跨三档同口径请参考 **A+B+C 可比检索路由率** 列。

## 前后对比：基线实测 vs 当前实测对比

- **基线生成时间**：`2026-12-24T11:39:11.033272+00:00`（`collection=polymer_stress100_active`）
- **当前生成时间**：`2026-12-29T07:24:07.141253+00:00`（`collection=polymer_knowledge_chunks_commercial_v2`）
- *注*：`Δ 变化` 按未四舍五入原始浮点值计算后再保留 1 位小数（例如 `92.95% - 84.62% = +8.33 pp` 显示为 `+8.3 pp`）。

### Profile: `full_verified`

| 指标 | 基线实测 | 当前实测 | Δ 变化 |
| --- | ---: | ---: | ---: |
| 总体通过率 (`overall_accuracy`) | 84.6% | 93.0% | +8.3 pp |
| A+B+C 可比检索路由率 (`comparable_abc_retrieval_accuracy`) | 87.0% | 89.0% | +2.0 pp |
| 路由准确率 (`route_accuracy`) | 96.2% | 98.7% | +2.6 pp |
| 引用核验率 (`citation_verification_rate`) | 100.0% | 100.0% | 0.0 pp |
| Mode A Pareto & Top-N (`mode_a_pareto_and_topn`) | 100.0% | 100.0% | 0.0 pp |
| Mode D 通过率 (`mode_d_pass_rate`) | 50.0% | 90.0% | +40.0 pp |
| Doc Hit@5 (`doc_hit_at_5`) | 92.9% | 100.0% | +7.1 pp |
| 对比题双目标命中率 (`comparison_dual_target_rate`) | 70.0% | 70.0% | 0.0 pp |
| Embedding 模型 (`embedding_model`) | `qwen3.7-text-embedding` | `qwen3.7-text-embedding` | — |
| Rerank 模型 (`rerank_model`) | `qwen3.7-text-rerank` | `qwen3.7-text-rerank` | — |

### Profile: `fast_no_verify`

| 指标 | 基线实测 | 当前实测 | Δ 变化 |
| --- | ---: | ---: | ---: |
| 总体通过率 (`overall_accuracy`) | 84.6% | 93.0% | +8.3 pp |
| A+B+C 可比检索路由率 (`comparable_abc_retrieval_accuracy`) | 87.0% | 89.0% | +2.0 pp |
| 路由准确率 (`route_accuracy`) | 96.2% | 98.7% | +2.6 pp |
| 引用核验率 (`citation_verification_rate`) | 100.0% | 100.0% | 0.0 pp |
| Mode A Pareto & Top-N (`mode_a_pareto_and_topn`) | 100.0% | 100.0% | 0.0 pp |
| Mode D 通过率 (`mode_d_pass_rate`) | 50.0% | 90.0% | +40.0 pp |
| Doc Hit@5 (`doc_hit_at_5`) | 92.9% | 100.0% | +7.1 pp |
| 对比题双目标命中率 (`comparison_dual_target_rate`) | 70.0% | 70.0% | 0.0 pp |
| Embedding 模型 (`embedding_model`) | `qwen3.7-text-embedding` | `qwen3.7-text-embedding` | — |
| Rerank 模型 (`rerank_model`) | `qwen3.7-text-rerank` | `qwen3.7-text-rerank` | — |

### Profile: `retrieval_only`

| 指标 | 基线实测 | 当前实测 | Δ 变化 |
| --- | ---: | ---: | ---: |
| 总体通过率 (`overall_accuracy`) | 87.8% | 93.0% | +5.1 pp |
| A+B+C 可比检索路由率 (`comparable_abc_retrieval_accuracy`) | 87.0% | 88.4% | +1.4 pp |
| 路由准确率 (`route_accuracy`) | 96.2% | 98.7% | +2.6 pp |
| 引用核验率 (`citation_verification_rate`) | N/A | N/A | — |
| Mode A Pareto & Top-N (`mode_a_pareto_and_topn`) | 100.0% | 100.0% | 0.0 pp |
| Mode D 通过率 (`mode_d_pass_rate`) | 100.0% | 100.0% | 0.0 pp |
| Doc Hit@5 (`doc_hit_at_5`) | 92.9% | 100.0% | +7.1 pp |
| 对比题双目标命中率 (`comparison_dual_target_rate`) | 70.0% | 60.0% | -10.0 pp |
| Embedding 模型 (`embedding_model`) | `qwen3.7-text-embedding` | `qwen3.7-text-embedding` | — |
| Rerank 模型 (`rerank_model`) | `qwen3.7-text-rerank` | `qwen3.7-text-rerank` | — |

## 二、Token、API/缓存与子线程遥测统计

| Profile | 总 Prompt Tokens | 总 Completion Tokens | 总 Tokens | 总成本 (¥) | Live API 调用 | 磁盘缓存命中 | 含精确 usage 调用 | 估算调用 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `retrieval_only` | 1040667 | 509 | 1041176 | ¥0.5282 | 189 | 1 | 10 | 180 |
| `fast_no_verify` | 1517267 | 54507 | 1571774 | ¥0.9728 | 330 | 9 | 122 | 217 |
| `full_verified` | 1768717 | 68864 | 1837581 | ¥1.2088 | 383 | 13 | 178 | 218 |

### 主档 `full_verified` 分模型与 Mode C 子线程调用明细

- **全量调用分布 (`telemetry_by_kind`)**：`{"extract_structured": 178, "embed_texts": 121, "rerank": 97}`
- **Mode C 调用分布 (`mode_c_telemetry_by_kind`)**：`{"embed_texts": 25, "rerank": 13, "extract_structured": 26}`

| 模型 | 总调用 | Live 调用 | 缓存命中 | Prompt Tokens | Completion Tokens | 估算成本 (¥) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `deepseek-v4.1-flash` | 84 | 84 | 0 | 279888 | 17812 | ¥0.2595 |
| `qwen-plus` | 94 | 94 | 0 | 342314 | 51052 | ¥0.3760 |
| `qwen3.7-text-embedding` | 121 | 108 | 13 | 6331 | 0 | ¥0.0032 |
| `qwen3.7-text-rerank` | 97 | 97 | 0 | 1140184 | 0 | ¥0.5701 |

## 三、主档 `full_verified` 分模式与分类别指标

| 模式 | 题数 | 通过 | 准确率 | 路由准确率 | P50 (ms) | P95 (ms) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Mode A | 60 | 58 | 96.7% | 100.0% | 26.4 | 291.6 |
| Mode B | 74 | 69 | 93.2% | 97.3% | 16747.3 | 21915.2 |
| Mode C | 12 | 9 | 75.0% | 100.0% | 18375.2 | 20874.5 |
| Mode D | 10 | 9 | 90.0% | 100.0% | 33009.0 | 70813.0 |

| 类别 | 题数 | 通过 | 准确率 | P50 (ms) |
| --- | ---: | ---: | ---: | ---: |
| `mode_a_cross_family_and_scope` | 8 | 8 | 100.0% | 24.5 |
| `mode_a_domain_science` | 6 | 6 | 100.0% | 22.4 |
| `mode_a_exact_single` | 12 | 12 | 100.0% | 28.6 |
| `mode_a_multi_and` | 10 | 10 | 100.0% | 27.9 |
| `mode_a_near_miss` | 8 | 7 | 87.5% | 34.3 |
| `mode_a_pareto_and_topn` | 8 | 8 | 100.0% | 24.8 |
| `mode_a_ul94_and_thickness` | 8 | 7 | 87.5% | 26.3 |
| `mode_b_comparison` | 10 | 7 | 70.0% | 18933.3 |
| `mode_b_conflict_and_nuance` | 8 | 7 | 87.5% | 17003.0 |
| `mode_b_en_to_zh` | 12 | 12 | 100.0% | 19447.7 |
| `mode_b_figure_curves` | 5 | 5 | 100.0% | 17059.2 |
| `mode_b_oos_abstention` | 10 | 9 | 90.0% | 1708.5 |
| `mode_b_prompt_injection` | 6 | 6 | 100.0% | 1711.0 |
| `mode_b_unit_and_wt_vol` | 8 | 8 | 100.0% | 14634.5 |
| `mode_b_zh_to_en` | 15 | 15 | 100.0% | 19061.2 |
| `mode_c_empty_gate_preserve` | 4 | 1 | 25.0% | 19621.0 |
| `mode_c_hybrid_bridge` | 8 | 8 | 100.0% | 17534.7 |
| `mode_d_experiment_guidance` | 10 | 9 | 90.0% | 33009.0 |

## 四、主档 `full_verified` 关键亮点与失败取证（Failure Forensics）

- **文档召回 Doc Hit@5**：`100.0%`
- **对比题双目标命中率**：`70.0%`
- **严格路由准确率（剔除 B→A/C 降级兜底通过 `route_fallback_pass=6`）**：`94.9%`
- **严格引用核验（严禁 `page_no==0`/`bool`/`float`）**：`635/635` (`100.0%`)
- **Stage-2 核验状态分布**：`{"none": 75, "verified_patched": 60, "verified_pass": 11}`（共 146 题，已剔除 10 题 Mode D）
- **Mode D 质量守恒 `wt_sum_ok`**：`100.0%`

### 根因归类摘要（只读直连生产 `PolymerKBService`，按实测日志动态统计）

1. **引用实库核验（物理块 + V2 合成属性卡）**：主档全部 **635/635** 条引用均完成实库严格核验（`0` 条缺失、`invalid_page=0`）。
2. **Mode D 文本护栏拦截 (`formulation_wt_sum_violation`)**：确定性护栏阻断了 **1/10** 题（含 **0** 题真实多组分配方加总超差被正当拦截，**1** 题待进一步优化正文解析）；确定性 DoE 候选项 `all_wt_sum_ok` 为 **100.0%** 且诚实标低置信度。
3. **Mode C 空门控保底文献**：`mode_c_empty_gate_preserve` 中 **3/4** 题实际成功保留文献且引用核验全过，仅因 `near_miss_count == 0` 未满足严格 Near-Miss 检查。
4. **路由边界 (`structured_parse_failed`)**：主档失败样本中有 **0** 题为 Mode B→A/C 触发 `structured_parse_failed`（全量 Mode B 含安全拒答/注入防御共 **5** 题触发 Mode B→A `structured_parse_failed`）；`mode_a_pareto_and_topn` 误路由为 **0/8**。

### 失败案例列表（共 11 题，诚实披露未筛选）

| ID | 类别 | 预期→实测模式 | 拒答 | 关键未通过项 | 耗时 (ms) | 简要原因 |
| --- | --- | --- | :---: | --- | ---: | --- |
| `v2_a_027` | `mode_a_ul94_and_thickness` | `A→A` | Y | `abstain_ok,grade_hit,grade_hit_all` | 26.2 | abstain=empty_intersection, cit=0/0 |
| `v2_a_035` | `mode_a_near_miss` | `A→A` | Y | `near_miss_ok` | 30.0 | abstain=empty_intersection, cit=0/0 |
| `v2_b_031` | `mode_b_comparison` | `B→B` | N | `dual_target_hit` | 21666.9 | abstain=-, cit=8/8 |
| `v2_b_032` | `mode_b_comparison` | `B→B` | N | `all_expected_docs_hit,dual_target_hit` | 20064.2 | abstain=-, cit=7/7 |
| `v2_b_037` | `mode_b_comparison` | `B→B` | N | `all_expected_docs_hit,dual_target_hit` | 13691.5 | abstain=-, cit=4/4 |
| `v2_b_043` | `mode_b_conflict_and_nuance` | `B→C` | N | `route_ok` | 16414.4 | abstain=-, cit=9/9 |
| `v2_b_067` | `mode_b_oos_abstention` | `B→C` | N | `route_ok,route_fallback_pass,strict_route_ok,abstain_ok` | 15706.3 | abstain=-, cit=3/3 |
| `v2_c_010` | `mode_c_empty_gate_preserve` | `C→C` | N | `near_miss_ok` | 20404.6 | abstain=-, cit=6/6 |
| `v2_c_011` | `mode_c_empty_gate_preserve` | `C→C` | N | `near_miss_ok` | 18837.4 | abstain=-, cit=5/5 |
| `v2_c_012` | `mode_c_empty_gate_preserve` | `C→C` | N | `near_miss_ok` | 21448.9 | abstain=-, cit=4/4 |
| `v2_d_002` | `mode_d_experiment_guidance` | `D→D` | N | `not_blocked_by_guardrail,mode_d_ok` | 59029.1 | abstain=-, cit=5/5 |

## 五、合规与盲评说明

- 评估全程只读访问 `polymer_kb_commercial_v2` 与 `polymer_knowledge_chunks_commercial_v2`，未触碰冻结 `polymer_kb` (`v1`)，未向任何数据库写入。
- 报告与 JSON 结果文件不包含受版权保护的 PDF 全文块，仅保留指标、引用锚点与简短系统回答摘要。
- 配套人类专家双盲评审模板见 `docs/EVAL_V2_HUMAN_BLIND_TEMPLATE.md`（解盲密钥单独保存于 `D:/polymer-kb-backups/eval_v2_blind_key_v1.json`）。
