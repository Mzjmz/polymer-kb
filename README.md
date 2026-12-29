# polymer-kb — 高分子材料 TDS、科学文献与课题实验多模态混合知识库

> **文档导航（七份手册，按需跳转）**
>
> - 📘 **完整技术手册（当前文档）**：[`README.md`](README.md)
> - 📗 **零基础大白话完整版**：[`docs/README_PLAIN.md`](docs/README_PLAIN.md)
> - 🚀 **FastAPI & FastMCP 实战手册（含请求/响应拆解）**：[`docs/USAGE_GUIDE.md`](docs/USAGE_GUIDE.md)
> - 🌐 **单端口统一网关交付与接入指南（鉴权 / MCP HTTP / OpenAI / Docker）**：[`docs/GATEWAY_GUIDE.md`](docs/GATEWAY_GUIDE.md)
> - 📊 **156 题严格冷启动评估报告（`commercial_v2`）**：[`docs/EVAL_V2_PRODUCTION_REPORT.md`](docs/EVAL_V2_PRODUCTION_REPORT.md)
> - ⚡ **双轨真实 PG+Milvus+2-Worker 压测报告**：[`docs/LOAD_BENCHMARK_REPORT.md`](docs/LOAD_BENCHMARK_REPORT.md)
> - 📋 **演进总账与验收记录（Wave 1 → v1.0）**：[`docs/OPTIMIZATION_CHANGELOG.md`](docs/OPTIMIZATION_CHANGELOG.md)

面向高分子材料物性表（TDS）、中英文科学文献与课题实验数据的本地可验证知识库引擎与单端口融合网关。基于 **PostgreSQL 16（L1–L5 事实真源，`sql/001..011`）+ Milvus 2.5.4（`qwen3.7` 2048 维 + 双列中英 BM25 + 精确词元混合索引）+ MinerU v4（多模态版面解析）+ 阿里云百炼 DashScope（确定性缓存与真流式）+ FastAPI / FastMCP** 构建，核心目标是在工程选材、机理检索与实验方案推荐中实现：**跨属性精确筛选、硬门控 0 误放、单元格级原文溯源、跨语种高精度召回、零精度损失流式响应、以及无答案安全拒答**。

> [!NOTE]
> **架构演进提示（Frontend Decoupling → M1 Headless 纯粹 RAG）**
> 交互式 Web 前端门户已完成 100% 迁移至独立上层工作台仓库 **`polymer-studio`**（`apps/portal`，M0 已闭环）。`polymer-kb` 本仓已冻结 **`v1.0` 契约**，即将进入 **M1 Headless 纯粹 RAG 模式**（后续将移除仓内 `web/` 与内联 `api/ui.py`，专注 PostgreSQL + Milvus + REST + MCP 底座）。

> **当前基线总览（`Polymer-KB v1.0` · Stage A–C 纯粹 RAG 固底封版 · 2026-12-29）**
>
> | 维度 | 当前 v1.0 实测基线 |
> | :--- | :--- |
> | **本体与词表真源** | **34 个标准高分子家族**（`POLYMER_FAMILIES`）· **33 项商采 + 科研标准物性**（`PROPERTY_VOCABULARY` + 5 项 `condition_direction`）· **55 节点加性助剂/改性小 DAG 本体**（`contracts/taxonomy.py`） |
> | **四模式路由与零依赖契约** | **Mode A**（SQL 硬门控查表/筛选 + Near-Miss 类比建议）· **Mode B**（跨语种 DBSF + Max-Dominant 检索）· **Mode C**（前缀隔离 + 并行双轨复合）· **Mode D**（L5 实验分析 + DoE + 双语文献桥接）；新增零外部依赖 `src/polymer_kb/contracts/`（`scope` / `authority` / `egress` / `taxonomy`） |
> | **单端口统一网关与并发治理** | `polymer-kb serve` 托管：**15 条公开 OpenAPI REST** + **Streamable HTTP `/mcp`（严格 4 原子工具，`create_mcp_http_app()` 强制共享鉴权中间件）** + **可选 OpenAI `/v1` 兼容层**（独立召回/精排线程池 + 截止超时、DashScope 流式 `32` / 一元 `64` 非阻塞信号量、生产默认禁用低保真 PyPDF 回退） |
> | **PostgreSQL 16 真源** | **`sql/001`–`sql/011`** 幂等迁移（`005` pg_trgm、`006` 反馈、`007` 34 族、`008` PDF 上传队列、`009` 条件/租户加固、`010` 33 物性与 5 方向、`011` **`corpus_generations` 24 个 PG16 语句级触发器**，语料版本探测 `52.09 ms →` **`0.079 ms`（659× 加速）**） |
> | **Milvus 2.5.4 索引** | **`v2` / `commercial_v2`** 生产集合升级为 **`qwen3.7-text-embedding`（2048 维稠密向量）+ `qwen3.7-text-rerank`** + **DBSF + Max-Dominant** 融合与三路混合召回（历史冻结 `v1` 仍保留 `text-embedding-v3` 1024 维只读基线） |
> | **156 题严格冷启动评估** | `commercial_v2`（`--isolate-profile-cache`，`full_verified` `cache_hit_rate=3.3%`）：总体通过率 **`93.0% (145/156)`** · 路由准确率 **`98.7%`** · Doc Hit@5 **`100.0%`** · 引用核验 **`100.0%`** · 注入防御 **`100.0%`** · Near-Miss **`87.5%`** · Mode D **`90.0%`** · P50 `11.8 s` / P95 `30.4 s` / 单题约 `¥0.00775` |
> | **双轨真实压测** | Track 1（真实 PG16 只读 + 真实 Milvus + 真实 2-Worker Uvicorn，`c=4/8/16/32`，`redis_mode="disabled_local"`）：**`160/160` HTTP `200`** · 峰值 **`46.53 req/s`** · `corpus_generations` 执行 **`0.118 ms`** · `pg_stat_activity` 峰值 `14/4`；Track 2（真实 DashScope 分档空缓存真冷启动）：**`12/12` 成功 / `0%` 失败 / 熔断器全部 `closed`** |
> | **自动化测试与三库对账** | `pytest` **`3,358 passed, 2 skipped`** · `ruff` **0 告警** · 三库 PG↔Milvus 零差异：冻结 `polymer_kb (v1)` **`1,055 + 22`** · `stress100` **`20,387 + 253`** · `commercial_v2` **`22,737 + 421`**（全部 **`total_diff=0`**） |

---

## 目录

