# polymer-kb — 高分子材料 TDS、科学文献与课题实验多模态混合知识库

> **文档导航（五份手册，按需跳转）**
>
> - 📘 **完整技术手册（当前文档）**：[`README.md`](README.md)
> - 📗 **零基础大白话完整版**：[`docs/README_PLAIN.md`](docs/README_PLAIN.md)
> - 🚀 **FastAPI & FastMCP 实战手册（含请求/响应拆解）**：[`docs/USAGE_GUIDE.md`](docs/USAGE_GUIDE.md)
> - 🌐 **单端口统一网关交付与接入指南（鉴权 / MCP HTTP / OpenAI / Docker）**：[`docs/GATEWAY_GUIDE.md`](docs/GATEWAY_GUIDE.md)
> - 📋 **演进总账与验收记录（Wave 1 → Wave 8.5）**：[`docs/OPTIMIZATION_CHANGELOG.md`](docs/OPTIMIZATION_CHANGELOG.md)

面向高分子材料物性表（TDS）、中英文科学文献与课题实验数据的本地可验证知识库引擎与单端口融合网关。基于 **PostgreSQL 16（L1–L5 事实真源）+ Milvus 2.5.4（三路混合向量索引）+ MinerU v4（多模态版面解析）+ 阿里云百炼 DashScope（确定性缓存与真流式）+ FastAPI / FastMCP / React 19 V3 门户** 构建，核心目标是在工程选材、机理检索与实验方案推荐中实现：**跨属性精确筛选、硬门控 0 误放、单元格级原文溯源、跨语种高精度召回、零精度损失流式响应、以及无答案安全拒答**。

> **当前基线总览（Wave 8.5 · 基于 Wave 8 基线 `main @ df99499` / 代码 `9b8d02b` + Wave 8.5 更新）**
>
> | 维度 | 当前基线状态 |
> | :--- | :--- |
> | **四模式路由引擎** | **Mode A**（SQL 硬门控查表/筛选）· **Mode B**（跨语种 4 合 1 机理检索）· **Mode C**（前缀隔离 + 并行双轨复合）· **Mode D**（L5 实验分析 + DoE + 双语文献桥接） |
> | **单端口统一网关** | `polymer-kb serve` 同一端口托管：**15 条公开 OpenAPI REST** + **Streamable HTTP `/mcp`（严格 4 原子工具）** + **React 19 / Vite 6 / TS 5.7 V3 门户（3 套零蓝主题）** + **可选 OpenAI `/v1` 兼容层** |
> | **PostgreSQL 16 真源** | **15 张业务表（188 字段）+ 1 逻辑视图**（`sql/001` 核心 10 表 + 1 视图 · `sql/002` 17 族扩展 · `sql/003` L5 实验 5 表 · `sql/004` `PAPER` 专用 `mean ± sd` 安全区间） |
> | **Milvus 2.5.4 索引** | 21 字段双轨集合（`parsed_chunk` + `property_card`）：`Dense(HNSW)` + `BM25(chinese)` + `Exact(whitespace)` + Outbox 事务最终一致 |
> | **速度与真 Token 流式** | Wave 7E 零精度损失提速：Mode A 冷查 **`86.0 ms`**（复查 **`~15 ms`**）；Mode C 物性首屏 **`18.8 ms`** / 机理首字 **`3.65 s`**（精确缓存 **`14.7 ms`**）；Mode D 首屏 **`37.1 ms`** / 首字 **`2.21 s`** |
> | **自动化测试与对账** | `pytest` **`1242 passed, 1 skipped`** · `vitest` **`67 passed`** · `ruff` **0 告警** · 冻结 `v1` 账本 **`1055 + 22 / total_diff=0`** · `stress100` 账本 **`19384 + 174 / total_diff=0`** |

---

## 目录

