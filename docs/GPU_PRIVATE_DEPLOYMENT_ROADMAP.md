# Polymer-KB GPU 算力与内网私有化部署演进路线图（预留归档）

> **状态**：📌 **已归档预留（暂不执行）**  
> **创建日期**：2026-12-24  
> **适用阶段**：当项目完成「无 GPU 本地召回与系统底座优化（Wave 9–11）」，并决定**租用云端 GPU 服务器**或**采购/接入企业内网 GPU 算力**时启动。  
> **核心目标**：实现**机密配方与实验数据 100% 不出域**、打破公网 API 并发与成本上限、解锁本地 `BGE-M3` 神经稀疏召回 + 两级级联精排 + 异构本地核验 + 本地 GPU 多模态文档/图表解析。

---

## 一、为什么要单列 GPU 阶段（以及为什么现在先不做）

当前无 GPU 阶段（Windows CPU + Docker PG 16 + Milvus 2.5.4 + DashScope API）完全可以把**召回算法、双语改写、DBSF/Max-Dominant 融合、`qwen3-rerank` 精排、Parent-Child 切块、Mode A/C/D 逻辑与企业网关治理**全部做到准生产水准；但以下 5 类瓶颈从物理上依赖 GPU 算力，待未来租用或自建 GPU 时一次性补齐：

1. **数据主权与机密合规（核心驱动力）**：企业内部未公开配方（`project:*`）与未发表专利文献不能明文 POST 到公网 LLM / Embedding / Rerank / MinerU 接口。
2. **高并发低延迟与成本封顶**：100+ 研发并发查询或大批量论文/TDS 入库时，云端按 token 计费且易触发 429 限流；私有 GPU 固定成本摊销更低、内网 RTT 从 `300–800 ms` 降至 `< 30 ms`。
3. **Learned Sparse 神经稀疏检索（Path 3）**：`BGE-M3` / `SPLADE++` 在 CPU 上推理过慢，上 GPU 后可单次前向同时生成 `Dense + Lexical Sparse` 向量，直接补齐 BM25 字面匹配的语义断层。
4. **两级级联精排（Cascade Rerank）**：允许把融合候选池进一步放大至 `Top-100`，先经毫秒级模型筛至 `Top-20`，再经大参数 Cross-Encoder 精排，兼顾召回天花板与低延迟。
5. **本地多模态解析与图表曲线理解**：摆脱公网 MinerU API 与云端 VLM，本地 GPU 批量完成 PDF 版面解析 + DSC/TGA/DMA/应力-应变曲线/SEM 图表结构化提取。

---

## 二、GPU 算力档位选型参考（租用云服务器 vs 内网自购）

| 算力档位 | 典型硬件（租用/本地） | 显存预算 | 推荐部署模型组合 | 适用规模与场景 |
| :--- | :--- | :---: | :--- | :--- |
| **档位 A：高性价比单卡（起步首选）** | 1 × RTX 4090 / L20 / A10（24 GB）<br>*(或按需租用 AutoDL / 阿里云 PAI / 火山引擎)* | 24 GB | • **Embedding + Sparse**：`BGE-M3`（FP16 ~2.3 GB）<br>• **Reranker**：`Qwen3-Reranker-0.6B` 或 `4B`（AWQ/FP16 ~2–8 GB）<br>• **LLM（生成/核验）**：`Qwen3-14B` / `Qwen2.5-14B-Instruct`（AWQ 4-bit ~10 GB，vLLM） | 10–30 人小团队全离线私密部署；或仅把 Embedding/Rerank/MinerU 放本地，非机密公开文献继续走云 API 混合部署 |
| **档位 B：企业标准双卡（推荐生产）** | 2 × L20 / 4090（48 GB）或 1 × L40S / A6000（48 GB） | 48 GB | • **卡 1（检索 + 多模态）**：`BGE-M3`（2.3 GB）+ `Qwen3-Reranker-4B`（8 GB）+ 本地 `MinerU`（6 GB）+ `Qwen2.5-VL-7B`（16 GB，离线调度复用）<br>• **卡 2（异构双模型）**：`Qwen3-32B`（AWQ ~19 GB）+ 轻量异构核验模型 `DeepSeek-R1-Distill-Qwen-14B` / `GLM-4-9B`（AWQ ~8–10 GB） | 50–150 人研发团队稳定并发；**实现真·全链路离线 + 真·异构二阶段核验** |
| **档位 C：科研高吞吐集群（远期）** | 2 × A100 / H20（80 GB × 2） | 160 GB | • `Qwen3-Embedding-8B` + `BGE-M3`（Lexical Sparse）<br>• 两级精排：`Qwen3-Reranker-0.6B` → `Qwen3-Reranker-8B`<br>• 生成 `Qwen3-72B` / `DeepSeek-V3`（量化）+ 独立核验模型<br>• 本地 `Qwen2.5-VL-72B` 批量精读复杂相图/谱图 + 可选 ColQwen2 视觉文档索引 | 跨事业部知识底座、万篇级论文与企业历史实验档案全量离线入库与高并发问答 |