1. [项目解决的核心痛点](#1-项目解决的核心痛点)
2. [整体架构与四模式引擎（Mode A / B / C / D）](#2-整体架构与四模式引擎mode-a--b--c--d)
3. [材料分类、实体定义与 33 项物性标准体系](#3-材料分类实体定义与-33-项物性标准体系)
4. [双库分工：哪些存关系库，哪些存向量库](#4-双库分工哪些存关系库哪些存向量库)
5. [PostgreSQL 16 全表字典与真实样例数据（`sql/001..011`）](#5-postgresql-16-全表字典与真实样例数据sql001011)
6. [Milvus 2.5.4 Schema、索引参数与双轨真实样例（v2 2048 维 vs 冻结 v1 1024 维）](#6-milvus-254-schema索引参数与双轨真实样例v2-2048-维-vs-冻结-v1-1024-维)
7. [切块策略深度拆解、商采 TDS 适配与 MinerU 文本清洗](#7-切块策略深度拆解商采-tds-适配与-mineru-文本清洗)
8. [从 PDF / 实验工作簿到向量库：入库、校验、冲突闭环与 Outbox 同步](#8-从-pdf--实验工作簿到向量库入库校验冲突闭环与-outbox-同步)
9. [检索、跨语种 4 合 1 召回、DBSF + Max-Dominant 融合、精排与数值推演](#9-检索跨语种-4-合-1-召回dbsf--max-dominant-融合精排与数值推演)
10. [前端迁移动态与历史 V3 门户说明（Headless 演进）](#10-前端迁移动态与历史-v3-门户说明headless-演进)
11. [仓库目录结构](#11-仓库目录结构)
12. [安装部署、统一网关与完整使用手册（CLI / REST / MCP / OpenAI / Docker）](#12-安装部署统一网关与完整使用手册cli--rest--mcp--openai--docker)
13. [v1.0 冷启动评测、双轨真实压测与历史演进摘要](#13-v10-冷启动评测双轨真实压测与历史演进摘要)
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

![五层混合底座与单端口统一网关架构](docs/assets/architecture-overview.png)

### 2.2 四模式查询与决策架构（Mode A / B / C / D）

| 模式 | 典型问句与场景 | 核心执行链路与关键特性（v1.0 基线） | 典型耗时（`commercial_v2` 实测） |
| :---: | :--- | :--- | :--- |
| **Mode A** | 精确查表、跨属性区间筛选、多牌号对比（如“`列出阻燃等级为 UL94 V-0 的 PC 牌号`”） | **PG 参数化 SQL 硬门控**（仅查 `v_searchable_properties`）+ 同义词合并、标准族防串扰与谓词去重 + 显式 `project:<code>`（且无 `min_trust_level`）放行 `raw_fact` + 拒答后挂载 `contracts/taxonomy.py` 非事实类比建议 | Track 1 压测 `c=4` P50 **`34.7 ms`**；156 题评估 P50 **`26.4 ms`** |
| **Mode B** | 开放机理、改性路线、工艺因果问答（如“`主链型苯并噁嗪含磷聚合物如何兼顾阻燃与增韧？`”） | **跨语种 4 合 1 检索 + DBSF / Max-Dominant 融合**（双语词表 + 独立熔断改写器 + `qwen3.7-text-embedding` 2048 维 + 双列中英 BM25 + `qwen3.7-text-rerank`；显式 opt-in 时启用 `taxonomy.py` 弱扩展）+ 符号预检 + 二阶段异构核验（`deepseek-v4.1-flash` 优先 / `qwen-plus` 兜底） | Track 1 压测 `c=4` P50 **`141.5 ms`**；156 题冷启动 P50 **`16.7 s`** |
| **Mode C** | 结构化筛选 + 机理原因复合问句（如“`筛选 UL94 V-0 且厚度 1.6 mm 的 PC 牌号，并解释其无卤阻燃机理`”） | 前缀隔离 `extract_structured_filter_prefix()` + 跨“且”子句语义条件绑定 + 独立召回/精排线程池并发双轨执行（强制 `include_property_cards=False`）+ `<verified_gated_facts readonly="true">` 只读桥接与防内部提示词泄漏清洗 | Track 1 压测 `c=4` P50 **`226.4 ms`**；156 题冷启动 P50 **`18.4 s`** |
| **Mode D** | 课题内部实验复盘与下一轮实验方案建议（如“`基于 pa66_fr_demo 历史失败，如何兼顾 UL94 V-0 和冲击强度？`”） | **L5 强作用域隔离（`project:<code>`）** + 确定性帕累托联合达标与 Gap/Delta/Redline 分析 + 确定性统计 DoE（`L4/L8/L9`、RSM CCD、最速上升、GP-MOBO）+ Gap+Redline 双语公开文献桥接（严守 `public` 域）+ 零 LLM 硬护栏（`wt%` 守恒、温控上限、化学红线、`[外部文献\|...]` 与 `[Run-XX]` 审计） | 156 题冷启动 P50 **`33.0 s`**（通过率 **`90.0%`**，质量守恒 `100.0%`） |

### 2.3 v1.0 零依赖契约边界与并发治理（`src/polymer_kb/contracts/`）

为支撑上层 `polymer-studio` 解耦与生产级多 Worker 并发安全，v1.0 新增零外部依赖、零反向依赖契约包 `src/polymer_kb/contracts/`：

- **`scope.py`**：标准化 `project_code` / `scope_tag` 校验（最大长度 `MAX_SCOPE_TAG_LEN`），全链路防空值/通配符/跨租户走私；
- **`authority.py`**：6 级证据权威分级（`AUTHORITY_TIER_RANK`：`expert_verified > tds_standard > lab_internal_project > peer_reviewed_paper > patent_disclosure > unverified_other`）；
- **`egress.py`**：三态私域零外泄策略（`block` / `allowlist` / `dev_allow`），通过 `ContextVar`（`ACTIVE_EGRESS_SCOPE`）确保非 `public` 私有数据在生产环境禁止流向未授权外部 API；
- **`taxonomy.py`**：**55 节点加性助剂/改性 3 层 DAG 本体**（10 个 `functional_class` + 8 个 `chemical_subfamily` + 37 个 `commercial_or_specific`，刻意排除树脂基体以免与 `domain/families.py` 混淆），支持 Mode A 拒答后的非事实类比建议（`resolve_taxonomy_analogies`）与 Mode B/MCP 显式 opt-in 弱扩展（`expand_taxonomy_terms`）。
- **并发与安全性治理**：召回与精排拆分为独立有界线程池并强制截止超时；DashScope 客户端实施 **流式 `32` / 一元 `64` 非阻塞信号量**（防长尾打满阻塞）；FastMCP 通过 `create_mcp_http_app()` 强制挂载共享鉴权中间件；生产环境默认禁用低保真 `pypdf` 回退解析。

---

## 3. 材料分类、实体定义与 33 项物性标准体系

### 3.1 文档与材料四维分类体系

所有入库文档与牌号都受 PostgreSQL `CHECK` 约束严格校验：

| 分类维度 | 数据库字段 | 允许枚举值 | 工程定义与用途 |
| :--- | :--- | :--- | :--- |
| **文档类型** | `doc_type` | `TDS`、`PAPER`、`PATENT`、`LAB_EXPERIMENT`、`PROJECT_REPORT` | [`sql/001`](sql/001_init_schema.sql) 含前三类；[`sql/003`](sql/003_project_experiment_schema.sql) 扩展后两类用于课题实验台账与非标周报暂存。`PAPER` 自动开启 `allow_sample_codes=True` 与 `scope_generic_samples_by_doc=True`，并可按开关启用 `sql/004` `mean ± sd` 安全闭区间 |
| **高分子大类** | `polymer_family` | `ABS`、`EPOXY`、`LCP`、`MULTI`、`PA10T`、`PA11`、`PA12`、`PA46`、`PA6`、`PA612`、`PA66`、`PA9T`、`PBAT`、`PBT`、`PC`、`PDMS`、`PE`、`PEEK`、`PEI`、`PES`、`PET`、`PI`、`PLA`、`PMMA`、`POM`、`PP`、`PPA`、`PPS`、`PPSU`、`PSU`、`PTFE`、`PU`、`PVDF`、`TPU` | **34 个标准高分子家族**。由 [`sql/007_expand_commercial_ontology.sql`](sql/007_expand_commercial_ontology.sql) 从早期 `sql/002` 的 17 族扩充为 34 族闭集，与 `POLYMER_FAMILIES`（[`src/polymer_kb/domain/families.py`](src/polymer_kb/domain/families.py)）、`research_projects` 及 Milvus 标量共用。`infer_polymer_family` 优先匹配更具体子族（如 `PA612`/`PA66`/`PA46`/`PA12`/`PA11`/`PA9T`/`PA10T` 先于 `PA6`，`PPSU`/`PES` 独立于 `PSU`，`TPU` 先于 `PU`，`PEI` 先于 `PI`，`PE` 排除 `EK/S/T`），双树脂合金归 `MULTI` |
| **可见域隔离** | `scope_tag` | 默认 `public`；课题为 `project:<code>`（`VARCHAR(64)`） | [`sql/003`](sql/003_project_experiment_schema.sql) 将 `raw_documents.scope_tag` 从 32 字节安全扩为 64 字节；[`sql/009`](sql/009_condition_and_tenant_hardening.sql) 补齐 `entity_aliases` 租户隔离。所有 SQL、Milvus、LLM 缓存与审核队列均强制隔离 |
| **数据可信等级** | `trust_level` | `expert_verified` > `model_extracted` > `raw_fact` | 原文块与导入实验行默认为 `raw_fact`；模型抽取消歧并通过确定性校验为 `model_extracted`；人工专家审核批准为 `expert_verified` |

> **注（`condition_direction` 测试方向）**：[`sql/009`](sql/009_condition_and_tenant_hardening.sql) 与 [`sql/010`](sql/010_commercial_property_expansion.sql) 新增结构化 `condition_direction` 5 项合法枚举：`'MD'`、`'TD'`、`'ISO'`、`'IN_PLANE'`、`'THROUGH_PLANE'`（支撑模塑收缩率与导热系数各向异性区分）。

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

### 3.3 33 项商采 + 科研标准物性词表（`PROPERTY_VOCABULARY`）

定义在 [`src/polymer_kb/domain/properties.py`](src/polymer_kb/domain/properties.py)（[`sql/010_commercial_property_expansion.sql`](sql/010_commercial_property_expansion.sql) 配套放宽 `condition_direction` 支持 5 种方向）。模型抽取出的任何物性只要不在下表、单位不在白名单、或超出物理上下限，确定性校验器直接拒绝自动放行：

| 类别 | `property_name_std` | SI 标准单位 | 物理合法边界 | 绝对容差 `abs_eps` | 显式拒收单位 / 说明 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Physical** | `density` | `g/cm3` | `[0.8, 3.5]` | `0.0001` | 含 `kg/m³ (÷1000)`、`g/cc` |
| **Physical** | `water_absorption_24h` | `%` | `[0.0, 15.0]` | `0.0001` | — |
| **Physical** | `mold_shrinkage` | `%` | `[0.01, 5.0]` | `0.0001` | 含 `mm/mm (×100)`；支持 `MD/TD/ISO` |
| **Mechanical** | `tensile_strength` | `MPa` | `[5.0, 500.0]` | `0.0001` | `CFRP` 可按族放宽至 `extended_max=3500` |
| **Mechanical** | `tensile_modulus` | `MPa` | `[50.0, 60000.0]` | `0.001` | `CFRP` 可按族放宽至 `extended_max=300000` |
| **Mechanical** | `elongation_at_break` | `%` | `[0.1, 1000.0]` | `0.0001` | — |
| **Mechanical** | `flexural_strength` | `MPa` | `[10.0, 600.0]` | `0.0001` | — |
| **Mechanical** | `flexural_modulus` | `MPa` | `[50.0, 60000.0]` | `0.001` | `CFRP` 可按族放宽至 `extended_max=250000` |
| **Mechanical** | `flexural_strain` | `%` | `[0.05, 50.0]` | `0.01` | 商采扩展项 |
| **Mechanical** | `compressive_strength` | `MPa` | `[1.0, 1000.0]` | `0.5` | 商采扩展项（`extended_max=2000`） |
| **Mechanical** | `notched_impact_kj_m2` | `kJ/m2` | `[0.5, 200.0]` | `0.0001` | **拒收** `J/m`, `ft·lb/in` |
| **Mechanical** | `notched_impact_j_m` | `J/m` | `[5.0, 2000.0]` | `0.001` | **拒收** `kJ/m²`, `J/m²` |
| **Mechanical** | `unnotched_impact_kj_m2` | `kJ/m2` | `(0.0, 500.0]` | `0.0001` | **拒收** `J/m`, `ft·lb/in`, `ft-lb/in`, `J/cm`, `kgf·cm/cm` |
| **Mechanical** | `unnotched_impact_j_m` | `J/m` | `(0.0, 5000.0]` | `0.001` | **拒收** `kJ/m²`, `kJ/m2`, `J/m²`, `J/m2`, `mJ/mm²`, `mJ/mm2` |
| **Mechanical** | `shore_hardness_d` | `Shore D` | `[0.0, 100.0]` | `0.5` | **拒收** `Shore A`, `HA`, `Scale A`, `Shore OO`, `Rockwell`, `HRM/HRR/HRB` |
| **Mechanical** | `shore_hardness_a` | `Shore A` | `[0.0, 100.0]` | `0.5` | **拒收** `Shore D`, `HD`, `Scale D`, `Shore OO`, `Rockwell`, `HRM/HRR/HRB` |
| **Thermal** | `hdt` | `degC` | `[30.0, 350.0]` | `0.0001` | 含 `°C`, `°F`, `K` |
| **Thermal** | `vicat_softening_temp` | `degC` | `[30.0, 450.0]` | `1.0` | 商采扩展项 |
| **Thermal** | `glass_transition_temp` | `degC` | `[-120.0, 350.0]` | `0.0001` | `PI`/`PBI`/`PEEK` 可按族放宽至 `450` |
| **Thermal** | `melting_temp` | `degC` | `[50.0, 420.0]` | `0.0001` | — |
| **Thermal** | `cte` | `ppm/K` | `[1.0, 300.0]` | `0.0001` | **拒收**缺倍率的 `/K`, `/°C`, `1/K` |
| **Thermal** | `thermal_conductivity` | `W/(m*K)` | `(0.0, 500.0]` | `0.0001` | 含 `IN_PLANE`/`THROUGH_PLANE` 各向异性 |
| **Electrical** | `volume_resistivity` | `Ohm*cm` | `[1e6, 1e19]` | `0.0`（相对容差） | 支持 `T/G/M/k/mΩ·cm` 大小写区分 |
| **Electrical** | `surface_resistivity` | `Ohm/sq` | `[1e-6, 1e22]` | `0.0`（相对容差） | **拒收** `Ohm·cm`, `Ω·cm`, `Ohm·m`, `Ω·m` |
| **Electrical** | `dielectric_constant` | `dimensionless` | `[1.5, 20.0]` | `0.0001` | — |
| **Electrical** | `dissipation_factor` | `1` | `[1e-6, 1.0]` | `1e-06` | 无量纲损耗因数 |
| **Electrical** | `dielectric_strength` | `kV/mm` | `(0.0, 500.0]` | `0.0001` | 含 `MV/m`, `V/mil`, `kV/cm`, `V/mm` |
| **Electrical** | `comparative_tracking_index` | `V` | `[50.0, 600.0]` | `5.0` | CTI 漏电起痕指数 |
| **Flame** | `ul94_rating` | `enum` | `V-0/V-1/V-2/HB/5VA/5VB` | 无 | 存 `enum_value_std`，数值列恒 `NULL` |
| **Flame** | `limiting_oxygen_index` | `%` | `[10.0, 100.0]` | `0.2` | LOI 极限氧指数 |
| **Flame** | `glow_wire_ignition_temp` | `degC` | `[300.0, 960.0]` | `5.0` | GWIT 灼热丝起燃温度（`extended_max=1100`） |
| **Flame** | `glow_wire_flammability_index` | `degC` | `[300.0, 960.0]` | `5.0` | GWFI 灼热丝可燃指数（`extended_max=1100`） |
| **Processing** | `melt_flow_rate` | `g/10min` | `[0.01, 1000.0]` | `0.005` | **拒收** `cm³/10min`, `cm3/10min`, `ml/10min` |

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
| 原始版面解析块（HTML、LaTeX、二维 `table_grid_json`、历史块） | ✅ `parsed_blocks` | 仅存**活跃最新版次**的压缩文本 + 向量（v2 2048 维 / 冻结 v1 1024 维）+ BM25（`parsed_chunk`） | 原文保真与单元格坐标在 PG；改版/重解析旧块即刻 `DELETE` |
| 抽取物性行（含 `pending_review`/`conflict`/`rejected`/`superseded`/`±`） | ✅ `material_properties` | ❌ 严禁原样入向量库；仅将**放行 `typical`/`nominal` 行**聚合成 `property_card` | 数学区间比较、跨属性 AND 交集与冲突审计必须在 PG 精确完成 |
| 课题实验项目、批次、配方、工艺、观测与失败模式（`sql/003` L5） | ✅ 5 张 L5 表 | 仅将脱敏合成的 `LAB_EXPERIMENT` 摘要块按 `project:<code>` 入队同步 | 配方守恒、帕累托分析、DoE 与父子血缘必须靠关系约束保障 |
| 标准牌号、审批别名、变体/对照关系 | ✅ `material_grades` / `entity_aliases` / `entity_relations` | 仅同步 `canonical_grade` 与 `exact_tokens` | 实体消歧与唯一约束由 PG 管理 |
| 同步发件箱、审核队列、评测批次与逐题轨迹 | ✅ `milvus_sync_outbox` / `review_queue` / `eval_*` | ❌ 不存 | 纯关系型工作流与审计日志 |
| 稠密语义向量、中英 BM25、whitespace 精确词元稀疏向量 | ❌ 不存（`pg_local_fallback` 时才建临时表） | ✅ `polymer_knowledge_chunks*` | 亚秒级混合召回由 Milvus 原生承担（v2: 2048 维；冻结 v1: 1024 维） |

---

## 5. PostgreSQL 16 全表字典与真实样例数据（`sql/001..011`）

迁移脚本由 `polymer-kb db migrate`（`python -m polymer_kb.db.migrate`）按文件名顺序幂等执行（`009`–`011` **严禁**对冻结 `polymer_kb (v1)` 库执行）：

| 迁移脚本 | 主要变更内容 |
| :--- | :--- |
| [`sql/001_init_schema.sql`](sql/001_init_schema.sql) | 核心 10 张业务表（138 字段）+ 逻辑视图 `v_searchable_properties`（50 列） |
| [`sql/002_expand_polymer_families.sql`](sql/002_expand_polymer_families.sql) | 早期将 `polymer_family` CHECK 扩为 17 族 |
| [`sql/003_project_experiment_schema.sql`](sql/003_project_experiment_schema.sql) | `scope_tag` 扩为 `VARCHAR(64)`、`doc_type` 扩为 5 类、新建 L5 实验 5 表（50 字段） |
| [`sql/004_support_plus_minus_values.sql`](sql/004_support_plus_minus_values.sql) | `value_relation` 新增 `plus_minus` 安全闭区间（`PAPER` 专用，令 `stress100` 活跃 `auto_approved` 从 `22.3% → 54.7%`） |
| [`sql/005_pg_trgm_and_search_indexes.sql`](sql/005_pg_trgm_and_search_indexes.sql) | 安装 `pg_trgm` 扩展与模糊/检索加速索引 |
| [`sql/006_answer_feedback.sql`](sql/006_answer_feedback.sql) | 新增作用域隔离的问答反馈记录表 |
| [`sql/007_expand_commercial_ontology.sql`](sql/007_expand_commercial_ontology.sql) | 将 `polymer_family` CHECK 由 17 族扩充为 **34 个标准高分子家族** |
| [`sql/008_document_upload_jobs.sql`](sql/008_document_upload_jobs.sql) | 新增多 Worker 持久化 PDF 上传作业队列账本 |
| [`sql/009_condition_and_tenant_hardening.sql`](sql/009_condition_and_tenant_hardening.sql) | 新增 `condition_load_kg` / `condition_direction` 条件列与 `entity_aliases.scope_tag` 多租户隔离（视图双库兼容） |
| [`sql/010_commercial_property_expansion.sql`](sql/010_commercial_property_expansion.sql) | 配套 **33 项标准物性词表**，放宽 `chk_mp_condition_direction` 支持 **5 项测试方向**（`MD`/`TD`/`ISO`/`IN_PLANE`/`THROUGH_PLANE`） |
| [`sql/011_corpus_generations.sql`](sql/011_corpus_generations.sql) | 新增 O(1) 语料演进代次表 **`corpus_generations`** 及 **24 个 PG16 语句级触发器**（按 `ORDER BY scope_tag` 防死锁），使语料版本探测从 `52.09 ms` 降至 **`0.079 ms`（659× 加速）** |

> 以下 `sql/001` 字段字典与样例数据保留自冻结基准库 `polymer_kb`（完整字段定义以 `sql/001..011` 为准）。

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
| `polymer_family` | `VARCHAR(32) NOT NULL` (`CHECK`) | `sql/007` 后 **34 族闭集**（见 §3.1） |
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
| `polymer_family` | `VARCHAR(32) NOT NULL` (`CHECK`) | **34 族闭集**（`sql/007`） |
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
| **主外键与标识（7）** | `prop_id` (`PK`, `mp-{hex32}`), `doc_id` (`FK`), `block_id` (`FK`), `grade_id` (`FK RESTRICT`), `property_category` (`Physical/Mechanical/Thermal/Electrical/Flame/Processing`), `property_name_std` (**33 项词表**), `property_name_raw` |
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
| **`research_projects`** | 11 | `PK project_id`；`UNIQUE project_code`, `scope_tag` (`CHECK LIKE 'project:%'`)；**34 族** `polymer_family`（`sql/007`）；`status ∈ {active, completed, archived}` | 课题元数据、`target_spec_json`（目标物性指标与达标区间）、`constraints_json`（红线/温控/守恒约束）、`notes` |
| **`experiment_runs`** | 13 | `PK run_id`；`UNIQUE(project_id, run_code)`；`parent_run_id` 自引用血缘（`CHECK <> run_id`）；`FK doc_id`, `grade_id`；`overall_status ∈ {passed, partial, failed, aborted, pending_test, completed}` | 单次实验批次主表：执行日期、操作员、`hypothesis_text`、与父批次的 `changed_variables_json` diff |
| **`formulation_components`** | 9 | `PK component_id`；`FK run_id` (`CASCADE`)；`amount_value >= 0`；`amount_unit ∈ {wt%, phr, mol%, vol%, g}`；11 种 `component_role`（`matrix/filler/flame_retardant/toughener/...`） | 配方组分明细：`material_name`、`grade_ref_id`、`lot_no`、`notes` |
| **`process_parameters`** | 9 | `PK param_id`；`FK run_id` (`CASCADE`)；`stage ∈ {drying, compounding, injection, molding, annealing, curing, post_curing, other}` | 工艺参数明细：`param_name_std`、`raw_value_str`、`si_value`、`si_unit`、`raw_json` |
| **`experiment_outcomes`** | 8 | `PK outcome_id`；`FK run_id` (`CASCADE`)；`FK block_id` (`SET NULL`)；`outcome_type ∈ {observation, failure_mode, characterization_note, next_step_note}`；`severity ∈ {info, warning, blocker}` | 观测现象与失败模式：8 类 `failure_category`（`dispersion_poor`/`thermal_degradation`/`blooming_migration`/`process_instability`/`brittle_fracture`/`warpage_shrinkage`/`curing_defect`/`other`）、`summary_text` |

> **零依赖 7-Sheet `.xlsx` 实验模板**（`src/polymer_kb/experiments/spreadsheet.py`）：`Project_Info`、`Target_Spec`、`Runs`、`Formulation`、`Process_Params`、`Test_Results`、`Outcomes_Notes`。支持 `.xlsx` / `.json` / CSV 目录幂等校验与入库，内置 Zip-Bomb（30 MiB 解压上限 / 200 成员）、路径穿越与 UTF-8/UTF-16 DTD/ENTITY 防护。  
> **基础设施辅助表**：`schema_migrations`（迁移幂等账本）、`pg_fallback_chunks`（仅 `RETRIEVAL_BACKEND=pg_local_fallback` 创建）。

---

## 6. Milvus 2.5.4 Schema、索引参数与双轨真实样例（v2 2048 维 vs 冻结 v1 1024 维）

| 代际 / 集合别名 | Dense 向量模型与维度 | Rerank 模型 | 稀疏与融合策略 | 状态 |
| :--- | :--- | :--- | :--- | :--- |
| **`v2` / `commercial_v2`**（`polymer_knowledge_chunks_commercial_v2` / `polymer_stress100_active`） | **`qwen3.7-text-embedding`（2048 维）** | **`qwen3.7-text-rerank`** | 双列中英 BM25（`chinese` + `english`）+ `exact_tokens` + `is_noise` 标量过滤 + **DBSF + Max-Dominant** 融合 | ✅ **v1.0 生产主线** |
| **冻结 `v1`**（`polymer_knowledge_chunks`） | `text-embedding-v3`（1024 维） | `gte-rerank-v2` | 单列中文 BM25 + `exact_tokens` + RRF(`k=60`) | 🔒 只读历史基线 |

以下保留 `v1` 基准 21 字段结构（`v2` 扩展 `dense_vector` 至 **2048 维**并增设英文 BM25、`is_noise` / `chunk_lang` 标量），均启用 `consistency_level="Strong"`，定义见 [`src/polymer_kb/sync/milvus_store.py`](src/polymer_kb/sync/milvus_store.py)。

### 6.1 核心字段与索引配置（以 21 字段基线为纲）

| # | 字段名 | 类型 | 维度 / 字节 | 索引 / 分词器 | 说明 |
| :-: | :--- | :--- | :---: | :--- | :--- |
| 1 | `chunk_id` | `VARCHAR (PK)` | 110 B | 主键 (`auto_id=False`) | Track 1 等于 `block_id`；Track 2 为 `card_{grade_id}_{doc_id}` |
| 2 | `dense_vector` | `FLOAT_VECTOR` | **v2: 2048 维** / 冻结 v1: 1024 维 | `HNSW` (`COSINE`, `M=16`, `efConstruction=200`) | **v2 使用 `qwen3.7-text-embedding`（2048 维）**；冻结 v1 保留 `text-embedding-v3`（1024 维） |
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
| 15 | `polymer_family` | `VARCHAR` | 32 B | 标量过滤 | **34 族闭集**（共用 `POLYMER_FAMILIES`） |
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

## 7. 切块策略深度拆解、商采 TDS 适配与 MinerU 文本清洗

### 7.1 四种主流切块流派对比

| 切块流派 | 核心做法 | 高分子 TDS / 论文表现 | 本项目选择 |
| :--- | :--- | :--- | :--- |
| **固定长度滑窗** | 按字数（800 字 / 120 重叠）机械切分 | 腰斩物性表、表头与数值分离、丢脚注 | 仅用于 `E0` 消融基线 |
| **递归字符切块** | 按 `\n\n → \n → 。→ 空格` 递归 | 破坏多栏排版、合并单元格与跨页表格 | ❌ 未采用 |
| **传统父子切块** | 小块建向量，召回后返大段父块 | 无法解决表格条件绑定与跨属性筛选 | 升级为 **结构化逻辑父子 + 双轨映射** |
| **多模态结构感知切块** | MinerU v4 按视觉语义输出段落、标题、整表、公式、脚注 | **整表原子成块、继承章节栈、绑定页内脚注、滤除页眉页脚** | ✅ **生产态核心方案** |

### 7.2 三层协同切块、商采多版式 TDS 适配与 MinerU 文本卫生规范化

1. **原子结构块（`block_builder.py`）**：每自然段 / 整张表（含安全合并跨页续表）/ 独立公式 / 标题天然成块；稳定 `block_id` 保证局部重解析不影响其他块；`table_grid_json` 完整保存行列坐标与 `footnote_map`。
2. **结构化逻辑父子**：Mode A 从子事实经 `allowed_block_ids` 精确回捞原表父块；Mode B 通过 `property_card` 聚合父卡大幅提升查表召回（`E4a - E3` Block Recall@5 **+14.29%**）；`EvidenceDrawer` 借助 `reading_order_idx` 联动同页紧邻公式块（`adjacent_blocks`）。
3. **商采多版式 TDS 适配（[`src/polymer_kb/ingestion/tds_layout_adapters.py`](src/polymer_kb/ingestion/tds_layout_adapters.py)）**：严格门控于 `doc_type == "TDS"`（对论文零副作用），在不改动 `content_html`（保 `block_id` 稳定）前提下增强 `table_grid_json`，涵盖：**`dry/cond.` 双态斜杠拆解**、**行内条件上下文与 `MixRatio`/`Cure:` 跨表绑定**、以及**纯文本 KV 表格虚拟网格提取**（`extract_tds_plaintext_kv_tables`）。
4. **双阶段边界保护截断与确定性清洗（`domain/text_clean.py`）**：入库 Milvus 按 UTF-8 字节边界与空格词元边界截断；送入 Rerank 按语义边界与独立预算保护；针对 PDF 私有区（PUA）连字（`\ue103→fi`、`\ue104→fl`、`\ue09d→ft`、`\uf02a→*` 与 `\ufb00..\ufb06`）、裸露 `<sup>`/`<sub>` 标签与 LaTeX 外部 `\*` 进行规范化清洗。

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

## 9. 检索、跨语种 4 合 1 召回、DBSF + Max-Dominant 融合、精排与数值推演

### 9.1 四模式精准路由决策流（v1.0 基线）

```mermaid
flowchart LR
    Q["用户提问 (或附带 project_code)"] --> IsModeD{"Mode D 课题入口\n/projects/{code}/advise*"}
    IsModeD -- "是" --> D["Mode D: L5 实验快照 + 帕累托/DoE\n+ Gap+Redline 双语公开文献桥接\n+ 零 LLM 硬护栏"]
    IsModeD -- "否" --> Trigger{"命中结构化触发信号?\n比较符 / 数值+单位 / UL94 / 筛选意图"}
    Trigger -- "否" --> B["Mode B: 跨语种 DBSF + Max-Dominant\n+ qwen3.7-text-rerank + 异构核验"]
    Trigger -- "是" --> Prefix["前缀隔离\nextract_structured_filter_prefix\n+ 跨子句语义条件绑定"]
    Prefix --> Fam{"未收录 34 族树脂\n且无已收录族/牌号?"}
    Fam -- "是" --> Unsup["拒答 unsupported_polymer_family\n(0 次向量检索, 0 次 LLM)"]
    Fam -- "否" --> Parse["确定性解析 + qwen-plus 回退解析\n+ 同义词合并与谓词去重"]
    Parse -- "失败" --> Refusal["拒答 structured_parse_failed\n(禁回落 Mode B)"]
    Parse -- "成功" --> Mech{"同时含机理意图?"}
    Mech -- "否" --> A["Mode A: PG 硬门控查表/筛选\n+ 拒答时挂接 taxonomy 类比建议"]
    Mech -- "是" --> C["Mode C: 并行双轨执行\nPG 硬门控 ∥ 跨语种机理子查询检索\n(include_property_cards=False)"]
```

- **未收录树脂短路**：`_UNSUPPORTED_FAMILY_RE` 拦截 **34 族以外**的树脂（如 `PVC`、`polystyrene`/`PS(?!U)`、`aramid`/`芳纶`、`PEKK`、`PBI`、`PETG`、`PHBV`、`ASA`、`SAN`、`PA610`、`PA6T` 等）；`UL94` 的 `HB` 须严格大写且有边界，防 `Hb-Si@MAH` 误触 Mode A。
- **跨语种 4 合 1 检索 + DBSF / Max-Dominant 融合（`domain/bilingual.py` + `query/retriever.py`）**：受控高分子双语词表 + 独立熔断的 `qwen-flash` 改写器 → Batch Embedding（**v2 为 `qwen3.7-text-embedding` 2048 维**）→ 中英双路并发 Milvus 混合召回（**单层 `DBSF 3σ` + 小通道 RRF** 与跨语种 **`Max-Dominant`** 融合，彻底淘汰双重 RRF 嵌套）→ **`qwen3.7-text-rerank`** 统一精排；并可通过显式 opt-in 启用 `contracts/taxonomy.py` 55 节点助剂弱扩展。
- **强降噪**：入库侧 `is_noise` 标量前置过滤与在线 `is_literature_noise_hit` 双保险，在 `PAPER` 非表格 `parsed_chunk` 上滤除参考文献、期刊前置信息、独立图题以及英文/Unicode 作者行。

### 9.2 举例推演 1（Mode B）：召回了 A/B/C/D，怎么 RRF 融合、怎么 Rerank、为什么取 A？

**提问**：`"二乙基次磷酸铝（ADP）在环氧树脂中加 CTAB 和 SDBS 表面活性剂后，形貌与阻燃机理有什么变化？"`

1. **前置安全过滤**：`is_searchable == true and scope_tag == "public" and chunk_kind in ["parsed_chunk", "property_card"]`。
2. **三路并行召回（每路 `recall_k = 20`）**：`dense`（v2: 2048 维 / 冻结 v1: 1024 维 COSINE）+ `sparse_bm25`（`chinese`，v2 另含 `english`）+ `sparse_exact`（`whitespace`，精确词元 `"ADP CTAB SDBS"`）。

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

## 10. 前端迁移动态与历史 V3 门户说明（Headless 演进）

> [!NOTE]
> **frontend 迁移已完成（M0 闭环）**：交互式 Web 门户已 100% 迁移至独立上层工作台仓库 **`polymer-studio`**（`apps/portal`）。`polymer-kb` 仓内保留的 `web/`（React 19 + Vite 6 + TypeScript 5.7）与内联回退控制台 `src/polymer_kb/api/ui.py` 将在 **M1 Headless 纯粹 RAG 模式** 中移除，本仓此后专注 PostgreSQL + Milvus + REST + MCP 底座能力。

仓内现存兼容门户仍保留以下特性（新开发请在 `polymer-studio` 中进行）：

- **4 大门户页面**：
  - **`/`（问答工作台 `QaStudioPage`）**：接入 `/api/v1/answer/stream` 真 Token 逐字流式（Mode A/C 物性秒出、可折叠原文直摘、琥珀「待核验」→「已通过 / 已自动纠偏 N 处 / 回退 / 快速」安全徽章）；紧凑有序角标 `[1][2]`（绿门控 / 紫文献 / 琥珀未核验）与底部参考文献 `ol.ref-list`；Mode D 双源看板（授权课题下拉、模板下载、拖拽上传预检入库、DoE 推荐、克隆微调编辑器、周报暂存/人工确认）与第 3 页签「人工审核工作台」（回退 UI 及完整工作流接口）。
  - **`/explorer`（物性探索器 `ExplorerPage`）**：合并统一可排序对比表、干湿态快捷过滤、6 组 33 物性 `<optgroup>`、2×5 测试条件矩阵、按 `prop_id` 保守去重与 8 维容差多条件桶差异高亮。
  - **`/catalog`（数据目录 `CatalogPage`）**：34 族活跃置顶、商业 TDS vs 论文试样真后端全局分页（`has_manufacturer`）、版次历史审计弹窗（`RevisionModal`）。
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
├── README.md                              # 本文档（Polymer-KB v1.0 完整技术手册）
├── Dockerfile                             # 多阶段容器构建（非 root UID/GID 10001 + /healthz）
├── .dockerignore                          # 构建上下文忽略规则
├── docker-compose.yml                     # 4 容器基础栈（PG 16 + Milvus 2.5.4 + MinIO + etcd）
├── docker-compose.gateway.yml             # 统一网关叠加编排文件
├── pyproject.toml                         # 依赖、polymer-kb 脚本入口与 ruff / pytest 配置
├── .env.example                           # 环境变量模板（含 GATEWAY_* / MINERU_* / REDIS_*）
├── deploy/
│   ├── Caddyfile                          # 流式无缓冲 Caddy 反代模板（flush_interval -1）
│   └── nginx.conf                         # 流式无缓冲 Nginx 反代模板（proxy_buffering off）
├── docs/
│   ├── PRD.md                             # 产品与架构规格书（v2.5）
│   ├── README_PLAIN.md                    # 零基础大白话完整版
│   ├── USAGE_GUIDE.md                     # FastAPI & FastMCP 实战手册
│   ├── GATEWAY_GUIDE.md                   # 单端口网关交付与接入指南
│   ├── EVAL_V2_PRODUCTION_REPORT.md       # 156 题严格冷启动评估报告（commercial_v2）
│   ├── LOAD_BENCHMARK_REPORT.md           # 双轨真实 PG+Milvus+2-Worker 压测报告
│   ├── OPTIMIZATION_CHANGELOG.md          # Wave 1 → v1.0 演进总账与验收记录
│   ├── TEST_AND_OPTIMIZATION_REPORT.md    # 100 篇论文三轮压测与消融报告
│   ├── QUERY_MODES_EXPLAINED.md           # Mode A/B/C 路由机制详解
│   ├── W9_07_V1_VS_V2_BENCHMARK.md        # V1 vs V2 36 题实测 A/B 报告
│   ├── W13_ONTOLOGY_COVERAGE_AND_BLIND_REVIEW_GUIDE.md # 商业本体覆盖与盲评指南
│   ├── W14C_MULTIWORKER_REDIS_BENCHMARK.md # 2-Worker + Redis 7 共享限流压测报告
│   ├── ENTERPRISE_OPS_AND_COMPLIANCE_RUNBOOK.md # 企业运维与合规手册
│   ├── GPU_PRIVATE_DEPLOYMENT_ROADMAP.md  # GPU 私有化部署路线图
│   ├── PROJECT_EXPERIMENT_DATA_PLAN.md    # Wave 6 L5 实验数据设计文档
│   ├── WAVE_7E_SPEED_AND_STREAMING_PLAN.md # Wave 7E 极速与真流式设计文档
│   └── architecture/                      # 架构全景概览
├── sql/
│   ├── 001_init_schema.sql                # L1–L4 核心 10 表 + 逻辑视图 v_searchable_properties
│   ├── 002_expand_polymer_families.sql    # 早期 17 族 CHECK 扩展
│   ├── 003_project_experiment_schema.sql  # scope_tag 64B + 5 类 doc_type + L5 实验 5 表
│   ├── 004_support_plus_minus_values.sql  # PAPER 专用 plus_minus 安全闭区间
│   ├── 005_pg_trgm_and_search_indexes.sql # pg_trgm 扩展与检索加速索引
│   ├── 006_answer_feedback.sql            # 作用域隔离问答反馈表
│   ├── 007_expand_commercial_ontology.sql # polymer_family 扩充为 34 族闭集
│   ├── 008_document_upload_jobs.sql       # 多 Worker 持久化 PDF 上传作业表
│   ├── 009_condition_and_tenant_hardening.sql # condition_load_kg/direction 与租户别名隔离
│   ├── 010_commercial_property_expansion.sql  # 33 项标准物性与 5 项测试方向
│   └── 011_corpus_generations.sql         # O(1) corpus_generations + 24 个语句级触发器
├── scripts/                               # 运维、重建与基准压测脚本
│   ├── rebuild_v2_index.py                # qwen3.7 2048 维 V2 蓝绿重建与别名切换
│   ├── bench_real_pg_milvus_load.py       # 双轨真实 PG+Milvus+2-Worker 压测脚本
│   ├── bench_v1_vs_v2_retrieval.py        # V1 vs V2 36 题 A/B 基准脚本
│   ├── bench_multiworker_redis.py         # 2-Worker + Redis 7 共享限流基准
│   ├── calibrate_qwen37_rerank.py         # qwen3.7-text-rerank 阈值实测标定
│   ├── ingest_commercial_tds_batch.py     # 商业 TDS 产品化批入库 CLI
│   ├── enrich_figure_summaries.py         # 离线 VLM 图表摘要补盲
│   ├── eval_w13_ontology.py               # 商业本体覆盖回归校验
│   ├── backup_pg_milvus.ps1               # Windows D 盘安全备份与 SHA-256 清单
│   └── backup_pg_milvus.sh                # Linux POSIX 安全备份与可选 GPG 加密
├── src/polymer_kb/                        # 主系统源码（物理隔离：0 import awr）
│   ├── cli.py                             # 统一全生命周期 polymer-kb CLI
│   ├── config.py                          # Pydantic Settings（含 GATEWAY_* 配置）
│   ├── runtime.py                         # 统一运行时容器与密钥脱敏
│   ├── contracts/                         # v1.0 零外部依赖契约边界
│   │   ├── scope.py                       # project_code / scope_tag 标准化校验
│   │   ├── authority.py                   # 6 级证据权威分级（AUTHORITY_TIER_RANK）
│   │   ├── egress.py                      # 三态私域零外泄策略（block/allowlist/dev_allow）
│   │   └── taxonomy.py                    # 55 节点加性助剂/改性 3 层 DAG 本体
│   ├── domain/                            # 纯领域规则（零外部 IO）
│   │   ├── families.py                    # 34 族闭集与 infer_polymer_family
│   │   ├── properties.py                  # 33 项商采+科研标准物性词表、单位换算与物理边界
│   │   ├── intervals.py                   # 区间解析、plus_minus / 拒收规则与 ε 相交
│   │   ├── conditions.py                  # NULL 三分支等价与 8 维容差比对
│   │   ├── standards.py                   # ISO/ASTM/UL/GB 标准族与试样码归一
│   │   ├── identity.py                    # 稳定 block_id 与同源 extract_exact_tokens
│   │   ├── bilingual.py                   # 高分子双语受控词表 + 独立熔断改写/规划器
│   │   └── text_clean.py                  # MinerU 文本规范化（PUA/sup/sub/\*）
│   ├── db/{connection.py,migrate.py,trgm_search.py} # LIFO 连接池、幂等迁移与 pg_trgm 检索
│   ├── clients/{dashscope.py,mineru.py}   # DashScope（32/64 信号量、Keep-Alive）与 MinerU v4（SSRF 防护）
│   ├── ingestion/                         # 解析、tds_layout_adapters.py、校验、冲突闭环、审核 CLI
│   ├── sync/                              # 双轨属性卡、Milvus 2.5.4 (V1/V2)、pg_fallback、worker、reconcile
│   ├── query/                             # models/sql_builder/pg_gate/router/multiturn/reranker/retriever/answerer
│   ├── experiments/                       # Mode D: models, spreadsheet, importer, analytics, doe, advisor, clone_and_draft
│   ├── api/                               # app, auth, lifecycle, middleware, schemas, service, streaming, workflows, wave6d, openai_compat
│   └── mcp/server.py                      # FastMCP 4 个原子工具（create_mcp_http_app 强制共享鉴权）
├── web/                                   # [已迁至 polymer-studio，M1 将移除] 历史 React 19 V3 门户
├── eval/                                  # 评测框架（blind_eval, stress100, eval_v2_suite 等）
├── data/eval/                             # 受版本控制锁文件与盲测归档（PDF/缓存/traces 均 gitignore）
└── tests/                                 # 3,358 passed, 2 skipped 自动化回归测试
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

# 3. 安装 Python 3.12 依赖并执行 sql/001..011 幂等迁移（009..011 严禁运行于冻结 v1 库）
python -m venv .venv
.\.venv\Scripts\pip.exe install -e ".[dev]"
.\.venv\Scripts\polymer-kb.exe db migrate --db-name polymer_kb_commercial_v2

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
| `GET /api/v1/catalog/overview` | 目录总览 | **34 族**分布、**33 项物性**词表与网关能力声明 |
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

## 13. v1.0 冷启动评测、双轨真实压测与历史演进摘要

### 13.1 v1.0 156 题严格冷启动评估（`commercial_v2` · [`docs/EVAL_V2_PRODUCTION_REPORT.md`](docs/EVAL_V2_PRODUCTION_REPORT.md)）

启用 `--isolate-profile-cache`，各 Profile 独立临时缓存目录，只读直连 `polymer_kb_commercial_v2` + `polymer_knowledge_chunks_commercial_v2`（`qwen3.7-text-embedding` 2048 维 + `qwen3.7-text-rerank`）：

| Profile | 总体通过率 | 路由准确率 | Doc Hit@5 | 引用核验 | 注入防御 | Near-Miss | Mode D | P50 / P95 | 单题估算成本 | 缓存命中率 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`full_verified`**（主档） | **`93.0% (145/156)`** | **`98.7%`** | **`100.0%`** | **`100.0%`** | **`100.0%`** | **`87.5%`** | **`90.0%`** | **`11.8 s / 30.4 s`** | **`¥0.00775`** | `3.3%`（同档复用） |
| `fast_no_verify` | `93.0% (145/156)` | `98.7%` | `100.0%` | `100.0%` | `100.0%` | `87.5%` | `90.0%` | `10.7 s / 31.5 s` | `¥0.00624` | `2.6%`（同档复用） |
| `retrieval_only`（非端到端参考） | `93.0% (145/156)` | `98.7%` | `100.0%` | N/A | `100.0%` | `87.5%` | `100.0%` | `1.9 s / 4.4 s` | `¥0.00339` | `0.5%`（同档复用） |

> 相比早期 `stress100` 基线（`84.6%`），`full_verified` 总体通过率提升 **`+8.3 pp`**、Mode D 提升 **`+40.0 pp`**、Doc Hit@5 提升 **`+7.1 pp`**。

### 13.2 双轨真实 PG + Milvus + 2-Worker 压测（[`docs/LOAD_BENCHMARK_REPORT.md`](docs/LOAD_BENCHMARK_REPORT.md)）

已淘汰早期 `544.89 ms` 进程内 Mock ASGI 压测，改用双轨真实链路验证：

- **Track 1（真实 PG16 只读 + 真实 Milvus + 真实 2-Worker Uvicorn 多进程，`c=4/8/16/32`，外网 DashScope 使用预计算 2048 维向量 + `20 ms` 抖动 stub，`redis_mode="disabled_local"`）**：
  - **`160/160` HTTP `200`**（0 错误）、峰值吞吐 **`46.53 req/s`**（`c=16`）；
  - `corpus_generations` `EXPLAIN ANALYZE` 执行 **`0.118 ms`**；
  - `pg_stat_activity` 峰值 total/active **`14/4`**；
  - 压测后双 PID `/metrics` 检查 `polymer_kb_llm_active_slots=0`（槽位全部归零）。
- **Track 2（真实 DashScope API 分档独立空缓存真冷启动，`c=1/2`）**：
  - **`12/12` 成功、`0%` 失败**（44 次 Live 调用、0 缓存命中），P50 **`4.28 s`** / P95 **`9.81 s`**，全部熔断器状态 **`closed`**。

### 13.3 三库 PG↔Milvus 双轨零差异对账

| 数据库 / 集合角色 | `parsed_chunk` | `property_card` | 对账差异 (`total_diff`) |
| :--- | :---: | :---: | :---: |
| 冻结 **`polymer_kb (v1)`**（只读基线） | **`1,055`** | **`22`** | **`0`** |
| **`stress100`**（104 篇学术论文压测） | **`20,387`** | **`253`** | **`0`** |
| **`commercial_v2`**（v1.0 商采 + 学术主库） | **`22,737`** | **`421`** | **`0`** |

### 13.4 历史冻结盲测基线（E0–E4b · [`data/eval/eval_report_v1_official.md`](data/eval/eval_report_v1_official.md)）

作为架构演进的历史消融基线保留（批次 `s502o-20261215T131415Z`，12 份冻结 PDF，40 题盲测 × 7 组 = 280 条轨迹，`n = 28` 检索/硬门控题，`Review-Gated Coverage = 28/30 = 93.3%`）：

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

### 13.5 演进里程碑摘要（完整记录见 [`docs/OPTIMIZATION_CHANGELOG.md`](docs/OPTIMIZATION_CHANGELOG.md)）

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
| **Wave 8.5 (`W8-05..07`)** | MinerU 存储文本规范化（PUA/`<sup>`/`<sub>`/`\*`）、Unicode 作者行降噪、`adjacent_blocks` 邻近公式联动、前端 `\tag{N}` 与安全 `sup/sub` 渲染 | `stress100` 漏网作者行 `17→0`、冻结 `v1` 脚注绑定 `5/5` |
| **Wave 9–19** | `qwen3.7` 2048 维 + 双列中英 BM25 + DBSF/Max-Dominant、`sql/005..010`（`pg_trgm`、反馈、34 族、上传队列、租户加固、33 物性 + 5 方向）、`tds_layout_adapters.py`、OIDC PKCE、Helm/CI/CD | `W9-07` Doc Hit@5 `100%`；`commercial_v2` 洁净重建；科学硬门禁补齐 |
| **v1.0 封版（Stage A–C）** | `sql/011` `corpus_generations`（24 触发器）、零依赖 `contracts/`（`scope`/`authority`/`egress`/55 节点 `taxonomy`）、并发信号量（32/64）与独立线程池、`create_mcp_http_app()` 共享鉴权、双轨真压测与 156 题冷启动评估 | **`3,358 passed, 2 skipped`** · 156 题 **`93.0%`** · Track 1 **`46.53 req/s` (`160/160`)** · 三库 `total_diff=0` |

---

## 14. 测试验收、合规红线与 AWR 物理隔离

```powershell
cd D:\codeSpace\BigModel\polymer-kb
$env:OPENBLAS_NUM_THREADS='1'; $env:OMP_NUM_THREADS='1'; $env:MKL_NUM_THREADS='1'

# 1. Python 静态检查与全量回归（v1.0 基线：3,358 passed, 2 skipped, ruff 0 告警）
.\.venv\Scripts\python.exe -m ruff check src tests eval
.\.venv\Scripts\python.exe -m pytest -q

# 2. 冻结语料校验与三库双轨 0 差异对账（期望 total_diff = 0）
.\.venv\Scripts\python.exe -m eval.corpus_freeze --verify-only
.\.venv\Scripts\polymer-kb.exe sync reconcile --profile v1 --check --json
```

- **AWR 物理隔离**：`src/polymer_kb/` 与 `eval/` 经 AST 与子进程验证 **0 处 `import awr`**，主系统完全独立运行。
- **冻结 `v1` 写保护**：默认 `exp-import`、Web 上传导入及克隆/周报写入遇到冻结 `v1` 库直接拦截返回 **`409 FROZEN_V1_WRITE_BLOCKED`**（仅 `admin` 显式放行）。
- **盲测与 Schema 红线**：绝不改动 `sql/001..004` 与冻结 `data/eval/*`；`sql/009..011` **严禁**对冻结 `polymer_kb (v1)` 库执行；`eval/blind_eval.py --official` 拒绝覆写已归档官方报告。
- **安全与版权红线**：`.gitignore` 屏蔽 `.env`、`volumes/`、`data/raw_pdfs/`、`data/parsed_cache/`、`data/llm_cache/`、`data/eval/eval_traces/` 与 `*.pdf`；生产默认禁用低保真 `pypdf` 回退，私域外发受 `contracts/egress.py` 三态策略保护。