1. [项目解决的核心痛点](#1-项目解决的核心痛点)
2. [整体架构与四模式引擎（Mode A / B / C / D）](#2-整体架构与四模式引擎mode-a--b--c--d)
3. [材料分类、实体定义与 17 项物性标准体系](#3-材料分类实体定义与-17-项物性标准体系)
4. [双库分工：哪些存关系库，哪些存向量库](#4-双库分工哪些存关系库哪些存向量库)
5. [PostgreSQL 16 全表字典与真实样例数据（`sql/001..004` · 15 表 + 1 视图）](#5-postgresql-16-全表字典与真实样例数据sql001004--15-表--1-视图)
6. [Milvus 2.5.4 Schema、索引参数与双轨真实样例](#6-milvus-254-schema索引参数与双轨真实样例)
7. [切块策略深度拆解与 MinerU 文本清洗](#7-切块策略深度拆解与-mineru-文本清洗)
8. [从 PDF / 实验工作簿到向量库：入库、校验、冲突闭环与 Outbox 同步](#8-从-pdf--实验工作簿到向量库入库校验冲突闭环与-outbox-同步)
9. [检索、跨语种 4 合 1 召回、RRF 融合、精排与数值推演](#9-检索跨语种-4-合-1-召回rrf-融合精排与数值推演)
10. [前端 V3 门户与纯 React 安全公式渲染](#10-前端-v3-门户与纯-react-安全公式渲染)
11. [仓库目录结构](#11-仓库目录结构)
12. [安装部署、统一网关与完整使用手册（CLI / REST / MCP / OpenAI / Docker）](#12-安装部署统一网关与完整使用手册cli--rest--mcp--openai--docker)
13. [正式盲测与 Wave 1 → Wave 8.5 演进摘要](#13-正式盲测与-wave-1--wave-85-演进摘要)
14. [测试验收、合规红线与 AWR 物理隔离](#14-测试验收合规红线与-awr-物理隔离)

---

## 1. 项目解决的核心痛点

传统“PyPDF 固定切块 + 向量 Top-K + LLM 总结”的 RAG 在高分子材料领域有 6 个典型失效点：

| 传统 RAG 痛点 | polymer-kb 的工程解法 |
| :--- | :--- |
| **数值/区间与跨属性筛选失真**：向量相似度看不懂“拉伸强度 ≥ 190 MPa 且 HDT > 240 °C”，容易把 `180 MPa` 对照牌号放进答案 | **Mode A 硬门控**：数值筛选强制走 PostgreSQL 参数化 SQL（`v_searchable_properties`），默认同文档 `(grade_id, doc_id)` 求交集；`E4b` 盲测硬门控误放 **0 条**；Wave 7F 补齐同义词合并与谓词去重 |
| **牌号串号与跨论文样本碰撞**：常规分词把 `70G33` 和 `70G33L` 混淆，跨论文 `S1`/`Neat EP` 同名碰撞 | **同源精确词元 + 论文样本按文档隔离**：入库与查询共用 `extract_exact_tokens` + Milvus `whitespace` 通道；`PAPER` 泛称试样自动隔离为 `"{label} [{doc_id}]"`，对照牌号与未登记颜色后缀严格独立建档 |
| **测试条件张冠李戴**：干态 195 MPa 和湿态 135 MPa、HDT 1.8 MPa 和 0.45 MPa、UL94 0.8 mm 和 3.0 mm 混为一谈 | **全条件字段 + 多桶动态差异高亮**：每条事实显式存标准/试样/干湿态/温湿度/载荷/厚度/频率；命中 ≥ 2 个不等价条件桶触发 `multi_condition_bucket_warning=true`，前端按 8 维 NULL 感知容差自动高亮差异标签 |
| **表格打碎、脚注丢失与中英文语义割裂**：固定字数腰斩表格；中文问句召回不了英文论文（如 `主链型苯并噁嗪含磷聚合物`、`a-MWCNTs`） | **多模态结构感知切块 + 跨语种 4 合 1 检索（Wave 8）**：二维 `table_grid_json` + 保护截断 Rerank；受控高分子双语词表 + `qwen-turbo` 缓存改写 + 中英双路并发召回/RRF + 2 路语言感知精排 + 英文/Unicode 作者行与期刊样板强降噪 |
| **未审核/冲突数据污染答案与 LLM 幻觉**：无表头表、跨源矛盾数字被直接当成事实；长回答捏造括号举例或反转因果极性 | **安全转复核 + 专家双防线 + 二阶段差分核验**：异常/冲突落入 `pending_review`/`conflict`；`sql/004` 仅允许 `PAPER` 学术论文将 `mean ± sd` 转为安全闭区间 `[mean-sd, mean+sd]`（严禁 `TDS/PATENT/LAB_EXPERIMENT`）；Mode B/C 执行 `<1 ms` 符号预检 + `answer-v7`/`answer-verify-v7` 先查后判与防提示词泄漏 |
| **研发实验闭环断裂**：课题内部试错配方散落在 Excel/周报里，难以与公开文献协同决策 | **Mode D 双源实验方案指导（`sql/003` + Wave 6D）**：5 张 L5 实验表 + 零依赖 7-Sheet `.xlsx` 模板/幂等入库 + 帕累托联合达标与 Gap/Delta/Redline 分析 + 确定性统计 DoE（`L4/L8/L9`、RSM CCD、最速上升）+ 复制微调与非标周报人工确认流 |

---

## 2. 整体架构与四模式引擎（Mode A / B / C / D）

### 2.1 五层混合底座与单端口网关架构

系统采用 **L1–L5 五层数据底座**：PostgreSQL 16 是唯一事实真源（Source of Truth），Milvus 2.5.4 是事务 Outbox 异步驱动的派生混合索引；对外由单端口统一网关（`polymer-kb serve`）承载四类协议，全部复用同一个 `PolymerKBService` 与 `runtime.py` 容器。

```mermaid
flowchart TB
    subgraph Ingest["离线 / 准实时入库管道"]
        PDF["PDF 文献与 TDS\n(TDS / PAPER / PATENT)"]
        MinerU["MinerU v4 多模态解析\n(data/parsed_cache 永久缓存)"]
        L2Build["结构感知切块 + 二维表网格\n+ 脚注绑定 + 安全续表合并"]
        Extract["结构化抽取 (qwen-plus, temp=0)\n+ 牌号收敛 + 四关确定性校验"]
        ExpXlsx["课题实验数据\n(7-Sheet .xlsx / JSON / CSV / 周报草稿)"]
    end

    subgraph PG["PostgreSQL 16 — L1–L5 事实真源 (15 业务表 + 1 视图)"]
        L1["L1: raw_documents\n(版次/哈希/64B scope_tag/5 类 doc_type)"]
        L2["L2: parsed_blocks\n(稳定 block_id / 表网格 / 脚注 / bbox)"]
        L3["L3: material_properties\n(SI 区间 / sql/004 PAPER ± 区间)\n+ VIEW v_searchable_properties"]
        L4["L4: grades / aliases / relations\n/ review_queue / eval_runs / eval_traces"]
        L5["L5: research_projects / experiment_runs\n/ formulation_components\n/ process_parameters / experiment_outcomes"]
        Outbox["milvus_sync_outbox\n(同事务 ready_for_index 原子入队)"]
    end

    subgraph Sync["分轨串行同步与对账"]
        Worker["MilvusSyncWorker\n(FOR UPDATE SKIP LOCKED\n按 chunk_id 折叠至最大 seq_id)"]
        Embed["DashScope text-embedding-v3\n(1024 维, 10 条/批, 磁盘+内存 LRU 缓存)"]
        Reconcile["reconcile --check / --repair\n(双轨 total_diff=0 对账)"]
    end

    subgraph Milvus["Milvus 2.5.4 — 混合向量索引 (或 pg_local_fallback)"]
        Coll["polymer_knowledge_chunks\nTrack 1: parsed_chunk | Track 2: property_card\nDense(HNSW) + BM25(chinese) + Exact(whitespace)"]
    end

    subgraph Gateway["单端口统一网关 (polymer-kb serve :8000)"]
        MW["纯 ASGI 治理中间件\nRequest-ID · CORS · API Key/Scope\n令牌桶限流 · 并发信号量 · 审计日志"]
        Router["四模式引擎 (Mode A / B / C / D)\n+ 跨语种 4 合 1 检索 + 流式 SSE"]
        SPA["React 19 V3 门户 SPA\n/ · /explorer · /catalog · /integrations\n(缺失 web/dist 自动回退 ui.py)"]
        REST["REST OpenAPI (15 公开路径)\n+ 隐藏工作流 / SSE 路由"]
        MCP["Streamable HTTP /mcp\n(严格 4 个原子工具)"]
        OAI["可选 OpenAI 兼容层 /v1\n(默认关闭)"]
    end

    PDF --> MinerU --> L2Build --> L2
    PDF --> L1
    L2Build --> Extract --> L3
    Extract --> L4
    ExpXlsx --> L5
    ExpXlsx --> L1
    L1 & L2 & L3 & L5 --> Outbox
    Outbox --> Worker --> Embed --> Coll
    PG -.-> Reconcile
    Coll -.-> Reconcile

    SPA & REST & MCP & OAI --> MW --> Router
    Router -- "Mode A / C 结构化轨" --> L3
    Router -- "Mode B / C 跨语种机理轨" --> Coll
    Router -- "Mode D 实验快照与 DoE" --> L5
    Router -- "Mode D 公开文献桥接" --> Coll
```

### 2.2 四模式查询与决策架构（Mode A / B / C / D）

| 模式 | 典型问句与场景 | 核心执行链路与关键特性（截至 Wave 8.5） | 典型耗时（`stress100` 活库实测） |
| :---: | :--- | :--- | :--- |
| **Mode A** | 精确查表、跨属性区间筛选、多牌号对比（如“`列出阻燃等级为 UL94 V-0 的 PC 牌号`”） | **PG 参数化 SQL 硬门控**（仅查 `v_searchable_properties`）+ **Wave 7F** 同义词合并、单一用途标准族防串扰与谓词去重 + **Wave 7D** 仅对显式合法 `project:<code>` 且无 `min_trust_level` 放行 `raw_fact`（`public`/`internal`/通配符严锁）+ **Wave 7E** 默认懒加载补充上下文（0 次聊天 LLM） | 冷查 **`86.0 ms`** / 复查 **`~15 ms`** |
| **Mode B** | 开放机理、改性路线、工艺因果问答（如“`主链型苯并噁嗪含磷聚合物如何兼顾阻燃与增韧？`”） | **Wave 8-02 跨语种 4 合 1 检索**（受控高分子双语词表 + `qwen-turbo` 缓存改写 + 中英双路并发混合召回/RRF + 2 路语言感知 Rerank + 英文/Unicode 作者行与期刊样板强降噪）+ `max_chunks_per_doc=2` 多文档多样性 + `< 1 ms` 符号预检 Linter + **二阶段先查后判差分核验（`answer-v7` / `answer-verify-v7`）** + 语言感知原文直摘（线性 `O(n)` 作者首行拦截） | 精排 + 真流式首字 **`~2–4 s`**；精确缓存 **`~15 ms`** |
| **Mode C** | 结构化筛选 + 机理原因复合问句（如“`筛选 UL94 V-0 且厚度 1.6 mm 的 PC 牌号，并解释其无卤阻燃机理`”） | **Wave 8-01** `extract_structured_filter_prefix()` 隔离筛选前置与机理子句（防非词表 `%` 污染，跨“且”子句按语义优先绑定 `load_mpa→hdt`、`thickness_mm→ul94_rating`、`frequency_hz→dielectric_*`，双端单位区间兼容 `10% 到 15%`）+ **Wave 7E** 有界线程池（`max_workers=4`）PG 硬门控与文献机理真并行（单次 Batch Embedding，先吐 `structured` 帧再流式吐 `token`）+ **Wave 7D / GW-07** 三阶机理子查询回退、强制 `include_property_cards=False` 与防内部提示词泄漏清洗 | 首包 **`4.2 ms`** · 物性首屏 **`18.8 ms`** · 原文直摘 **`2.85 s`** · 机理首字 **`3.65 s`**（检索后 TTFT `807 ms`） |
| **Mode D** | 课题内部实验复盘与下一轮实验方案建议（如“`基于 pa66_fr_demo 历史失败，如何兼顾 UL94 V-0 和冲击强度？`”） | **L5 强作用域隔离（`project:<code>`）** + **确定性帕累托联合达标与 Gap/Delta/Redline 分析**（失败批次/干湿态/UL94 门控）+ **确定性统计 DoE**（`experiments/doe.py`：`orthogonal_l4`、`orthogonal_l8`、`orthogonal_l9`、`rsm_ccd`、`steepest_ascent`，含 `wt%`/`phr` 归一化、`°C/K/°F` 原生温控钳制与红线避让）+ **Wave 8-03** Gap+Redline 双语多查询公开文献桥接（严守 `public` 域，句窗直摘）+ **4 道零 LLM 护栏**（`wt%` 守恒、温控上限、禁虚构预测数值、`[外部文献\|...]` 与 `[Run-XX]` 审计校验）+ Web 克隆微调与非标 `.docx`/`.pdf`/`.md`/`.txt` 周报人工确认流 | `/advise/stream` 首屏快照+DoE **`37.1 ms`** · 首字 **`2.21 s`** |

---

## 3. 材料分类、实体定义与 17 项物性标准体系

### 3.1 文档与材料四维分类体系

所有入库文档与牌号都受 PostgreSQL `CHECK` 约束严格校验：

| 分类维度 | 数据库字段 | 允许枚举值 | 工程定义与用途 |
| :--- | :--- | :--- | :--- |
| **文档类型** | `doc_type` | `TDS`、`PAPER`、`PATENT`、`LAB_EXPERIMENT`、`PROJECT_REPORT` | [`sql/001`](sql/001_init_schema.sql) 含前三类；[`sql/003`](sql/003_project_experiment_schema.sql) 扩展后两类用于课题实验台账与非标周报暂存。`PAPER` 自动开启 `allow_sample_codes=True` 与 `scope_generic_samples_by_doc=True`，并可按开关启用 `sql/004` `mean ± sd` 安全闭区间 |
| **高分子大类** | `polymer_family` | `PA66`、`PC`、`EPOXY`、`MULTI`、`PA6`、`PLA`、`PEEK`、`TPU`、`PU`、`PSU`、`PBAT`、`PET`、`PE`、`PP`、`PI`、`PDMS`、`PVDF` | 17 个标准家族码。[`sql/002_expand_polymer_families.sql`](sql/002_expand_polymer_families.sql) 扩成闭集，与 `POLYMER_FAMILIES`（`src/polymer_kb/domain/families.py`）、`research_projects` 及 Milvus 标量共用。`infer_polymer_family` 首条命中即停：`PA66` 先于 `PA6`，`TPU` 先于 `PU`，`PE` 排除 `EK/S/T`（`PEEK`/`PET`/`PES` 不误收），词边界拒绝 `PCSPEC→PC`；未知树脂归 `MULTI` |
| **可见域隔离** | `scope_tag` | 默认 `public`；课题为 `project:<code>`（`VARCHAR(64)`） | [`sql/003`](sql/003_project_experiment_schema.sql) 将 `raw_documents.scope_tag` 从 32 字节安全扩为 64 字节。所有 SQL、Milvus、证据溯源、版次审计、审核队列均强制等值隔离，严防跨课题/内部数据泄漏 |
| **数据可信等级** | `trust_level` | `expert_verified` > `model_extracted` > `raw_fact` | 原文块与导入实验行默认为 `raw_fact`；模型抽取消歧并通过确定性校验为 `model_extracted`；人工专家审核批准为 `expert_verified` |

### 3.2 材料牌号定义与防吞并收敛

定义在 `src/polymer_kb/ingestion/grade_resolver.py`：

- **`canonical_grade`**：全局唯一标准牌号（如 `Zytel 70G33L`、`Makrolon 2405`）；**`base_grade_code`**（`70G33L`、`2405`）；**`color_variant_code`**（`NC010`、`BK010`）。
- **四大防吞并红线**：
  1. 主牌号商标补全（列头 `70G33L` → `Zytel 70G33L`）；
  2. 绝不吞并对照牌号（同表对照列 `70G30HSL` 保持独立 `grade_id`）；
  3. 绝不私自折叠未登记颜色变体（`Makrolon 2405 NC010` 独立建档并在 `entity_relations` 写入 `color_variant`）；
  4. 绝不前缀截断匹配（`70G33` 不命中 `70G33L`）。
- **论文泛称样本按文档隔离**：`doc_type == "PAPER"` 时 `S1`、`E2`、`EP`、`Neat EP` 等泛称试样建档为 `"{label} [{doc_id}]"`，原始名与 `doc_id` 一并写入 `exact_tokens`；唯一配方（`EP/10TEOPP`）与商品牌号保持全局无后缀原名。
- **非牌号表头与方向占位词黑名单（Wave 7B 增强）**：纯数字、单字母、`Experimental` / `Numerical` / `Calculated` / `Control` / `Blank` / `对照组` / `空白`、`MD` / `TD` / `NR` / `CD` 以及整格单位（`wt.%`、`W/(m·K)`、`g/10min`、`mAh/g`）一律不建牌号。

### 3.3 17 项核心高分子物性标准词表（`PROPERTY_VOCABULARY`）

定义在 `src/polymer_kb/domain/properties.py`。模型抽取出的任何物性只要不在下表、单位不在白名单、或超出物理上下限，确定性校验器直接拒绝自动放行：

| 类别 | `property_name_std` | SI 标准单位 | 允许源单位与换算公式 | 物理合法边界 | 绝对容差 `abs_eps` | 显式拒收单位 / 说明 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Physical** | `density` | `g/cm3` | `g/cm³`, `g/cm3`, `g/cc`, `kg/m³ (÷1000)` | `[0.8, 3.5]` | `0.0001` | — |
| **Physical** | `water_absorption_24h` | `%` | `%` | `[0.0, 15.0]` | `0.0001` | — |
| **Physical** | `mold_shrinkage` | `%` | `%`, `mm/mm (×100)` | `[0.01, 5.0]` | `0.0001` | — |
| **Mechanical** | `tensile_strength` | `MPa` | `MPa`, `GPa (×1000)`, `psi (×0.00689476)` | `[5.0, 500.0]` | `0.0001` | — |
| **Mechanical** | `tensile_modulus` | `MPa` | `MPa`, `GPa (×1000)`, `psi (×0.00689476)` | `[50.0, 60000.0]` | `0.001` | — |
| **Mechanical** | `elongation_at_break` | `%` | `%` | `[0.1, 1000.0]` | `0.0001` | — |
| **Mechanical** | `flexural_strength` | `MPa` | `MPa`, `GPa (×1000)`, `psi (×0.00689476)` | `[10.0, 600.0]` | `0.0001` | — |
| **Mechanical** | `flexural_modulus` | `MPa` | `MPa`, `GPa (×1000)`, `psi (×0.00689476)` | `[50.0, 60000.0]` | `0.001` | — |
| **Mechanical** | `notched_impact_kj_m2` | `kJ/m2` | `kJ/m²`, `kJ/m2`, `kJ·m⁻²`, `J/m² (÷1000)` | `[0.5, 200.0]` | `0.0001` | **拒收** `J/m`, `ft·lb/in`（量纲不可换算） |
| **Mechanical** | `notched_impact_j_m` | `J/m` | `J/m`, `ft·lb/in (×53.3786)` | `[5.0, 2000.0]` | `0.001` | **拒收** `kJ/m²`, `J/m²` |
| **Thermal** | `hdt` | `degC` | `°C`, `°F ((F-32)×5/9)`, `K (-273.15)` | `[30.0, 350.0]` | `0.0001` | — |
| **Thermal** | `glass_transition_temp` | `degC` | `°C`, `°F`, `K` | `[-120.0, 350.0]` | `0.0001` | — |
| **Thermal** | `melting_temp` | `degC` | `°C`, `°F`, `K` | `[50.0, 420.0]` | `0.0001` | — |
| **Thermal** | `cte` | `ppm/K` | `ppm/K`, `ppm/°C`, `10⁻⁶/K (×1)`, `10⁻⁵/K (×10)`, `10⁻⁴/K (×100)` | `[1.0, 300.0]` | `0.0001` | **拒收**缺倍率的 `/K`, `/°C`, `1/K` |
| **Electrical** | `volume_resistivity` | `Ohm*cm` | `Ω·cm`, `Ω·m (×100)` | `[1e6, 1e19]` | `0.0`（纯相对容差 `1e-6`） | 跨 13 个数量级，禁用绝对容差 |
| **Electrical** | `dielectric_constant` | `dimensionless` | `dimensionless` | `[1.5, 20.0]` | `0.0001` | — |
| **Flame** | `ul94_rating` | `enum` | `V-0`, `V-1`, `V-2`, `HB`, `5VA`, `5VB` | 枚举值 | 无 | 存 `enum_value_std`，数值列恒 `NULL` |

### 3.4 数值角色、区间数学规则（含 `sql/004` `plus_minus`）与空值语义

- **数值角色 `value_role`**：`typical`、`nominal`、`min`（默认拦截）、`max`（默认拦截）、`unspecified`（数据库 `CHECK` 硬禁放行）。默认查询 `typical_or_nominal`。
- **区间关系 `value_relation`**（`src/polymer_kb/domain/intervals.py` + `sql/004_support_plus_minus_values.sql`）：
  - 合法可放行 9 种：`exact`（`[v, v]`）、`range_closed`（`[a, b]`）、`gt`（`(a, +∞)`）、`gte`（`[a, +∞)`）、`lt`（`(-∞, b)`）、`lte`（`(-∞, b]`）、`approx`（`~v`）、`enum`（UL94）、以及 **`plus_minus`（Wave 7B 新增，默认关闭，仅限 `doc_type == 'PAPER'` 显式开启 `--allow-paper-plus-minus`）**，将学术均值±标准差安全存为闭区间 `[mean - sd, mean + sd]`（严禁 `TDS`/`PATENT`/`LAB_EXPERIMENT`）。
  - **显式拒收转复核 2 种**：`plus_minus_unsupported`（TDS 或默认未开启开关时的 `±` 行，双端存 `NULL`）、`bounded_open_unsupported`（如 `(100, 200]`）。
  - **`intervals_intersect` 边界**：闭端点按统一容差 $\varepsilon$ 放宽，开端点保持严格不等；`(220, +∞)` 与 `[200, 220]` 不相交（`FALSE`），与 `[220.0001, 220.0001]` 相交（`TRUE`）。
- **测试条件 `NULL` 三分支等价规则**（`src/polymer_kb/domain/conditions.py`）：
  1. 两行同条件字段均为 `NULL` → 等价；一方为 `NULL`、另一方非 `NULL` → 不等价（拆桶）；双方非 `NULL` → 容差内等价（温度 `±2 °C`、湿度 `±5%`、载荷 `±0.05 MPa`、厚度 `±0.05 mm`、频率 `±5%` 相对容差；标准按 `test_standard_family` + `specimen_code`）。
  2. 用户显式指定条件（如 `23 °C`）时**不命中**该列为 `NULL` 的行；未指定时命中 ≥ 2 个不等价桶触发 `multi_condition_bucket_warning=true`，前端忽略 `stat_*`/`_*`/嵌套对象的 `condition_extra_json` 噪声并动态高亮差异标签。

---

## 4. 双库分工：哪些存关系库，哪些存向量库

| 数据内容 | PostgreSQL 16（关系库） | Milvus 2.5.4（向量库） | 原因说明 |
| :--- | :---: | :---: | :--- |
| 文档元数据、PDF SHA-256、版次链（`v1→v2`）、解析状态机、`scope_tag` | ✅ `raw_documents` | 仅存轻量标量 `doc_id`/`doc_type`/`scope_tag` | 版次切换、幂等防重、作用域隔离必须靠 ACID 保证 |
| 原始版面解析块（HTML、LaTeX、二维 `table_grid_json`、历史块） | ✅ `parsed_blocks` | 仅存**活跃最新版次**的压缩文本 + 1024 维向量 + BM25（`parsed_chunk`） | 原文保真与单元格坐标在 PG；改版/重解析旧块即刻 `DELETE` |
| 抽取物性行（含 `pending_review`/`conflict`/`rejected`/`superseded`/`±`） | ✅ `material_properties` | ❌ 严禁原样入向量库；仅将**放行 `typical`/`nominal` 行**聚合成 `property_card` | 数学区间比较、跨属性 AND 交集与冲突审计必须在 PG 精确完成 |
| 课题实验项目、批次、配方、工艺、观测与失败模式（`sql/003` L5） | ✅ 5 张 L5 表 | 仅将脱敏合成的 `LAB_EXPERIMENT` 摘要块按 `project:<code>` 入队同步 | 配方守恒、帕累托分析、DoE 与父子血缘必须靠关系约束保障 |
| 标准牌号、审批别名、变体/对照关系 | ✅ `material_grades` / `entity_aliases` / `entity_relations` | 仅同步 `canonical_grade` 与 `exact_tokens` | 实体消歧与唯一约束由 PG 管理 |
| 同步发件箱、审核队列、评测批次与逐题轨迹 | ✅ `milvus_sync_outbox` / `review_queue` / `eval_*` | ❌ 不存 | 纯关系型工作流与审计日志 |
| 1024 维语义向量、中文 BM25、whitespace 精确词元稀疏向量 | ❌ 不存（`pg_local_fallback` 时才建临时表） | ✅ `polymer_knowledge_chunks` | 亚秒级三路混合召回 + RRF 融合由 Milvus 原生承担 |

---

## 5. PostgreSQL 16 全表字典与真实样例数据（`sql/001..004` · 15 表 + 1 视图）

迁移脚本由 `polymer-kb db migrate`（`python -m polymer_kb.db.migrate`）按文件名顺序幂等执行：
- [`sql/001_init_schema.sql`](sql/001_init_schema.sql)：核心 10 张业务表（138 字段）+ 逻辑视图 `v_searchable_properties`（50 列）
- [`sql/002_expand_polymer_families.sql`](sql/002_expand_polymer_families.sql)：`polymer_family` CHECK 扩为 17 族
- [`sql/003_project_experiment_schema.sql`](sql/003_project_experiment_schema.sql)：`scope_tag` 扩为 `VARCHAR(64)`、`doc_type` 扩为 5 类、新建 L5 实验 5 表（50 字段）
- [`sql/004_support_plus_minus_values.sql`](sql/004_support_plus_minus_values.sql)：`value_relation` 新增 `plus_minus` 安全闭区间（`PAPER` 专用，令 `stress100` 活跃 `auto_approved` 从 `22.3% → 54.7%`，2.45×）

> 以下 `sql/001` 样例数据直接采样自冻结基准库 `polymer_kb`。

---

### 5.1 L1：`raw_documents`（文档与版次主表，共 16 字段）

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `doc_id` | `VARCHAR(64) PRIMARY KEY` | 文档全局唯一 ID，按 `doc_{sha256[:12]}` 确定性生成 |
| `sha256` | `CHAR(64) NOT NULL UNIQUE` | 原始 PDF 文件 SHA-256，用于幂等去重与缓存定位 |
| `revision_group_key` | `VARCHAR(128) NOT NULL` | 文档版次族键；同文档不同修订版共享同一键 |
| `doc_revision` | `VARCHAR(32) NOT NULL` | 版本号标签（如 `"v1"`、`"v2"`、`"2026-02"`） |
| `is_latest_revision` | `BOOLEAN NOT NULL DEFAULT TRUE` | 是否为最新有效版；置 `FALSE` 后下架检索 |
| `doc_type` | `VARCHAR(20) NOT NULL` (`CHECK`) | `sql/003` 后允许：`'TDS'`、`'PAPER'`、`'PATENT'`、`'LAB_EXPERIMENT'`、`'PROJECT_REPORT'` |
| `polymer_family` | `VARCHAR(32) NOT NULL` (`CHECK`) | `sql/002` 后 17 族闭集（见 §3.1） |
| `manufacturer` | `VARCHAR(100) NULL` | 生产商/品牌名；论文无生产商时为 `NULL` |
| `scope_tag` | `VARCHAR(64) NOT NULL DEFAULT 'public'` | `sql/003` 由 `VARCHAR(32)` 扩为 `VARCHAR(64)`，支持长 `project:<code>` 作用域 |
| `parser_fingerprint` | `VARCHAR(64) NULL` | 解析器与版本指纹（如 `"vlm:bef2c7d9"`） |
| `parse_status` | `VARCHAR(20) NOT NULL DEFAULT 'pending'` | 状态机：`'pending'` → `'parsed'` → `'extracted'` → `'ready_for_index'` / `'failed'` |
| `milvus_synced_at` | `TIMESTAMPTZ NULL` | 最近一次同步 Milvus 的 UTC 时间戳 |
| `source_url` | `TEXT NULL` | 文档原始来源 URI |
| `file_name` | `TEXT NULL` | 原始文件名（不含宿主机敏感路径） |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 创建时间 |
| `updated_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 最近更新时间 |

```json
[
  {
    "doc_id": "doc_ad97454d247b",
    "sha256": "ad97454d247b6338f270c75bdf9a04e338f0fb7f8a7704abfcb68746e793729e",
    "revision_group_key": "doc_ad97454d247b",
    "doc_revision": "v1",
    "is_latest_revision": true,
    "doc_type": "TDS",
    "polymer_family": "PA66",
    "manufacturer": "Celanese-Bench",
    "scope_tag": "public",
    "parser_fingerprint": "vlm:bef2c7d9",
    "parse_status": "ready_for_index",
    "milvus_synced_at": "2026-12-15 11:56:30+00:00",
    "source_url": null,
    "file_name": "tds_pa66_zytel_70g33l.pdf"
  },
  {
    "doc_id": "doc_44f9075302d6",
    "sha256": "44f9075302d66a360a9c733faf556aa298f4f6b5162bf9f9e58d8cfdffc632a4",
    "revision_group_key": "doc_44f9075302d6",
    "doc_revision": "2026-02",
    "is_latest_revision": true,
    "doc_type": "PAPER",
    "polymer_family": "EPOXY",
    "manufacturer": null,
    "scope_tag": "public",
    "parser_fingerprint": "vlm:6fd2ddde",
    "parse_status": "ready_for_index",
    "milvus_synced_at": "2026-12-13 13:00:01+00:00",
    "source_url": null,
    "file_name": "004_中国塑料_2026_二乙基次磷酸铝形貌调控及其在阻燃增韧环氧树脂中的应用.pdf"
  }
]
```

---

### 5.2 L2：`parsed_blocks`（多模态版面解析块表，共 20 字段）

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `block_id` | `VARCHAR(110) PRIMARY KEY` | 稳定块 ID：`{doc_id}_p{page}_{type}_{sha256(norm_text \| quantized_bbox_0.02)[:12]}` |
| `doc_id` | `VARCHAR(64) NOT NULL FK` | 所属文档 ID（级联删除） |
| `parser_run_id` | `VARCHAR(64) NOT NULL` | 解析批次 UUID |
| `is_active_parse` | `BOOLEAN NOT NULL DEFAULT TRUE` | 是否为当前活跃生效解析块 |
| `page_no` | `INT NOT NULL` (`CHECK >= 1`) | 起始物理页码 |
| `page_span` | `JSONB NOT NULL DEFAULT '[]'` | 跨越页码数组（续表如 `[1, 2]`） |
| `reading_order_idx` | `INT NOT NULL` | 文档内阅读顺序索引（`W8-05` 据此查询同文档同页紧邻公式/上下文块 `adjacent_blocks`） |
| `block_type` | `VARCHAR(20) NOT NULL` (`CHECK`) | `'text'`、`'table'`、`'formula'`、`'footnote'`、`'heading'` |
| `section_path` | `TEXT NULL` | 章节面包屑路径 |
| `bbox` | `JSONB NOT NULL DEFAULT '[]'` | 归一化边界框数组 |
| `content_text` | `TEXT NULL` | 纯文本内容（表块为 `\|` 分隔文本；`W8-05` 新入库清洗 PUA 连字/`<sup>`/`<sub>`/`\*`） |
| `content_html` | `TEXT NULL` | 原始 HTML（`table` 块保留 `rowspan`/`colspan`） |
| `content_latex` | `TEXT NULL` | 原始 LaTeX（`formula` 块） |
| `table_grid_json` | `JSONB NULL` (`CHECK` 表块必填) | 二维表格网格：`has_valid_header`、`header_row_count`、`col_count`、`cells`、`footnote_map` |
| `linked_footnote_ids` | `JSONB NOT NULL DEFAULT '[]'` | 绑定脚注 `block_id` 列表 |
| `linked_footnote_text` | `TEXT NULL` | 绑定脚注拼接纯文本 |
| `is_cross_page_merged` | `BOOLEAN NOT NULL DEFAULT FALSE` | 是否为跨页续表合并产物 |
| `merge_audit_json` | `JSONB NULL` | 跨页续表合并审计轨迹 |
| `content_hash` | `CHAR(64) NOT NULL` | 块内容 SHA-256（LLM 抽取缓存键组成） |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 入库时间 |

```json
{
  "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b",
  "doc_id": "doc_ad97454d247b",
  "parser_run_id": "6a8d7071f85644c6a67acc98b8e69ede",
  "is_active_parse": true,
  "page_no": 1,
  "page_span": [1],
  "reading_order_idx": 2,
  "block_type": "table",
  "section_path": "Open Benchmark TDS — Zytel 70G33L",
  "bbox": [{"page": 1, "coords": [73.0, 145.0, 959.0, 304.0]}],
  "content_text": "Property | Test Standard | Condition | Zytel 70G33L | Zytel 70G30HSL | Unit\nTensile Strength; ISO 527-2/1A; Dry; 23 °C | ISO 527-2/1A | Dry, 23 °C 1) | 195 | 180 | MPa\n...",
  "table_grid_json": {
    "has_valid_header": true,
    "header_row_count": 1,
    "col_count": 6,
    "cells": [
      [{"row": 0, "col": 0, "text": "Property"}, "...", {"row": 0, "col": 3, "text": "Zytel 70G33L"}],
      [{"row": 1, "col": 0, "text": "Tensile Strength; ..."}, "...", {"row": 1, "col": 3, "text": "195", "col_headers": ["Zytel 70G33L"]}]
    ],
    "footnote_map": {"1": "Dry as molded, 23 °C"}
  },
  "linked_footnote_ids": ["doc_ad97454d247b_p1_footnote_570384720eb1"],
  "linked_footnote_text": "1) Dry as molded, 23 °C",
  "is_cross_page_merged": false,
  "merge_audit_json": null,
  "content_hash": "fba971c3d384c769..."
}
```

---

### 5.3 L4：`material_grades`（材料标准牌号主表，共 8 字段）

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `grade_id` | `VARCHAR(64) PRIMARY KEY` | `grade_{sha256(canonical_grade)[:12]}` |
| `canonical_grade` | `VARCHAR(128) NOT NULL UNIQUE` | 全局唯一规范标准牌号名；论文泛称试样为 `"{label} [{doc_id}]"` |
| `polymer_family` | `VARCHAR(32) NOT NULL` (`CHECK`) | 17 族闭集（`sql/002`） |
| `manufacturer` | `VARCHAR(100) NULL` | 所属厂商；论文实验体系可为 `NULL` |
| `base_grade_code` | `VARCHAR(64) NULL` | 基础牌号码（如 `"70G30HSL"`） |
| `color_variant_code` | `VARCHAR(64) NULL` | 颜色/变体后缀码（如 `"NC010"`） |
| `exact_tokens` | `TEXT NULL` | 同源 `extract_exact_tokens` 精确代号串 |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 建档时间 |

```json
[
  {"grade_id": "grade_e81715b8f1db", "canonical_grade": "Zytel 70G33L", "polymer_family": "PA66", "manufacturer": "Celanese-Bench", "base_grade_code": null, "color_variant_code": null, "exact_tokens": "70G33L"},
  {"grade_id": "grade_02ebe5085318", "canonical_grade": "Zytel 70G30HSL", "polymer_family": "PA66", "manufacturer": "Celanese-Bench", "base_grade_code": "70G30HSL", "color_variant_code": null, "exact_tokens": "70G30HSL"},
  {"grade_id": "grade_6f1ca6e8a131", "canonical_grade": "Makrolon 2405", "polymer_family": "PC", "manufacturer": "Covestro-Bench", "base_grade_code": null, "color_variant_code": null, "exact_tokens": "2405"}
]
```

---

### 5.4 L4：`entity_aliases`（共 7 字段）与 `entity_relations`（共 7 字段）

**`entity_aliases`（牌号审批别名表）**：仅 `approved = TRUE` 参与收敛、消歧与精确词元扩展。

| 字段名 | SQL 类型 / 约束 / 默认值 | 说明 |
| :--- | :--- | :--- |
| `alias_id` | `BIGSERIAL PRIMARY KEY` | 自增主键 |
| `grade_id` | `VARCHAR(64) NOT NULL FK` | 指向 `material_grades.grade_id` |
| `alias_text` | `VARCHAR(160) NOT NULL` | 原始展示写法（如 `"DuPont Zytel® 70G33L"`） |
| `alias_normalized` | `VARCHAR(160) NOT NULL` | 归一化串，`UNIQUE(alias_normalized, grade_id)` |
| `alias_type` | `VARCHAR(32) NOT NULL DEFAULT 'grade_alias'` | 别名类别 |
| `approved` | `BOOLEAN NOT NULL DEFAULT TRUE` | 审批开关 |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 创建时间 |

**`entity_relations`（牌号关系表）**：记录 `color_variant`、`compared_with`、`supersedes` 语义边。

| 字段名 | SQL 类型 / 约束 / 默认值 | 说明 |
| :--- | :--- | :--- |
| `relation_id` | `BIGSERIAL PRIMARY KEY` | 自增主键 |
| `source_grade_id` | `VARCHAR(64) NOT NULL FK` | 起点牌号 |
| `target_grade_id` | `VARCHAR(64) NOT NULL FK` | 终点牌号 |
| `relation_type` | `VARCHAR(48) NOT NULL` | 关系类型 |
| `doc_id` | `VARCHAR(64) NULL FK` | 证据文档 ID（删除 `SET NULL`） |
| `metadata_json` | `JSONB NOT NULL DEFAULT '{}'` | 补充元数据 |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 创建时间 |

---

### 5.5 L3：`material_properties`（结构化高分子物性核心表，共 45 字段）

受数据库级 **`chk_mp_si_bounds_order`**、**`chk_mp_state_trust_matrix`** 和 **`chk_mp_searchable_value_valid`**（`sql/004` 扩展支持 `plus_minus`）三重 `CHECK` 铁律硬保护。

| 分组 | 字段名与类型说明 |
| :--- | :--- |
| **主外键与标识（7）** | `prop_id` (`PK`, `mp-{hex32}`), `doc_id` (`FK`), `block_id` (`FK`), `grade_id` (`FK RESTRICT`), `property_category` (`Physical/Mechanical/Thermal/Electrical/Flame`), `property_name_std` (17 项词表), `property_name_raw` |
| **角色与 SI 区间（11）** | `value_role` (`typical/nominal/min/max/unspecified`), `raw_value_str`, `raw_unit`, `value_relation` (`exact/range_closed/gt/gte/lt/lte/approx/enum/plus_minus/plus_minus_unsupported/bounded_open_unsupported`), `si_lower`, `si_lower_inclusive`, `si_upper`, `si_upper_inclusive`, `is_approximate`, `si_unit`, `enum_value_std` |
| **全测试条件（10）** | `test_standard_raw`, `test_standard_family`, `specimen_code`, `condition_state` (`dry/conditioned/unspecified`), `condition_temp_c`, `condition_humidity_pct`, `condition_frequency_hz`, `condition_thickness_mm`, `condition_load_mpa`, `condition_extra_json` |
| **单元格级溯源（8）** | `source_row_idx`, `source_col_idx`, `bound_col_header`, `bound_footnote_markers`, `condition_provenance_json`, `evidence_quote`, `evidence_page`, `evidence_bbox` |
| **可信度与审计（9）** | `trust_level` (`expert_verified/model_extracted/raw_fact`), `review_status` (`auto_approved/approved/pending_review/conflict/rejected/superseded`), `conflict_group_id`, `is_latest_revision`, `verifier_report_json`, `llm_self_note`, `extraction_meta_json` (含宽表分片 `row_chunks`/`failed_chunks`), `created_at`, `updated_at` |

**真实样例对比（第 1 条放行 `auto_approved`，第 2 条 TDS `±` 拦截 `pending_review`）**：

```json
[
  {
    "prop_id": "mp-01a3756dc5134d8ebeaf41b0b0d29f8a",
    "doc_id": "doc_ad97454d247b",
    "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b",
    "grade_id": "grade_e81715b8f1db",
    "property_category": "Mechanical",
    "property_name_std": "tensile_modulus",
    "value_role": "typical",
    "raw_value_str": "7200",
    "raw_unit": "MPa",
    "value_relation": "exact",
    "si_lower": 7200.0,
    "si_upper": 7200.0,
    "si_unit": "MPa",
    "test_standard_raw": "ISO 527-2/1A",
    "condition_state": "conditioned",
    "condition_temp_c": 23.0,
    "condition_humidity_pct": 50.0,
    "source_row_idx": 4,
    "source_col_idx": 3,
    "bound_col_header": "Zytel 70G33L",
    "evidence_quote": "7200",
    "trust_level": "model_extracted",
    "review_status": "auto_approved"
  },
  {
    "prop_id": "mp-2e1d1b765e974a519ffdb6678a2c5ee8",
    "doc_id": "doc_ad97454d247b",
    "block_id": "doc_ad97454d247b_p2_table_b3829913325e",
    "grade_id": "grade_e81715b8f1db",
    "property_name_std": "flexural_strength",
    "value_role": "typical",
    "raw_value_str": "275 ± 10",
    "raw_unit": "MPa",
    "value_relation": "plus_minus_unsupported",
    "si_lower": null,
    "si_upper": null,
    "trust_level": "model_extracted",
    "review_status": "pending_review",
    "verifier_report_json": {
      "passed": false,
      "reason_codes": ["plus_minus_unsupported"],
      "checks": {"1A": {"ok": true}, "1B": {"ok": true}, "2": {"ok": false, "reasons": ["plus_minus_unsupported"]}, "3": {"ok": true}}
    }
  }
]
```

> **注（Wave 7B `sql/004`）**：若上述 `±` 行来自 `doc_type == 'PAPER'` 且显式开启 `--allow-paper-plus-minus`，则写入 `value_relation = 'plus_minus'` 与闭区间 `[mean - sd, mean + sd]`；`TDS` / `PATENT` / `LAB_EXPERIMENT` 仍强制走 `plus_minus_unsupported` 待审拦截。

---

### 5.6 逻辑视图：`v_searchable_properties`（可检索放行视图，共 50 列）

普通逻辑 `VIEW`（`relkind = 'v'`，毫秒级实时生效）。`sql/003` 扩宽 `scope_tag` 时以原定义重建：

```sql
CREATE OR REPLACE VIEW v_searchable_properties AS
SELECT mp.*, rd.scope_tag, rd.doc_revision, mg.canonical_grade, mg.polymer_family, mg.manufacturer
FROM material_properties mp
JOIN raw_documents rd ON mp.doc_id = rd.doc_id
JOIN material_grades mg ON mp.grade_id = mg.grade_id
WHERE mp.review_status IN ('auto_approved', 'approved')
  AND mp.conflict_group_id IS NULL
  AND mp.is_latest_revision = TRUE
  AND mp.value_role <> 'unspecified';
```

线上 Mode A 硬门控 SQL 和 `property_card` 聚合器**严禁直查 `material_properties` 底表，只能查询此视图**。

---

### 5.7 L4：`milvus_sync_outbox`（11 字段）、`review_queue`（11 字段）、`eval_runs`（7 字段）、`eval_traces`（6 字段）

| 表名 | 字段数 | 核心职责与关键字段 | 真实样例摘录 |
| :--- | :---: | :--- | :--- |
| **`milvus_sync_outbox`** | 11 | 同事务发件箱，折叠至最大 `seq_id` 串行落地 Milvus：`seq_id`, `chunk_id`, `chunk_kind` (`parsed_chunk`/`property_card`), `doc_id`, `grade_id`, `op_type` (`UPSERT`/`DELETE`), `status` (`pending`/`done`/`failed`), `retry_count`, `last_error`, `created_at`, `processed_at` | `seq_id=3554` (`parsed_chunk`, `UPSERT`, `done`)；`seq_id=3724` (`card_grade_e81715b8f1db_doc_ad97454d247b`, `property_card`, `UPSERT`, `done`) |
| **`review_queue`** | 11 | 人工复核与安全转复核队列：`review_id`, `prop_id`, `block_id`, `doc_id`, `reason_code`, `is_safe_deferral`, `status` (`open`/`resolved`/`dismissed`), `reviewer_note`, `payload_json`, `created_at`, `resolved_at` | `review_id=417` (`headerless_table_unmerged`, `is_safe_deferral=true`)；`review_id=1641` (`plus_minus_unsupported`, `open`) |
| **`eval_runs`** | 7 | 评测批次密码学溯源：`run_id`, `experiment_id` (`E0..E4b`), `git_commit_sha`, `corpus_lock_sha256`, `dataset_sha256`, `metrics_json`, `created_at` | `run_id="s502o-20261215T131415Z-E4b"`, `doc_recall_at_5=1.0`, `false_admission_items=0` |
| **`eval_traces`** | 6 | 评测逐题明细轨迹：`trace_id`, `run_id`, `item_id`, `route_mode`, `detail_json`, `created_at` | `trace_id=410`, `item_id="test-lookup-zytel-70g33l-dry-tensile"`, `route_mode="A"`, `citation_valid="2/2"` |

> 常见 `review_queue.reason_code`：`headerless_table_unmerged`、`extraction_failed_deferred`、`table_caption_condition_deferred`、`plus_minus_unsupported`、`unsupported_unit`、`out_of_physical_bounds`、`missing_mandatory_condition`、`ungrounded_condition`、`unrelated_footnote_leak`、`cell_value_mismatch`、`property_value_conflict`、`conflict_with_expert_verified`、`expert_row_superseded`。

---

### 5.8 L5 课题全量实验数据表（[`sql/003_project_experiment_schema.sql`](sql/003_project_experiment_schema.sql) · 5 表 · 50 字段）

支撑 **Mode D 双源实验方案指导**、帕累托联合达标、统计 DoE 与周报人工确认流：

| 表名 | 字段数 | 主外键与关键约束 | 核心字段与职责 |
| :--- | :---: | :--- | :--- |
| **`research_projects`** | 11 | `PK project_id`；`UNIQUE project_code`, `scope_tag` (`CHECK LIKE 'project:%'`)；17 族 `polymer_family`；`status ∈ {active, completed, archived}` | 课题元数据、`target_spec_json`（目标物性指标与达标区间）、`constraints_json`（红线/温控/守恒约束）、`notes` |
| **`experiment_runs`** | 13 | `PK run_id`；`UNIQUE(project_id, run_code)`；`parent_run_id` 自引用血缘（`CHECK <> run_id`）；`FK doc_id`, `grade_id`；`overall_status ∈ {passed, partial, failed, aborted, pending_test, completed}` | 单次实验批次主表：执行日期、操作员、`hypothesis_text`、与父批次的 `changed_variables_json` diff |
| **`formulation_components`** | 9 | `PK component_id`；`FK run_id` (`CASCADE`)；`amount_value >= 0`；`amount_unit ∈ {wt%, phr, mol%, vol%, g}`；11 种 `component_role`（`matrix/filler/flame_retardant/toughener/...`） | 配方组分明细：`material_name`、`grade_ref_id`、`lot_no`、`notes` |
| **`process_parameters`** | 9 | `PK param_id`；`FK run_id` (`CASCADE`)；`stage ∈ {drying, compounding, injection, molding, annealing, curing, post_curing, other}` | 工艺参数明细：`param_name_std`、`raw_value_str`、`si_value`、`si_unit`、`raw_json` |
| **`experiment_outcomes`** | 8 | `PK outcome_id`；`FK run_id` (`CASCADE`)；`FK block_id` (`SET NULL`)；`outcome_type ∈ {observation, failure_mode, characterization_note, next_step_note}`；`severity ∈ {info, warning, blocker}` | 观测现象与失败模式：8 类 `failure_category`（`dispersion_poor`/`thermal_degradation`/`blooming_migration`/`process_instability`/`brittle_fracture`/`warpage_shrinkage`/`curing_defect`/`other`）、`summary_text` |

> **零依赖 7-Sheet `.xlsx` 实验模板**（`src/polymer_kb/experiments/spreadsheet.py`）：`Project_Info`、`Target_Spec`、`Runs`、`Formulation`、`Process_Params`、`Test_Results`、`Outcomes_Notes`。支持 `.xlsx` / `.json` / CSV 目录幂等校验与入库，内置 Zip-Bomb（30 MiB 解压上限 / 200 成员）、路径穿越与 UTF-8/UTF-16 DTD/ENTITY 防护。  
> **基础设施辅助表**：`schema_migrations`（迁移幂等账本）、`pg_fallback_chunks`（仅 `RETRIEVAL_BACKEND=pg_local_fallback` 创建）。

---

## 6. Milvus 2.5.4 Schema、索引参数与双轨真实样例

线上集合名 `polymer_knowledge_chunks`（`stress100` 隔离集合 `polymer_knowledge_chunks_stress100`），启用 `consistency_level="Strong"`。定义见 `src/polymer_kb/sync/milvus_store.py`。

### 6.1 全部 21 个字段与索引配置

| # | 字段名 | 类型 | 维度 / 字节 | 索引 / 分词器 | 说明 |
| :-: | :--- | :--- | :---: | :--- | :--- |
| 1 | `chunk_id` | `VARCHAR (PK)` | 110 B | 主键 (`auto_id=False`) | Track 1 等于 `block_id`；Track 2 为 `card_{grade_id}_{doc_id}` |
| 2 | `dense_vector` | `FLOAT_VECTOR` | 1024 维 | `HNSW` (`COSINE`, `M=16`, `efConstruction=200`) | 百炼 `text-embedding-v3` 稠密向量 |
| 3 | `searchable_text` | `VARCHAR` | 8192 B | `analyzer={"type": "chinese"}` | `header_context + body_text + footnote_text`（UTF-8 字节安全截断） |
| 4 | `sparse_bm25` | `SPARSE_FLOAT_VECTOR` | 服务端生成 | `SPARSE_INVERTED_INDEX (BM25)` | 内置 `Function(BM25)` 自动派生中文关键词稀疏向量 |
| 5 | `exact_tokens` | `VARCHAR` | 2048 B | `analyzer={"tokenizer": "whitespace"}`, `enable_match=True` | 同源 `extract_exact_tokens` 大写代号串（空格边界截断） |
| 6 | `sparse_exact` | `SPARSE_FLOAT_VECTOR` | 服务端生成 | `SPARSE_INVERTED_INDEX (BM25)` | 精确代号稀疏向量（`70G33` 绝不命中 `70G33L`） |
| 7 | `header_context` | `VARCHAR` | 1024 B | 标量 | 标题/章节/表头保护区（Rerank 保留 ≤ 400 字） |
| 8 | `body_text` | `VARCHAR` | 6144 B | 标量 | 主体文本/表体/物性卡行（Rerank 保留 ≤ 2300 字） |
| 9 | `footnote_text` | `VARCHAR` | 2048 B | 标量 | 表格绑定脚注（Rerank 保留 ≤ 500 字） |
| 10 | `chunk_kind` | `VARCHAR` | 24 B | 标量过滤 | `'parsed_chunk'` / `'property_card'` |
| 11 | `block_type` | `VARCHAR` | 24 B | 标量过滤 | `'text'`/`'table'`/`'formula'`（Track 1）或 `'card'`（Track 2）；`parsed_blocks` 的 `heading` 与 `footnote` 写入时映射为 `'text'` |
| 12 | `doc_id` | `VARCHAR` | 64 B | 标量过滤 | 来源文档 ID |
| 13 | `block_id` | `VARCHAR` | 110 B | 标量过滤 | 原文块 ID；属性卡跨块聚合置 `""` |
| 14 | `doc_type` | `VARCHAR` | 20 B | 标量过滤 | `TDS`/`PAPER`/`PATENT`/`LAB_EXPERIMENT`/`PROJECT_REPORT` |
| 15 | `polymer_family` | `VARCHAR` | 32 B | 标量过滤 | 17 族闭集（共用 `POLYMER_FAMILIES`） |
| 16 | `canonical_grade` | `VARCHAR` | 128 B | 标量过滤 | 属性卡恒填单一牌号；多牌号原表/论文段落置 `""` |
| 17 | `page_no` | `INT32` | 4 B | 标量 | PDF 物理页码 |
| 18 | `bbox_json` | `VARCHAR` | 2048 B | 标量 | 边界框 JSON 字符串 |
| 19 | `trust_level` | `VARCHAR` | 24 B | 标量过滤 | `raw_fact`/`model_extracted`/`expert_verified` |
| 20 | `is_searchable` | `BOOL` | 1 B | 标量过滤 | 检索强制 `is_searchable == true` |
| 21 | `scope_tag` | `VARCHAR` | 64 B（兼容旧 32 B 集合） | 标量过滤 | 可见域标签，强制按 `caller_scope_filter` 等值过滤 |

### 6.2 Milvus 双轨真实样例

**Track 1：`parsed_chunk`（原始对比表块，强制 `raw_table_context`、`can_promote_numbers_as_verified_fact=false`）**
```json
{
  "chunk_id": "doc_ad97454d247b_p1_table_55caaaa3399b",
  "chunk_kind": "parsed_chunk",
  "block_type": "table",
  "doc_id": "doc_ad97454d247b",
  "doc_type": "TDS",
  "polymer_family": "PA66",
  "canonical_grade": "",
  "page_no": 1,
  "trust_level": "raw_fact",
  "is_searchable": true,
  "scope_tag": "public",
  "header_context": "Open Benchmark TDS — Zytel 70G33L\nProperty | Test Standard | Condition | Zytel 70G33L | Zytel 70G30HSL | Unit",
  "footnote_text": "1) Dry as molded, 23 °C",
  "exact_tokens": "70G33L 70G30HSL PA66 ISO 527-2/1A ISO 179/1EA 195 180 135 122 10500 9600 7200 6500"
}
```

**Track 2：`property_card`（干净全条件结构化属性卡，`275 ± 10 MPa` 待审行严禁入卡）**
```json
{
  "chunk_id": "card_grade_e81715b8f1db_doc_ad97454d247b",
  "chunk_kind": "property_card",
  "block_type": "card",
  "doc_id": "doc_ad97454d247b",
  "doc_type": "TDS",
  "polymer_family": "PA66",
  "canonical_grade": "Zytel 70G33L",
  "page_no": 1,
  "trust_level": "model_extracted",
  "is_searchable": true,
  "scope_tag": "public",
  "header_context": "Zytel 70G33L | PA66 | Celanese-Bench | doc_ad97454d247b",
  "body_text": "hdt: 252 °C (SI: 252 degC) | role=typical | std=ISO 75-2/Af | state=dry, load=1.8MPa | [p.2, model_extracted]\ntensile_strength: 195 MPa | role=typical | std=ISO 527-2/1A | state=dry, temp=23C | [p.1, model_extracted]\ntensile_strength: 135 MPa | role=typical | std=ISO 527-2/1A | state=conditioned, temp=23C, rh=50% | [p.1, model_extracted]\nul94_rating: HB | role=typical | std=UL 94 | thick=0.8mm | [p.2, model_extracted]",
  "exact_tokens": "70G33L PA66 AD97454D247B 252 ISO 75 8MPA 260 45MPA 195 135 UL 94 HB 8MM"
}
```

---

## 7. 切块策略深度拆解与 MinerU 文本清洗

### 7.1 四种主流切块流派对比

| 切块流派 | 核心做法 | 高分子 TDS / 论文表现 | 本项目选择 |
| :--- | :--- | :--- | :--- |
| **固定长度滑窗** | 按字数（800 字 / 120 重叠）机械切分 | 腰斩物性表、表头与数值分离、丢脚注 | 仅用于 `E0` 消融基线 |
| **递归字符切块** | 按 `\n\n → \n → 。→ 空格` 递归 | 破坏多栏排版、合并单元格与跨页表格 | ❌ 未采用 |
| **传统父子切块** | 小块建向量，召回后返大段父块 | 无法解决表格条件绑定与跨属性筛选 | 升级为 **结构化逻辑父子 + 双轨映射** |
| **多模态结构感知切块** | MinerU v4 按视觉语义输出段落、标题、整表、公式、脚注 | **整表原子成块、继承章节栈、绑定页内脚注、滤除页眉页脚** | ✅ **生产态核心方案** |

### 7.2 三层协同切块与 MinerU 文本卫生规范化（Wave 8.5）

1. **原子结构块（`block_builder.py`）**：每自然段 / 整张表（含安全合并跨页续表）/ 独立公式 / 标题天然成块；稳定 `block_id` 保证局部重解析不影响其他块；`table_grid_json` 完整保存行列坐标与 `footnote_map`。
2. **结构化逻辑父子**：Mode A 从子事实经 `allowed_block_ids` 精确回捞原表父块；Mode B 通过 `property_card` 聚合父卡大幅提升查表召回（`E4a - E3` Block Recall@5 **+14.29%**）；`EvidenceDrawer` 借助 `reading_order_idx` 联动同页紧邻公式块（Wave 8.5 `W8-05`/`W8-06` `adjacent_blocks`）。
3. **双阶段边界保护截断**：入库 Milvus 按 UTF-8 字节边界与空格词元边界截断（不劈断汉字或 `70G33L`）；送入 Rerank 按 `Header(400) / Body(2300) / Footnote(500)` 独立预算保护。
4. **确定性 MinerU 文本清洗（Wave 8.5 协同收口 `W8-05`）**：在不改动冻结 `v1` 主库数据的前提下，针对 PDF 私有区（PUA）连字（如 `<sup>\ue103</sup>→fi`、`<sup>\ue104</sup>→fl`、`<sup>\ue09d</sup>→ft`、`\uf02a→*` 与标准连字 `\ufb00..\ufb06`）、裸露 `<sup>`/`<sub>` 标签与 LaTeX `$...$` 外部的 Markdown 转义星号 `\*` 进行确定性规范化清洗，贯穿 `block_builder.py`、`property_card.py`、`answerer.py` 以及前端安全渲染层（`W8-06`）。

---

## 8. 从 PDF / 实验工作簿到向量库：入库、校验、冲突闭环与 Outbox 同步

1. **Step 1 — MinerU v4 缓存解析**：按 `pdf_sha256` 命中 `data/parsed_cache/` 免重复调用；`429/5xx`/传输瞬态异常指数退避重试（`Retry-After` 上限 `10s`）。
2. **Step 2 — 建表网格、绑脚注、安全续表**：展开二维 `table_grid_json`，Wave 7B 放宽学术对比表表头识别并增强多标记/邻近脚注挂接（`stress100` 有效表头 `52.3% → 64.3%`，脚注绑定 `132 → 269`）；无表头未合并表整表记 `safe_deferral`。
3. **Step 3 — 自适应单元格预算分片抽取**：`qwen-plus (temp=0)` 按 `max_cells_per_call=30` 分片（列数 ≥ 5 时动态收缩每批行数，结果本地哈希缓存）；局部失败保留已成功分片并在 `extraction_meta_json` 记录 `failed_chunks`，全失败走块级 `extraction_failed_deferred` 不中断文档入库。
4. **Step 4 — 四关确定性校验（`verifier.py`）**：1A 单元格原文匹配 → 1B 列头角色与专属脚注 → 2 十七项词表/单位/物理边界/`±` 门控（Wave 7B `PAPER` 开关支持 `plus_minus` 闭区间）→ 3 牌号防吞并收敛。
5. **Step 5 — 冲突检测 & 专家双防线（`conflicts.py`）**：跳过双 `NULL` 区间；同桶不相交且相对差 **`> 10%`** 整组标 `conflict` 屏蔽，**`≤ 10%`** 合法共存并置 `multi_source_values=true`；专家防线 1/2 拦截残留行覆盖与未经 `--supersede-existing` 的矛盾覆写。
6. **Step 6 — 单事务 `ready_for_index` 原子入队**：`UPSERT` 活跃 `parsed_chunk`/`property_card` 并对旧版/失活块精确写入 `DELETE` 事件（Wave 7A 修复）。
7. **Step 7 — `MilvusSyncWorker` 与课题实验入库**：`FOR UPDATE SKIP LOCKED` 折叠至最大 `seq_id`，按 **`embed_batch_size=10`** 向量化（`text-embedding-v3`，磁盘 + 2048 条内存 LRU 缓存），支持 `doc_ids` 作用域精确 drain；课题实验数据支持 `polymer-kb exp-import --sync`、Web 拖拽上传预检与非标周报（暂存零写 L5 → 人工确认入 formal 表）。
8. **Step 8 — 双轨对账（`reconcile.py`）**：核对 PG 与 Milvus 双轨 `chunk_id` 集合，确保 `total_diff = 0`。

---

## 9. 检索、跨语种 4 合 1 召回、RRF 融合、精排与数值推演

### 9.1 四模式精准路由决策流（含 Wave 7E / Wave 8 升级）

```mermaid
flowchart LR
    Q["用户提问 (或附带 project_code)"] --> IsModeD{"Mode D 课题入口\n/projects/{code}/advise*"}
    IsModeD -- "是" --> D["Mode D: L5 实验快照 + 帕累托/DoE\n+ Gap+Redline 双语公开文献桥接\n+ 4 道零 LLM 护栏"]
    IsModeD -- "否" --> Trigger{"命中结构化触发信号?\n比较符 / 数值+单位 / UL94 / 筛选意图"}
    Trigger -- "否" --> B["Mode B: 跨语种 4 合 1 混合检索\n+ 2 路语言感知 Rerank + answer-v7"]
    Trigger -- "是" --> Prefix["Wave 8-01 前缀隔离\nextract_structured_filter_prefix\n+ 跨子句语义条件绑定"]
    Prefix --> Fam{"未收录 17 族树脂\n且无已收录族/牌号?"}
    Fam -- "是" --> Unsup["拒答 unsupported_polymer_family\n(0 次向量检索, 0 次 LLM)"]
    Fam -- "否" --> Parse["确定性解析 + qwen-plus 回退解析\n+ Wave 7F 同义词合并与谓词去重"]
    Parse -- "失败" --> Refusal["拒答 structured_parse_failed\n(禁回落 Mode B)"]
    Parse -- "成功" --> Mech{"同时含机理意图?"}
    Mech -- "否" --> A["Mode A: PG 硬门控查表/筛选\n+ 懒加载 allowed_block_ids 补全"]
    Mech -- "是" --> C["Mode C: Wave 7E 并行执行\nPG 硬门控 ∥ 跨语种机理子查询检索\n(include_property_cards=False)"]
```

- **未收录树脂短路**：`_UNSUPPORTED_FAMILY_RE` 拦截 `PVC`、`PS(?!U)`、`ABS`、`PMMA`、`PTFE`、`POM`、`PBT`、`PPS`、`PPO`、`LCP`、`PEI`、`PBS`、`PHBV`、`PA11/12/46/610` 及对应中文/英文名（不误伤 `PSU`/`PEEK`/`PET`/`PES`）；`UL94` 的 `HB` 须严格大写且有边界，防 `Hb-Si@MAH` 误触 Mode A。
- **跨语种 4 合 1 检索（Wave 8-02，`domain/bilingual.py`）**：受控高分子双语词表 + `qwen-turbo` 磁盘/内存缓存改写（哈希含 `must_use_terms`，异常无缝降级词表）→ Batch Embedding → 中英双路并发 Milvus 混合召回/RRF（单支容错降级）→ 2 路并发语言感知 `gte-rerank-v2` 精排。
- **强降噪（Wave 7B / 8-02 / 8-05）**：`is_literature_noise_hit` 在 `PAPER` 非表格 `parsed_chunk` 上滤除参考文献、期刊前置信息（DOI/收稿日期/基金/作者简介/Author Contributions/ORCID/Copyright CC）、独立图题、以及英文/Unicode 带重音字母作者行（如 `Yiwen Wang... \*`、`Joaquín Marco-Sanjuan` 等）。

### 9.2 举例推演 1（Mode B）：召回了 A/B/C/D，怎么 RRF 融合、怎么 Rerank、为什么取 A？

**提问**：`"二乙基次磷酸铝（ADP）在环氧树脂中加 CTAB 和 SDBS 表面活性剂后，形貌与阻燃机理有什么变化？"`

1. **前置安全过滤**：`is_searchable == true and scope_tag == "public" and chunk_kind in ["parsed_chunk", "property_card"]`。
2. **三路并行召回（每路 `recall_k = 20`）**：`dense`（1024 维 COSINE）+ `sparse_bm25`（`chinese`）+ `sparse_exact`（`whitespace`，精确词元 `"ADP CTAB SDBS"`）。

| 候选块 | 内容简述 | `dense` | `bm25` | `exact` | RRF 得分 $\sum \frac{1}{60 + \text{rank}_c}$ |
| :---: | :--- | :---: | :---: | :---: | :---: |
| **块 A** | 论文 004 第 4 页《3 结论》：明确论述 SDBS/CTAB 对 ADP 形貌与阻燃机理 | 第 2 名 | 第 1 名 | 第 1 名 | **0.04892**（第 1） |
| **块 B** | 论文 004 第 1 页《摘要》：概括提及 SDBS/CTAB | 第 1 名 | 第 4 名 | 第 2 名 | **0.04815**（第 2） |
| **块 C** | 论文 004 第 4 页《表 2》（`table`，含 `ADP`、`LOI`） | 第 5 名 | 第 2 名 | 第 3 名 | **0.04738**（第 3） |
| **块 D** | 论文 028 第 1 页《摘要》：另一篇 TEOPP 阻燃环氧，无 ADP/CTAB | 第 3 名 | 第 6 名 | — | **0.03102**（第 4） |

3. **保护截断 + `gte-rerank-v2` 精排（`top_k = 5`）**：按 `[Header ≤ 400] / [Body ≤ 2300] / [Footnote ≤ 500]` 拼装打分——块 A **`0.91`**（`literature_text`）、块 B **`0.84`**（`literature_text`）、块 C **`0.38`**（强制标 `raw_table_context`，`can_promote_numbers_as_verified_fact=false`）、块 D **`0.12`**（出局）。若 Top-1 `< 0.25`，触发 **`low_relevance`** 安全拒答。

### 9.3 举例推演 2（Mode A）：为什么 6 个候选中只放行 A 和 B？

**提问**：`"筛选干态拉伸强度不低于 190 MPa 且拉伸模量不低于 10000 MPa 的 PA66 牌号"`

| 候选对象 | 库内真实数据 | 硬门控裁决（仅查 `v_searchable_properties`） | 结果 |
| :--- | :--- | :--- | :---: |
| **A: `Zytel 70G33L`** (`doc_ad97454d247b`) | 干态拉伸 `195 MPa` (`>=190`) 且模量 `10500 MPa` (`>=10000`) | 同 `(grade_id, doc_id)` 交集命中两条谓词 | ✅ **放行** |
| **B: `Ultramid A3EG6`** (`doc_f58a43e2c572`) | 干态拉伸 `190 MPa` (`>=190`) 且模量 `10200 MPa` (`>=10000`) | 闭区间边界等号成立 | ✅ **放行** |
| **C: `Ultramid A3WG6`** (`doc_f58a43e2c572`) | 模量 `10000 MPa`，但拉伸 `185 MPa` (`<190`) | **跨属性 AND 交集淘汰** | ❌ **踢除** |
| **D: `Zytel 70G30HSL`** (`doc_ad97454d247b`) | 与 A 同表，但拉伸 `180 MPa`、模量 `9600 MPa` | SQL 剔除；原表回捞仍禁止提数 | ❌ **踢除** |
| **E: 跨文档假设牌号** | 文档 1 仅拉伸 `200 MPa`，文档 2 仅模量 `11000 MPa` | 默认 `allow_cross_doc_join=False` 拦住 | ❌ **踢除** |
| **F: 湿态行 & 待审行** | 湿态 `135 MPa`；`275 ± 10 MPa`（`pending_review`） | 被 `condition_state='dry'` 与逻辑视图过滤 | ❌ **踢除** |

### 9.4 举例推演 3：精确防串号与 10% 冲突判定阈值

- **精确防串号**：`Zytel 70G33L` 的 `exact_tokens = "70G33L"`，在 `whitespace` 倒排词典中查询 `"70G33"` 精确查无此词，零误中。
- **10% 冲突阈值（最大值作分母）**：同桶 `185 MPa` vs `190 MPa` → $\frac{|190 - 185|}{190} = 2.63\% \le 10\%$（合法共存并置 `multi_source_values=true`）；`180 MPa` vs `220 MPa` → $\frac{|220 - 180|}{220} = 18.18\% > 10\%$（整组标 `conflict` 入 `review_queue` 下架）。

---

## 10. 前端 V3 门户与纯 React 安全公式渲染

独立前端工程位于 `web/`（**React 19 + Vite 6 + TypeScript 5.7 + React Router 7 + Vitest 3**），构建产物 `web/dist` 由网关直接托管；当 `web/dist/index.html` 不存在时自动回退至零依赖纯 DOM 控制台 `src/polymer_kb/api/ui.py`。

- **4 大门户页面**：
  - **`/`（问答工作台 `QaStudioPage`）**：接入 `/api/v1/answer/stream` 真 Token 逐字流式（Mode A/C 物性秒出、可折叠原文直摘、琥珀「待核验」→「已通过 / 已自动纠偏 N 处 / 回退 / 快速」安全徽章）；紧凑有序角标 `[1][2]`（绿门控 / 紫文献 / 琥珀未核验）与底部参考文献 `ol.ref-list`；Mode D 双源看板（授权课题下拉、模板下载、拖拽上传预检入库、DoE 推荐、克隆微调编辑器、周报暂存/人工确认）与第 3 页签「人工审核工作台」（回退 UI 及完整工作流接口）。
  - **`/explorer`（物性探索器 `ExplorerPage`）**：合并统一可排序对比表、干湿态快捷过滤、5 组 17 物性 `<optgroup>`、2×5 测试条件矩阵、按 `prop_id` 保守去重与 8 维容差多条件桶差异高亮。
  - **`/catalog`（数据目录 `CatalogPage`）**：17 族活跃置顶、商业 TDS vs 论文试样真后端全局分页（`has_manufacturer`）、版次历史审计弹窗（`RevisionModal`）。
  - **`/integrations`（接入中心 `IntegrationsPage`）**：REST / MCP HTTP / `stdio` / OpenAI SDK 可复制代码与 4 个 MCP 原子工具 Schema。
- **3 套零科技蓝可切换色板（WCAG AA 对比度 ≥ 4.61:1）**：`钛白`（`titanium-kapton`：钛白陶瓷 × 聚酰亚胺熔橙）、`碳纤`（`carbon-copper`：碳纤维黑 × 熔铜激光橙）、`偏光`（`dichroic-quartz`：光学石英 × 偏光干涉紫）。
- **纯 React AST 安全公式渲染（`web/src/utils/safeLatex.tsx` · `W8-04` / `W8-06`）**：
  - 零 `dangerouslySetInnerHTML`、零 `innerHTML`、零 CDN、有界递归（`MAX_MATH_DEPTH = 8`、`MAX_TOKENS_PER_EXPR = 2000`）；
  - 原生 JSX 还原上下标、分式、根号、希腊字母、关系符（如 `$\leqslant$`、`$\geqslant$`）、化学式与 `$W_{1}$`/`$m_{MC1}$` 等公式；
  - Wave 8.5（`W8-06`）协同补充：纯 React 白名单解析遗留 `<sup>...</sup>` / `<sub>...</sub>`（带属性或非法标签仍按纯文本转义）、PUA 连字修复、LaTeX 外部 `\*` 反转义、`\tag{N}` 公式编号右对齐展示，并在 `EvidenceDrawer` 中借助 `adjacent_blocks` 无缝衔接相邻行间公式块。
- **凭证安全**：API Key 仅驻留当前标签页 `sessionStorage`（键名 `polymer_kb_api_key`），**绝不写入 URL 或 `localStorage`**；凭证变更/清除同步清空受鉴权历史答案。

---

## 11. 仓库目录结构

```text
polymer-kb/
├── README.md                              # 本文档（Wave 8.5 完整技术手册）
├── Dockerfile                             # 多阶段容器构建（非 root UID/GID 10001 + /healthz）
├── .dockerignore                          # 构建上下文忽略规则
├── docker-compose.yml                     # 4 容器基础栈（PG 16 + Milvus 2.5.4 + MinIO + etcd）
├── docker-compose.gateway.yml             # 统一网关叠加编排文件
├── pyproject.toml                         # 依赖、polymer-kb 脚本入口与 ruff / pytest 配置
├── .env.example                           # 33 项环境变量模板（20 基础 + 13 GATEWAY_*）
├── deploy/
│   ├── Caddyfile                          # 流式无缓冲 Caddy 反代模板（flush_interval -1）
│   └── nginx.conf                         # 流式无缓冲 Nginx 反代模板（proxy_buffering off）
├── docs/
│   ├── PRD.md                             # 产品与架构规格书（v2.5）
│   ├── README_PLAIN.md                    # 零基础大白话完整版
│   ├── USAGE_GUIDE.md                     # FastAPI & FastMCP 实战手册
│   ├── GATEWAY_GUIDE.md                   # 单端口网关交付与接入指南
│   ├── OPTIMIZATION_CHANGELOG.md          # Wave 1 → Wave 8.5 演进总账与验收记录
│   ├── TEST_AND_OPTIMIZATION_REPORT.md    # 100 篇论文三轮压测与消融报告
│   ├── QUERY_MODES_EXPLAINED.md           # Mode A/B/C 路由机制详解
│   ├── PROJECT_EXPERIMENT_DATA_PLAN.md    # Wave 6 L5 实验数据设计文档
│   ├── WAVE_7E_SPEED_AND_STREAMING_PLAN.md # Wave 7E 极速与真流式设计文档
│   └── architecture/                      # 架构全景概览
├── sql/
│   ├── 001_init_schema.sql                # L1–L4 核心 10 表 + 逻辑视图 v_searchable_properties
│   ├── 002_expand_polymer_families.sql    # polymer_family 扩为 17 族闭集
│   ├── 003_project_experiment_schema.sql  # scope_tag 64B + 5 类 doc_type + L5 实验 5 表
│   └── 004_support_plus_minus_values.sql  # PAPER 专用 plus_minus 安全闭区间
├── src/polymer_kb/                        # 主系统源码（物理隔离：0 import awr）
│   ├── cli.py                             # 统一全生命周期 polymer-kb CLI
│   ├── config.py                          # Pydantic Settings（含 GATEWAY_* 配置）
│   ├── runtime.py                         # 统一运行时容器与密钥脱敏
│   ├── domain/                            # 纯领域规则（零外部 IO）
│   │   ├── families.py                    # 17 族闭集与 infer_polymer_family
│   │   ├── properties.py                  # 17 项核心物性词表、单位换算与物理边界
│   │   ├── intervals.py                   # 区间解析、plus_minus / 拒收规则与 ε 相交
│   │   ├── conditions.py                  # NULL 三分支等价与 8 维容差比对
│   │   ├── standards.py                   # ISO/ASTM/UL/GB 标准族与试样码归一
│   │   ├── identity.py                    # 稳定 block_id 与同源 extract_exact_tokens
│   │   ├── bilingual.py                   # Wave 8 高分子双语受控词表 + qwen-turbo 缓存改写
│   │   └── text_clean.py                  # Wave 8.5 MinerU 文本规范化（PUA/sup/sub/\*）
│   ├── db/{connection.py,migrate.py}      # 线程安全 LIFO 连接池与幂等 SQL 迁移
│   ├── clients/{dashscope.py,mineru.py}   # DashScope（Keep-Alive / LRU / stream_chat）与 MinerU v4
│   ├── ingestion/                         # 解析、校验、冲突闭环、审核 CLI 与管道
│   ├── sync/                              # 双轨属性卡、Milvus 2.5.4、pg_fallback、worker、reconcile
│   ├── query/                             # models/sql_builder/pg_gate/router/multiturn/reranker/retriever/answerer
│   ├── experiments/                       # Wave 6/6D/8: models, spreadsheet, importer, analytics, doe, advisor, clone_and_draft
│   ├── api/                               # app, auth, middleware, schemas, service, streaming, workflows, wave6d, openai_compat, ui
│   └── mcp/server.py                      # FastMCP 4 个原子工具（stdio + Streamable HTTP）
├── web/                                   # React 19 + Vite 6 + TS 5.7 V3 门户 SPA
│   ├── package.json                       # 前端依赖与 vitest / tsc / vite 脚本
│   └── src/                               # pages/, components/, state/, api/, styles/, utils/{safeLatex,safeMarkdown,conditions,...}
├── eval/                                  # 评测框架（tds_generator, corpus_freeze, dev_check, metrics, blind_eval, stress100）
├── data/eval/                             # 受版本控制锁文件与盲测归档（PDF/缓存/traces 均 gitignore）
└── tests/                                 # 1242+ 项 pytest 单元与 E2E 测试（+ web/src/__tests__ 67 项 vitest）
```

---

## 12. 安装部署、统一网关与完整使用手册（CLI / REST / MCP / OpenAI / Docker）

### 12.1 环境初始化与前端构建（Windows PowerShell）

```powershell
cd D:\codeSpace\BigModel\polymer-kb

# 1. 配置环境变量（填入 MINERU_API_KEY、DASHSCOPE_API_KEY 等）
Copy-Item .env.example .env

# 2. 启动 4 容器基础栈（PG 16 + Milvus 2.5.4 + MinIO + etcd）
docker compose up -d

# 3. 安装 Python 3.12 依赖并执行 sql/001..004 幂等迁移
python -m venv .venv
.\.venv\Scripts\pip.exe install -e ".[dev]"
.\.venv\Scripts\polymer-kb.exe db migrate --profile v1

# 4. 构建 React 19 V3 门户静态资源（产出 web/dist）
cd web
npm ci
npm run build
cd ..

# 5. 启动单端口统一网关（默认绑定 127.0.0.1:8000）
.\.venv\Scripts\polymer-kb.exe serve --profile v1 --host 127.0.0.1 --port 8000
```

> **低配降级**：内存不足 16 GB 时可仅启动 `docker compose up -d postgres` 并在 `.env` 设置 `RETRIEVAL_BACKEND=pg_local_fallback`。  
> **国内直连**：存在 `HTTP_PROXY` / `HTTPS_PROXY` 时，可在 `polymer-kb` 命令加 `--direct`（`trust_env=False`）。

### 12.2 统一 `polymer-kb` 全生命周期 CLI 速查表

| 类别 | 命令 | 关键参数与用途 |
| :--- | :--- | :--- |
| **问答** | `polymer-kb ask "<问题>"` | `--profile {v1,stress100}`, `--direct`, `--no-verify`, `--experiment-id {E0..E4b}`, `--scope`, `--cross-doc`, `--top-k`, `--json` |
| **问答** | `polymer-kb chat` | 只读多轮交互 REPL（保留最近 6 轮上下文；内置 `/help`, `/profile`, `/status`, `/evidence <block_id>`, `/reset`, `/clear`, `/quit`, `/exit`） |
| **网关** | `polymer-kb serve` | `--host`, `--port`, `--auth-mode {none,api_key}`, `--no-mcp`, `--enable-openai-compat`, `--allow-insecure-public`（同时托管 Web + REST + `/mcp` + 可选 `/v1`） |
| **状态** | `polymer-kb status` | 检查 PG、向量索引与 outbox 就绪态（`--json`；`ready` 退出码 `0`，否则 `1`） |
| **MCP** | `polymer-kb mcp` | `--transport {stdio,http}`, `--host`, `--port` (默认 `8001`), `--path` (`/mcp`), `--auth-mode`, `--allow-insecure-public` |
| **数据库** | `polymer-kb db migrate` | `--profile`, `--db-name`, `--database-url`；按序幂等执行 `sql/*.sql` |
| **入库** | `polymer-kb ingest <pdf>` | 透传至 `polymer_kb.ingestion.pipeline`（支持 `--doc-type`, `--polymer-family`, `--primary-grade`, `--allow-paper-plus-minus`, `--json`） |
| **审核** | `polymer-kb review ...` | 透传至 `polymer_kb.ingestion.review_cli`（`list`/`approve`/`edit-approve`/`reject`，支持 `--supersede-existing`） |
| **同步** | `polymer-kb sync worker` | 透传至 `polymer_kb.sync.worker`（`--drain`, `--json`） |
| **同步** | `polymer-kb sync reconcile` | 透传至 `polymer_kb.sync.reconcile`（`--check`, `--repair`, `--json`） |
| **实验** | `polymer-kb exp-template <out.xlsx>` | 生成 7-Sheet 实验工作簿模板（`--blank` 仅写表头） |
| **实验** | `polymer-kb exp-import <input>` | 导入 `.xlsx`/`.json`/CSV 目录（`--sync`, `--dry-run`, `--no-outbox`, `--allow-v1-write`, `--json`；默认拦截写入冻结 `v1`） |
| **实验** | `polymer-kb exp-advise <code> "<目标>"` | 运行 Mode D 双源实验方案建议（`--no-literature`, `--top-k`, `--json`；严格隔离 `project:<code>`） |

### 12.3 FastAPI 单端口 REST 端点一览

#### A. 15 条公开 OpenAPI 契约端点（`/docs` / `/openapi.json`）

| 方法与路径 | 功能 | 关键契约与安全规则 |
| :--- | :--- | :--- |
| `GET /healthz` | 存活探针 | **零 IO**、免鉴权，返回 `HealthResponse` |
| `GET /readyz` | 就绪探针 | 实查 PG 4 项计数与向量索引；异常返 `503`；`api_key` 模式下**需鉴权** |
| `GET /api/v1/entities/resolve` | 牌号实体消歧 | 精确/审批别名/精确词元匹配 + `relations` |
| `POST /api/v1/query/properties` | PG 硬门控查询 | 1:1 `MultiPropertyFilterQuery`（8 字段含 `grades`），返回单元格 `citation` 与条件桶 |
| `POST /api/v1/query` | 智能路由查询 | Mode A / B / C 路由与 `experiment_id` 开关 |
| `POST /api/v1/answer` | 接地问答 | Mode A 零聊天 LLM；Mode B/C 经二阶段事实核验 |
| `POST /api/v1/search/literature` | 显式 Mode B 检索 | 显式 `evidence_role` 与 `can_promote_numbers_as_verified_fact` |
| `GET /api/v1/evidence/{block_id}` | 原文块与单元格溯源 | 完整原文/HTML/LaTeX/`table_grid_json`/脚注（`W8-05` 含同域 `adjacent_blocks`）；放行返 `property_fact`，未放行返 `property_audit` |
| `GET /api/v1/documents/{doc_id}/revisions` | 历史版次审计 | 同 `revision_group_key` 同域版次与状态计数 |
| `GET /api/v1/projects` | 授权课题列表 | 按调用方作用域或 `?discover=true` 发现课题 |
| `GET /api/v1/projects/{project_code}/snapshot` | 课题分析快照 | 帕累托联合达标、Gap/Delta/Redline 汇总（跨课题返 `404`） |
| `POST /api/v1/projects/{project_code}/advise` | Mode D 双源建议 | 融合 L5 分析 + DoE + 双语文献桥接 + 4 道零 LLM 护栏 |
| `GET /api/v1/catalog/overview` | 目录总览 | 17 族分布、17 项物性词表与网关能力声明 |
| `GET /api/v1/catalog/documents` | 文档分页目录 | 支持按家族/类型/关键词/最新版过滤 |
| `GET /api/v1/catalog/grades` | 牌号分页目录 | 安全转义 `ILIKE` 厂商搜索 + `has_manufacturer` 区分商业 TDS 与论文试样 |

#### B. 隐藏扩展端点（`include_in_schema=False`，不改变 15 路径公开 OpenAPI）

- **流式 SSE（`api/streaming.py` & `api/wave6d.py`）**：`POST /api/v1/answer/stream`（增量 `stage`/`structured`/`evidence`/`token`/`done`/`error` + 断连取消）、`POST /api/v1/projects/{project_code}/advise/stream`。
- **工作流（`api/workflows.py`）**：`GET /api/v1/projects/template.xlsx`、`POST /api/v1/projects/import`（10 MiB 分块限流 + Zip-Bomb/XXE 防护 + 冻结 `v1` 写保护 `409`）、`GET /api/v1/review/queue`、`POST /api/v1/review/{review_id}/decision`（`reviewer`/`admin` + Defense B）。
- **Wave 6D（`api/wave6d.py`）**：`GET /api/v1/projects/{project_code}/doe`、`POST /api/v1/projects/{project_code}/runs/clone`、`POST /api/v1/projects/{project_code}/report-drafts/extract`、`POST /api/v1/projects/{project_code}/report-drafts/{review_id}/confirm`。
- **可选 OpenAI 兼容层（`api/openai_compat.py`，默认关闭）**：`GET /v1/models`、`POST /v1/chat/completions`（`stream=false/true` 真流式，暴露模型 ID `polymer-kb`）。
- **SPA 静态入口**：`GET/HEAD` `/`、`/explorer`、`/catalog`、`/integrations`、`/assets/{asset_path:path}`。

### 12.4 FastMCP 4 个原子工具与网关安全护栏

FastMCP 在 `stdio` 与 Streamable HTTP `/mcp` 上严格共用 **4 个原子工具**（无第 5 个工具）：`resolve_material_entity`、`query_structured_properties`（7 参数，不含 `grades`）、`search_literature_evidence`、`get_evidence_source`。

```json
{
  "mcpServers": {
    "polymer-kb": {
      "url": "http://127.0.0.1:8000/mcp",
      "headers": {
        "X-API-Key": "<YOUR_API_KEY>"
      }
    }
  }
}
```

- **Fail-Closed 非回环护栏**：绑定非回环地址（如 `0.0.0.0`）且 `GATEWAY_AUTH_MODE=none` 时拒绝启动（退出码 `2`），生产务必配置 `GATEWAY_AUTH_MODE=api_key` 与 `GATEWAY_API_KEYS_FILE` / `GATEWAY_API_KEYS_JSON`。
- **纯 ASGI 治理中间件**：`X-Request-ID` 透传、统一 `error_envelope`、密钥自动脱敏、CORS、安全响应头、`TokenBucketRateLimiter`（`429 + Retry-After`）、每事件循环并发信号量（`GATEWAY_MAX_CONCURRENT_LLM`）与结构化 JSON 审计日志（`polymer_kb.gateway.audit`）。

### 12.5 Docker 多阶段容器化与反代模板

根目录 `docker-compose.yml` 严格保持 4 容器基础栈；网关通过多阶段 [`Dockerfile`](Dockerfile)（非 root UID/GID `10001`）与 [`docker-compose.gateway.yml`](docker-compose.gateway.yml) 叠加交付：

```powershell
docker compose -f docker-compose.yml -f docker-compose.gateway.yml up -d --build
```

- 生产环境反代模板见 [`deploy/Caddyfile`](deploy/Caddyfile)（`flush_interval -1`）与 [`deploy/nginx.conf`](deploy/nginx.conf)（`proxy_buffering off`、`proxy_cache off`），确保 SSE 与 `/mcp` 逐帧透传。详见 [`docs/GATEWAY_GUIDE.md`](docs/GATEWAY_GUIDE.md)。

---

## 13. 正式盲测与 Wave 1 → Wave 8.5 演进摘要

### 13.1 只读冻结盲测基线（E0–E4b · `data/eval/eval_report_v1_official.md`）

批次 `s502o-20261215T131415Z`（12 份冻结 PDF，40 题盲测 × 7 组 = 280 条轨迹，`n = 28` 检索/硬门控题，`Review-Gated Coverage = 28/30 = 93.3%`）：

| 实验组 | 配置 | Doc Recall@5 / MRR@5 / NDCG@5 | Block Recall@5 / MRR@5 / NDCG@5 | 误放对照（题数 / 行数 / 未拒答） |
| :--- | :--- | :---: | :---: | :---: |
| **`E0`** | PyPDF 固定切块 + Dense | `0.8750 / 0.8155 / 0.8261` | `n/a` | `11 / 19 / 5` |
| **`E1`** | MinerU `parsed_chunk` + Dense | `0.7321 / 0.7321 / 0.7281` | `0.6071 / 0.4268 / 0.4715` | `7 / 18 / 5` |
| **`E2a`** | `E1` + 中文 BM25 + RRF(`k=60`) | `0.8214 / 0.7798 / 0.7823` | `0.7321 / 0.4637 / 0.5289` | `10 / 21 / 5` |
| **`E2b`** | `E2a` + `sparse_exact` + RRF | `0.9464 / 0.8690 / 0.8777` | `0.6607 / 0.3774 / 0.4336` | `13 / 22 / 5` |
| **`E3`** | `E2b` + `gte-rerank-v2` 保护截断 | `0.7321 / 0.7321 / 0.7281` | `0.6786 / 0.5726 / 0.5993` | `7 / 20 / 2` |
| **`E4a`** | `E3` + `property_card`（弱路由） | `0.8571 / 0.8393 / 0.8440` | `0.8214 / 0.7036 / 0.7308` | `10 / 24 / 2` |
| **`E4b`** | **完整系统（三模式路由 + PG 硬门控）** | **`1.0000 / 1.0000 / 1.0000`** | **`0.9643 / 0.9000 / 0.9160`** | **`0 / 0 / 0`**（2/2 阻塞题拒答） |

- **Layer 1 & 3（`E4b`）**：抽取 F1 **`98.5%`**、错误自动放行 **`0.0%`**、引用坐标合法率 **`91/91 (100%)`**、无答案拒答 **`10/10 (100%)`**；Wave 1/2 探索性复测结构化精确率 **`21/21 (100%)`**、忠实度 **`5/7 (71.4%)`**（[`eval_report_exploratory_post_peek.md`](data/eval/eval_report_exploratory_post_peek.md)）。

### 13.2 Wave 1 → Wave 8.5 关键里程碑（完整记录见 [`docs/OPTIMIZATION_CHANGELOG.md`](docs/OPTIMIZATION_CHANGELOG.md)）

| 波段 | 关键交付 | 代表性验收指标 |
| :--- | :--- | :--- |
| **Wave 1–4** | 噪声过滤、104 篇 `stress100` 压测平台、自适应分块、17 族 `sql/002`、样本按文档隔离 | `stress100` 104/104 入库、Faithfulness `11/12 (91.7%)`、跨文档碰撞 `7 → 0` |
| **Wave 5** | 二阶段“先查后判” JSON 差分核验、`max_chunks_per_doc=2`、零依赖控制台 | `100` 篇英文 Faithfulness 首次 `3/3`、`/api/v1/answer p95` 腰斩 (`30.6s → 16.0s`) |
| **Wave 6 / 6D** | `sql/003` L5 实验 5 表、7-Sheet `.xlsx` 模板、Mode D 护栏、DoE（L4/L8/L9/RSM CCD/最速上升）、克隆微调与周报人工确认流 | 强课题隔离零泄漏、帕累托识破 `2/3`、周报暂存 `experiment_runs +0` |
| **Wave 7A / 7B** | 对抗止血、`sql/004` `PAPER` 专用 `mean ± sd` 闭区间、学术表头/脚注强化、方向占位词过滤 | `stress100` 活跃 `auto_approved` **`219→580`（`22.3%→54.7%`）**、331 条 `plus_minus` 自动通过 |
| **Wave 7C** | 鉴权与自动发现课题、LIFO PG 连接池、令牌桶限流、SSE 进度流与多轮记忆、Web 导入与审核工作台 | 16 线程 64 查 **`132.1 ms`**、SSE TTFT **`3.6 ms`**、开放队列实时读 `1090` |
| **GW-01..07** | 单端口统一网关、Streamable HTTP `/mcp`、可选 `/v1`、React 19 V3 门户、Dockerfile/Caddy/Nginx、学术角标引用与 WCAG AA、防提示词泄漏 | 毒舌甲方实机逐页复测 **`54 → 84 → 92 → 95/100`** |
| **Wave 7D / 7E / 7F** | Mode C 三阶机理回退与 `answer-v6`、显式 `project:<code>` `raw_fact` 白名单、零精度损失真流式与精确缓存、Mode A 同义词合并与动态多条件高亮 | Mode C `mechanism_present` **`4/4`**, `verified_citations` **`27/27 (100%)`**；原 `27.02s` 题物性首屏 **`18.8 ms`** / 首字 **`3.65 s`** |
| **Wave 8 (`W8-01..04`)** | Mode C 前缀隔离与跨子句条件绑定、跨语种 4 合 1 检索与语言感知精排、双语 Mode D 桥接与 `[外部文献\|...]` 护栏、纯 React `safeLatex.tsx` | 图 2 `UL94 V-0 + 1.6 mm` 精准放行、`082` PBOZ-DOPO **`5/5 (0.778)`**、`080` a-MWCNTs **`5/5 (0.819)`**；`1242 passed + web 67 passed` |
| **Wave 8.5 (`W8-05..07`)** | *收口包*：MinerU 存储文本规范化（PUA/`<sup>`/`<sub>`/`\*`）、Unicode 作者行降噪、`adjacent_blocks` 邻近公式联动、前端 `\tag{N}` 与安全 `sup/sub` 渲染、README 全面更新（本文档） | 基于 Wave 8 基线 `main @ df99499`（代码 `9b8d02b`）严守不动冻结 `v1` 主库、`0 import awr`、15 路径 OpenAPI 不变 |

---

## 14. 测试验收、合规红线与 AWR 物理隔离

```powershell
cd D:\codeSpace\BigModel\polymer-kb
$env:OPENBLAS_NUM_THREADS='1'; $env:OMP_NUM_THREADS='1'; $env:MKL_NUM_THREADS='1'

# 1. Python 静态检查与全量回归（Wave 8 基线：1242 passed, 1 skipped, ruff 0 告警）
.\.venv\Scripts\python.exe -m ruff check src tests eval
.\.venv\Scripts\python.exe -m pytest -q

# 2. React 门户类型检查、单测与生产构建（Wave 8 基线：67 passed）
Push-Location web
npm run typecheck; npm test; npm run build
Pop-Location

# 3. 冻结语料校验与双轨 0 差异对账（期望 total_diff = 0）
.\.venv\Scripts\python.exe -m eval.corpus_freeze --verify-only
.\.venv\Scripts\polymer-kb.exe sync reconcile --profile v1 --check --json

# 4. 百篇论文隔离压测（仅写 polymer_kb_stress100 与独立集合，绝不碰冻结 v1 库）
.\.venv\Scripts\python.exe -m eval.stress100 --stage all --limit 10
```

- **AWR 物理隔离**：`src/polymer_kb/` 与 `eval/` 经 AST 与子进程验证 **0 处 `import awr`**，主系统完全独立运行。
- **冻结 `v1` 写保护**：默认 `exp-import`、Web 上传导入及克隆/周报写入遇到冻结 `v1` 库直接拦截返回 **`409 FROZEN_V1_WRITE_BLOCKED`**（仅 `admin` 显式放行）。
- **盲测与 Schema 红线**：绝不改动 `sql/001..004`（含 `sql/004_support_plus_minus_values.sql`）与冻结 `data/eval/*`；`eval/blind_eval.py --official` 拒绝覆写已归档官方报告。
- **安全与版权红线**：`.gitignore` 屏蔽 `.env`、`volumes/`、`data/raw_pdfs/`、`data/parsed_cache/`、`data/llm_cache/`、`data/eval/eval_traces/` 与 `*.pdf`；Web 门户严格 **零 CDN、零 `innerHTML` / `dangerouslySetInnerHTML`、零科技蓝、API Key 仅驻留 `sessionStorage`**。