---

## 三、GPU 专属算法与模型栈重构蓝图

### 3.1 检索底座：从“云端 Dense + BM25”升级为“本地四路（Dense + 双语 BM25 + BGE-M3 Learned Sparse + Exact）”
- **模型服务化**：使用 **TEI（Text Embeddings Inference）** 或 **Xinference / vLLM** 暴露 OpenAI 兼容 `/v1/embeddings` 与自定义 `/v1/sparse-encode`、`/v1/rerank` 端点。
- **Learned Sparse 落地（Milvus 2.5+ 原生支持）**：
  - 在 V2/V3 Milvus 集合中新增 `learned_sparse_vector: SPARSE_FLOAT_VECTOR`（索引 `SPARSE_INVERTED_INDEX`, `metric_type="IP"`）；
  - 每次入库调 `BGE-M3` 单次前向同时吐出 `1024-d Dense` 与 `Lexical Weights`（字典 `{token_id: weight}`）；
  - 查询期与 Dense、中/英 BM25、Exact `TEXT_MATCH` 一并进入 **DBSF 单层融合**（典型机理权重：`Dense 0.40 / Learned Sparse 0.25 / BM25 0.25 / Exact 0.10`）。
- **收益**：解决高分子同义表达与隐含机理词失配（如查“阻燃机理”自动在稀疏向量激活 `char` / `intumescent` / `LOI` / `phosphorus`），无需依赖 LLM 扩词。

### 3.2 两级级联精排（Cascade Rerank）
- **Stage-1 快排（`< 40 ms`）**：融合池扩大至 `Top-100`，使用 `BGE-M3` ColBERT MaxSim 或 `Qwen3-Reranker-0.6B`（TEI/vLLM 批量推理）快速压至 `Top-20`。
- **Stage-2 高精排（`< 150 ms`）**：使用 `Qwen3-Reranker-4B/8B`（带高分子科学 `instruct`）对 `Top-20` 做最终排序与双阈值 CRAG 判别。
- **标定纪律**：切换模型后必须在冻结 V2 评测集上重扫 ROC/PR 曲线，重新标定 `τ_low` / `τ_high` / `τ_floor`，严禁沿用旧模型阈值。

### 3.3 私有化异构生成 + 异构核验（彻底消灭同源盲区）
- **生成层（Stage-1）**：vLLM 部署主生成模型（支持 Prefix Caching 复用系统提示词 + Structured Outputs 约束 JSON）。
- **核验层（Stage-2）**：强制采用**不同模型家族**（如主生成用 Qwen3，核验用 GLM-4 / DeepSeek-Distill 或专用轻量 NLI/Hallucination 分类器如 `HHEM-2.1` / `DeBERTa-v3-NLI`），降低同源幻觉互相背书概率。
- **改写层（Query Planner）**：使用极小参数本地模型（如 `Qwen3-4B` / `Qwen2.5-7B-Instruct`）配合 Guided JSON，耗时压至 `< 200 ms`。

### 3.4 本地 GPU 多模态解析与图表曲线理解
- **本地 MinerU 替代云 API**：在 GPU 容器部署 `magic-pdf` / `MinerU` 本地服务，复用现有 `MinerUParser` 契约适配器（仅切换 `mineru_api_base_url`），实现机密 PDF 零外传解析。
- **离线 VLM 图表结构化摘要**：使用本地 `Qwen2.5-VL-7B/72B` 对 MinerU 切出的 `image` 块（DSC/TGA/DMA/应力-应变/SEM/FTIR）做批处理摘要，输出 `block_type='figure_summary'`，打标 `raw_figure_context` 仅供 Mode B/D 检索（**严禁进入 Mode A 硬门控**）。
- **可选视觉检索评估（仅档位 C）**：对纯扫描件或复杂相图文档，评估旁路 ColQwen2/ColPali 多向量索引，仅作高价值图表补充通道，不替代文本/表格结构化链路。

---

## 四、当前无 GPU 阶段提前做好的“零成本接口铺垫”（已在 Wave 9 计划中纳入）

为保证未来租用或接入 GPU 时**只需修改 `.env` 与执行一次蓝绿建索引脚本、零代码重构**，我们在即将实施的 Wave 9 中提前落实以下解耦契约：

1. **全模型/全端点 `Settings` 参数化（Wave 9A `W9-01`）**：
   - 将 `dashscope_base_url`、`rerank_url`、`embedding_model`、`rerank_model`、`rewrite_model`、`answer_model`、`verifier_base_url`、`verifier_model`、`allow_local_no_api_key` 全部收口到 `config.py`，**彻底消除 `DEFAULT_RERANK_URL` 硬编码公网外泄隐患**。
2. **协议级适配层（Wave 9A/9B）**：
   - Rerank 客户端同时兼容 DashScope 原生协议与标准 `/v1/rerank`（vLLM / TEI / Jina / Cohere 风格）协议，通过 `rerank_api_format: Literal["dashscope", "openai_compat"]` 一键切换。
3. **Milvus Alias 蓝绿切换机制（Wave 9B `W9-07`）**：
   - 应用层通过 Collection Alias 读写向量索引，未来从 `text-embedding-v4` 切换至 `BGE-M3`（含 `learned_sparse_vector`）或 `Qwen3-Embedding` 时，后台建新集合、跑完对账与 V2 基准后原子切 Alias，业务零停机且冻结 `v1` 永不受损。
4. **按租户分域路由预留（远期混合云可选）**：
   - `scope_tag == "public"` 可走云端 API，`scope_tag.startswith("project:")` 可配置强制仅走内网私有端点（零代码入侵，凭配置硬拦截）。

---

## 五、未来启动 GPU 切换时的验收清单（上线红线）

- [ ] **零公网外泄实测**：在断网或防火墙阻断外网出口的环境下，完整跑通「PDF 解析 → 抽取入库 → Milvus 同步 → Mode A/B/C/D 问答 → MCP 工具调用」，抓包确认对公网 `dashscope.aliyuncs.com` / `mineru.net` 请求数为 **0**。
- [ ] **Milvus 蓝绿对账**：新向量集合与 PostgreSQL 对账 `total_diff == 0`，冻结 `v1` 基线集合不受任何影响。
- [ ] **阈值重标定与评测回归**：在 V2 150 题生产直连盲测集上完成新 Reranker 阈值重标定，要求关键指标（Hit@5、Faithfulness、拒答 F1、P95 延迟）不低于且优于云 API 基线。
- [ ] **并发压测达标**：模拟目标并发数（如 30 / 100 并发）持续 10 分钟，零 OOM、零显存泄漏、P95 延迟与错误率满足 SLA。
