# polymer-kb — 高分子材料 TDS 与科学文献多模态混合知识库

面向高分子材料物性表（TDS）与中英文科学文献的本地可验证知识库引擎。基于 **PostgreSQL 16（L1–L4 事实真源）+ Milvus 2.5.4（L5 三路混合索引）+ MinerU v4（多模态版面解析）+ 阿里云百炼 DashScope（确定性缓存）+ FastAPI / FastMCP** 构建，核心目标是在工程选材与机理检索中实现：**跨属性精确筛选、硬门控 0 误放、单元格级原文溯源、以及无答案安全拒答**。

> 本文档为完整技术手册：不仅涵盖安装与接口使用，还逐表给出了 **PostgreSQL 11 张表 + 1 逻辑视图** 与 **Milvus 21 个字段** 的职责和真实样例数据，并深度拆解了**切块策略（结构感知 + 逻辑父子双轨）**、**向量存储与 Outbox 同步**、**三路召回 + RRF + Top-K + Rerank 的完整数值推演示例**。

---

## 目录

1. [项目解决的核心痛点](#1-项目解决的核心痛点)
2. [整体架构与端到端数据流](#2-整体架构与端到端数据流)
3. [材料分类、实体定义与 17 项物性标准体系](#3-材料分类实体定义与-17-项物性标准体系)
4. [双库分工：哪些存关系库，哪些存向量库](#4-双库分工哪些存关系库哪些存向量库)
5. [PostgreSQL 16 全表字典与真实样例数据（11 表 + 1 视图）](#5-postgresql-16-全表字典与真实样例数据11-表--1-视图)
6. [Milvus 2.5.4 Schema、索引参数与双轨真实样例](#6-milvus-254-schema索引参数与双轨真实样例)
7. [切块策略深度拆解：递归？父子？还是结构感知？](#7-切块策略深度拆解递归父子还是结构感知)
8. [从 PDF 到向量库：解析、校验、冲突闭环与 Outbox 同步全流程](#8-从-pdf-到向量库解析校验冲突闭环与-outbox-同步全流程)
9. [检索、召回、RRF 融合、Top-K 与 Rerank 全流程（含完整举例推演）](#9-检索召回rrf-融合top-k-与-rerank-全流程含完整举例推演)
10. [仓库目录结构](#10-仓库目录结构)
11. [安装部署与完整使用手册（CLI / FastAPI / FastMCP）](#11-安装部署与完整使用手册cli--fastapi--fastmcp)
12. [单次正式盲测结果（E0–E4b 七组单变量消融）](#12-单次正式盲测结果e0e4b-七组单变量消融)
13. [测试验收、合规红线与 AWR 物理隔离](#13-测试验收合规红线与-awr-物理隔离)

---

## 1. 项目解决的核心痛点

传统“PyPDF 固定切块 + 向量 Top-K + LLM 总结”的 RAG 在高分子材料领域有 5 个致命失效点：

| 传统 RAG 痛点 | polymer-kb 的工程解法 |
| :--- | :--- |
| **数值/区间与跨属性筛选失真**：向量相似度看不懂“拉伸强度 ≥ 190 MPa 且 HDT > 240 °C”，经常把 `180 MPa` 对照牌号误召回并放进答案 | **Mode A 硬门控**：数值筛选强制走 PostgreSQL 参数化 SQL，默认在同文档 `(grade_id, doc_id)` 内求跨属性交集，`E4b` 盲测硬门控误放 **0 条** |
| **牌号串号与前缀误匹配**：常规分词会把 `70G33` 和 `70G33L`、`Makrolon 2405` 和 `2405 NC010` 混在一起 | **同源精确词元 + 防吞并收敛**：入库与查询共用 `extract_exact_tokens` + Milvus `whitespace` 精确通道；对照牌号和未登记颜色后缀严格保持独立 `grade_id` |
| **测试条件张冠李戴**：干态 195 MPa 和湿态 135 MPa、HDT 1.8 MPa 和 0.45 MPa、UL94 0.8 mm 和 3.0 mm 混为一谈 | **全条件字段 + 多桶强制告警**：每条事实显式存标准/试样/干湿态/温湿度/载荷/厚度/频率；命中 ≥ 2 个不等价条件桶强制置 `multi_condition_bucket_warning=true` 分桶呈现 |
| **表格打碎与脚注丢失**：固定字数切块腰斩表格，或 Rerank 截断丢掉表头与底部条件脚注 | **多模态结构感知切块 + 保护截断**：L2 完整保留二维 `table_grid_json` 与 `linked_footnote_text`；Rerank 强制按 `Header(400) / Body(2300) / Footnote(500)` 独立预算拼接 |
| **未审核/冲突数据污染答案**：`±` 误差行、无表头表格、跨源矛盾数字被直接当成权威事实输出 | **安全转复核（Safe Deferral）+ 专家双防线**：异常/冲突行落入 `pending_review`/`conflict`，`v_searchable_properties` 与 `property_card` 严禁放行；Mode B 原表块强制标记 `raw_table_context`（`can_promote_numbers_as_verified_fact=false`） |

---

## 2. 整体架构与端到端数据流

系统采用 **L1–L5 五层混合数据底座**：PostgreSQL 16 是唯一事实真源（Source of Truth），Milvus 2.5.4 是事务 Outbox 异步驱动的派生检索索引。

```mermaid
flowchart TB
    subgraph Ingest["离线/准实时入库管道（Stage 2）"]
        PDF["PDF 原始文档<br/>(TDS / PAPER / PATENT)"]
        MinerU["MinerU v4 多模态解析<br/>(data/parsed_cache 永久缓存)"]
        L2Build["结构感知语义切块 + 二维表网格<br/>+ 页内脚注绑定 + 安全续表合并"]
        Extract["结构化抽取 (qwen-plus, temp=0)<br/>+ 牌号收敛 + 确定性校验器"]
        Conflict["冲突检测 (跳过双空区间)<br/>+ 专家双防线 + review_queue"]
    end

    subgraph PG["PostgreSQL 16 — L1–L4 事实真源"]
        L1["L1: raw_documents<br/>(文档版次/哈希/状态/scope_tag)"]
        L2["L2: parsed_blocks<br/>(稳定 block_id / 表网格 / 脚注 / bbox)"]
        L3["L3: material_properties<br/>(SI 区间 / 全条件 / 审核状态)<br/>+ CHECK 约束 + VIEW v_searchable_properties"]
        L4["L4: material_grades / entity_aliases<br/>/ entity_relations / review_queue / eval_*"]
        Outbox["milvus_sync_outbox<br/>(同事务 ready_for_index 原子入队)"]
    end

    subgraph Sync["分轨串行同步与对账（Stage 3）"]
        Worker["MilvusSyncWorker<br/>(FOR UPDATE SKIP LOCKED<br/>按 chunk_id 串行折叠至最大 seq_id)"]
        Embed["DashScope text-embedding-v3<br/>(1024 维, 10 条/批, 本地缓存)"]
        Reconcile["reconcile --check / --repair<br/>(双轨 0 差异对账)"]
    end

    subgraph Milvus["Milvus 2.5.4 — L5 混合索引 (或 pg_local_fallback)"]
        Coll["polymer_knowledge_chunks<br/>Track 1: parsed_chunk (原文语义块)<br/>Track 2: property_card (干净全条件物性卡)<br/>Dense(HNSW) + BM25(chinese) + Exact(whitespace)"]
    end

    subgraph Serve["在线检索与服务层（Stage 3–4）"]
        Router["三模式精准路由<br/>Mode A / Mode B / Mode C"]
        Gate["PG 跨属性 AND 硬门控<br/>(execute_pg_gate)"]
        Hybrid["Milvus 三路召回 (recall_k=20)<br/>+ RRF(k=60) + 保护截断 Rerank (gte-rerank-v2)"]
        API["FastAPI REST (7 端点)<br/>+ FastMCP (4 强类型薄封装工具)"]
    end

    PDF --> MinerU --> L2Build --> L2
    PDF --> L1
    L2Build --> Extract --> Conflict --> L3
    Extract --> L4
    L1 & L2 & L3 --> Outbox
    Outbox --> Worker --> Embed --> Coll
    PG -.-> Reconcile
    Coll -.-> Reconcile

    API --> Router
    Router -- "Mode A / C 结构化轨" --> Gate
    Gate --> L3
    Gate -- "allowed_block_ids 白名单" --> Hybrid
    Router -- "Mode B / C 机理轨" --> Hybrid
    Hybrid --> Coll
    Gate & Hybrid --> API
```

---

## 3. 材料分类、实体定义与 17 项物性标准体系

### 3.1 文档与材料四维分类体系

所有入库文档与牌号都受 PostgreSQL `CHECK` 约束严格校验，不允许随意塞入脏枚举值：

| 分类维度 | 数据库字段 | 允许枚举值 | 工程定义与用途 |
| :--- | :--- | :--- | :--- |
| **文档类型** | `doc_type` | `TDS`、`PAPER`、`PATENT` | 区分工程物性表、学术论文、专利。`PAPER` 模式自动开启 `allow_sample_codes=True` 以保留论文实验配方编号（如 `PA6 + 30 wt.% rAF`、`ADP-NRs/EP`），而 `TDS` 模式执行严格商品牌号校验 |
| **高分子大类** | `polymer_family` | `PA66`、`PC`、`EPOXY`、`MULTI` | 聚焦三大核心工程高分子（聚酰胺 66、聚碳酸酯、环氧树脂）；共混体系、PA6 或跨家族综述归入 `MULTI` |
| **可见域隔离** | `scope_tag` | 默认 `public`（可扩展 `internal`、`lab` 等） | 调用方显式传入 `caller_scope_filter`，全部 SQL 查询、Milvus 过滤、证据溯源、版次审计均按等值隔离，严防内部文档串流 |
| **数据可信等级** | `trust_level` | `expert_verified` > `model_extracted` > `raw_fact` | 原文块恒为 `raw_fact`；模型抽取消歧并通过确定性校验为 `model_extracted`；人工专家审核批准为 `expert_verified` |

### 3.2 材料牌号怎么定义与防吞并收敛？

材料实体不是一个扁平字符串，而是由 **标准牌号 + 基础型号 + 颜色变体 + 别名 + 关系** 构成的规范模型（见 `src/polymer_kb/ingestion/grade_resolver.py`）：

- **`canonical_grade`（唯一标准名）**：如 `Zytel 70G33L`、`Makrolon 2405`、`Araldite LY 556`。
- **`base_grade_code`（基础牌号码）**：如 `70G33L`、`70G30HSL`、`2405`。
- **`color_variant_code`（颜色/变体后缀）**：如 `NC010`、`BK010`。
- **四大牌号防吞并红线**：
  1. **主牌号商标补全**：某 TDS 主牌号是 `Zytel 70G33L`，表中列头只写了 `70G33L` → 自动补全商标收敛为同一 `grade_id`；
  2. **绝不吞并对照牌号**：同张 TDS 表的对照列写了 `70G30HSL` → 必须建独立 `grade_id`（`Zytel 70G30HSL`），绝不并入 `70G33L`；
  3. **绝不私自折叠颜色变体**：未在 `entity_aliases` 审批登记的 `Zytel 70G33L NC010` 保持独立 `grade_id`，仅在 `entity_relations` 写入 `color_variant` 关系；
  4. **绝不前缀截断匹配**：`70G33` 不会匹配 `70G33L`（`resolve_material_entity` 强制全词元集合等值比对）。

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

### 3.4 数值角色、区间数学规则与空值（NULL）语义

- **数值角色 `value_role`**：`typical`（无标单值默认归此）、`nominal`（名义值）、`min`（默认拦截不自动放行）、`max`（默认拦截不自动放行）、`unspecified`（列头矛盾，数据库 `CHECK` 硬禁放行）。默认查询 `typical_or_nominal` 只查 `typical` 与 `nominal`。
- **区间关系 `value_relation`**（`src/polymer_kb/domain/intervals.py`）：
  - 合法可放行：`exact`（`[v, v]`）、`range_closed`（`[a, b]`）、`gt`（`(a, +∞)`）、`gte`（`[a, +∞)`）、`lt`（`(-∞, b)`）、`lte`（`(-∞, b]`）、`approx`（`~v`）、`enum`（UL94）。
  - **显式拒收转复核**：`plus_minus_unsupported`（如 `275 ± 10 MPa` 或论文 `$13.7 \pm 0.5$`，因为 `±` 往往是标准差而非保证区间，双端存 `NULL`）、`bounded_open_unsupported`（如 `(100, 200]`）。
  - **`intervals_intersect` 关键边界**：闭端点按统一容差 $\varepsilon$ 放宽，开端点保持严格不等，因此 `(220, +∞)` 与 `[200, 220]` 不相交（`FALSE`），而 `(220, +∞)` 与 `[220.0001, 220.0001]` 相交（`TRUE`，开区间内侧点不误判冲突）。
- **测试条件 `NULL` 三分支等价规则**（`src/polymer_kb/domain/conditions.py`）：
  1. 两行同条件字段均为 `NULL` → 等价（归同桶）；
  2. 一方为 `NULL`、另一方非 `NULL` → 不等价（拆桶，不混算）；
  3. 双方均非 `NULL` → 在容差内等价（温度 `±2 °C`、湿度 `±5%`、载荷 `±0.05 MPa`、厚度 `±0.05 mm`、频率 `±5%` 相对容差；标准按 `test_standard_family` + `specimen_code` 比对，如 `ISO 527-2/1A` 与 `1B` 不误冲突）。
  4. **查询 `NULL` 语义**：用户显式指定条件（如 `23 °C`）时，**不命中**该列为 `NULL` 的行；用户不指定条件时，若命中 ≥ 2 个不等价桶，触发 `multi_condition_bucket_warning=true` 分桶列出。

---

## 4. 双库分工：哪些存关系库，哪些存向量库

用一张总表一眼看清数据的物理归属：

| 数据内容 | 存 PostgreSQL 16（关系库） | 存 Milvus 2.5.4（向量库） | 原因说明 |
| :--- | :---: | :---: | :--- |
| 文档元数据、PDF SHA-256、版次链（`v1`→`v2`）、解析状态机 | ✅ `raw_documents` | 仅存轻量标量 `doc_id`/`doc_type`/`scope_tag` | 版次切换、幂等防重和事务状态机必须靠关系库 ACID 保证 |
| 原始版面解析块（HTML、LaTeX、二维 `table_grid_json`、全部历史/非活跃解析块） | ✅ `parsed_blocks` | 仅存**活跃最新版次**的压缩文本 + 1024 维向量 + BM25（`parsed_chunk` 轨） | 原文完整保真与单元格坐标校验在 PG；Milvus 只服务线上检索，改版/重解析后旧块即刻删除 |
| 全部抽取物性行（包括 `pending_review`、`conflict`、`rejected`、`superseded`、`±` 拦截行、单元格行列坐标、校验器审计日志） | ✅ `material_properties` | ❌ 严禁原样入向量库；仅将**放行的 `typical`/`nominal` 行**实时聚合成 `property_card` 轨 | 数学区间比较（`>= 190`）、跨属性同文档 AND 交集、冲突审计必须在 PG 精确完成；向量库绝不存脏数据 |
| 标准牌号、已审批别名、颜色变体/对照关系 | ✅ `material_grades` / `entity_aliases` / `entity_relations` | 仅同步 `canonical_grade` 标量与 `exact_tokens` 精确词元 | 实体消歧与唯一约束由 PG 管理 |
| 同步任务发件箱、人工复核队列、评测批次与逐题轨迹 | ✅ `milvus_sync_outbox` / `review_queue` / `eval_runs` / `eval_traces` | ❌ 不存 | 属于工作流队列与审计日志，纯关系型操作 |
| 1024 维语义向量、中文 BM25 稀疏向量、whitespace 精确词元稀疏向量 | ❌ 不存（低配 `pg_local_fallback` 时才建临时回退表） | ✅ `polymer_knowledge_chunks` | 亚秒级三路混合召回 + RRF 融合由 Milvus 2.5.4 原生承担 |

---

## 5. PostgreSQL 16 全表字典与真实样例数据（11 表 + 1 视图）

以下所有样例数据均直接采样自本机实时运行的 `polymer_kb` 数据库（DDL 定义见 [`sql/001_init_schema.sql`](sql/001_init_schema.sql)）。

---

### 5.1 L1：`raw_documents`（文档与版次主表）

- **是干什么的**：记录每一份导入的 PDF 文档的指纹（SHA-256）、版次归属（`revision_group_key` + `doc_revision` + `is_latest_revision`）、文档与材料分类、解析器版本指纹以及同步状态机（`pending → parsed → extracted → ready_for_index / failed`）。同一份 TDS 升级 `v2` 时，`v1` 被标记 `is_latest_revision=FALSE`，仍留在表里用于 `/api/v1/documents/{doc_id}/revisions` 历史审计。
- **全部字段**：`doc_id (PK)`, `sha256 (UNIQUE)`, `revision_group_key`, `doc_revision`, `is_latest_revision`, `doc_type`, `polymer_family`, `manufacturer`, `scope_tag`, `parser_fingerprint`, `parse_status`, `milvus_synced_at`, `source_url`, `file_name`, `created_at`, `updated_at`。
- **真实样例数据（1 条 TDS + 1 条中文论文）**：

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
    "file_name": "004_中国塑料_2026_二乙基次磷酸铝形貌调控及其在阻燃增韧环氧树脂中的应用.pdf"
  }
]
```

---

### 5.2 L2：`parsed_blocks`（多模态版面解析块表）

- **是干什么的**：存储 MinerU v4 解析出的每一个语义块（正文、表格、公式、脚注、标题）。它是**原文溯源真源**：保存了稳定的 `block_id`、页面边界框 `bbox`、章节路径 `section_path`、二维表格网格 `table_grid_json`、绑定脚注 `linked_footnote_text` 以及续表合并审计。`CHECK` 约束强制要求 `block_type='table'` 时 `table_grid_json` 必不为空。
- **全部字段**：`block_id (PK)`, `doc_id (FK)`, `parser_run_id`, `is_active_parse`, `page_no`, `page_span`, `reading_order_idx`, `block_type`, `section_path`, `bbox`, `content_text`, `content_html`, `content_latex`, `table_grid_json`, `linked_footnote_ids`, `linked_footnote_text`, `is_cross_page_merged`, `merge_audit_json`, `content_hash`, `created_at`。
- **真实样例数据（Zytel 70G33L 第 1 页力学表块）**：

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
  "content_hash": "fba971c3d384c769..."
}
```

---

### 5.3 L4：`material_grades`（材料标准牌号主表）

- **是干什么的**：全局材料牌号目录。每个独立牌号或未登记颜色变体都拥有唯一 `grade_id` 和 `canonical_grade (UNIQUE)`，同时预存同源 `exact_tokens` 用于精确实体消歧。
- **全部字段**：`grade_id (PK)`, `canonical_grade (UNIQUE)`, `polymer_family`, `manufacturer`, `base_grade_code`, `color_variant_code`, `exact_tokens`, `created_at`。
- **真实样例数据（主牌号与同表对照牌号独立建档）**：

```json
[
  {
    "grade_id": "grade_e81715b8f1db",
    "canonical_grade": "Zytel 70G33L",
    "polymer_family": "PA66",
    "manufacturer": "Celanese-Bench",
    "base_grade_code": null,
    "color_variant_code": null,
    "exact_tokens": "70G33L"
  },
  {
    "grade_id": "grade_02ebe5085318",
    "canonical_grade": "Zytel 70G30HSL",
    "polymer_family": "PA66",
    "manufacturer": "Celanese-Bench",
    "base_grade_code": "70G30HSL",
    "color_variant_code": null,
    "exact_tokens": "70G30HSL"
  },
  {
    "grade_id": "grade_6f1ca6e8a131",
    "canonical_grade": "Makrolon 2405",
    "polymer_family": "PC",
    "manufacturer": "Covestro-Bench",
    "base_grade_code": null,
    "color_variant_code": null,
    "exact_tokens": "2405"
  }
]
```

---

### 5.4 L4：`entity_aliases`（牌号审批别名表）

- **是干什么的**：存放经人工/规则审批通过的牌号别名（如商标简写、旧商品名、历史料号）。只有 `approved = TRUE` 的记录才参与入库收敛、查询解析（`resolve_material_entity`）和 `extract_exact_tokens` 扩展，防止未审批噪声污染牌号映射。
- **全部字段**：`alias_id (PK)`, `grade_id (FK)`, `alias_text`, `alias_normalized`, `alias_type`, `approved`, `created_at`（唯一约束 `UNIQUE(alias_normalized, grade_id)`）。
- **典型样例数据**：

```json
{
  "alias_id": 1,
  "grade_id": "grade_e81715b8f1db",
  "alias_text": "DuPont Zytel® 70G33L",
  "alias_normalized": "dupont zytel 70g33l",
  "alias_type": "grade_alias",
  "approved": true
}
```

---

### 5.5 L4：`entity_relations`（牌号关系表）

- **是干什么的**：记录牌号之间的结构化语义关系（如 `color_variant` 颜色变体、`compared_with` 同表对照牌号、`supersedes` 替代牌号），在调用 `/api/v1/entities/resolve` 时一并返回给工程师或 Agent。
- **全部字段**：`relation_id (PK)`, `source_grade_id (FK)`, `target_grade_id (FK)`, `relation_type`, `doc_id (FK, NULLABLE)`, `metadata_json`, `created_at`。
- **典型样例数据**：

```json
{
  "relation_id": 1,
  "source_grade_id": "grade_6f1ca6e8a131",
  "target_grade_id": "grade_makrolon_2405_nc010",
  "relation_type": "color_variant",
  "doc_id": "doc_ea85f30fed7c",
  "metadata_json": {"color_suffix": "NC010", "note": "natural color variant kept distinct"}
}
```

---

### 5.6 L3：`material_properties`（结构化高分子物性事实核心表）

- **是干什么的**：整个知识库最核心的事实表。记录每一条抽取出的高分子物性数值区间、完整测试条件、精确表格行列坐标与原文摘录、可信等级、审核/冲突状态与确定性校验报告。受数据库级 `chk_mp_si_bounds_order`、`chk_mp_state_trust_matrix`、`chk_mp_searchable_value_valid` 三重 `CHECK` 铁律硬保护。
- **真实样例数据对比（左：放行行 `auto_approved`；右：`±` 拦截行 `pending_review`）**：

```json
[
  {
    "prop_id": "mp-01a3756dc5134d8ebeaf41b0b0d29f8a",
    "doc_id": "doc_ad97454d247b",
    "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b",
    "grade_id": "grade_e81715b8f1db",
    "property_category": "Mechanical",
    "property_name_std": "tensile_modulus",
    "property_name_raw": "Tensile Modulus",
    "value_role": "typical",
    "raw_value_str": "7200",
    "raw_unit": "MPa",
    "value_relation": "exact",
    "si_lower": 7200.0,
    "si_lower_inclusive": true,
    "si_upper": 7200.0,
    "si_upper_inclusive": true,
    "is_approximate": false,
    "si_unit": "MPa",
    "enum_value_std": null,
    "test_standard_raw": "ISO 527-2/1A",
    "test_standard_family": "ISO 527",
    "specimen_code": "1A",
    "condition_state": "conditioned",
    "condition_temp_c": 23.0,
    "condition_humidity_pct": 50.0,
    "condition_load_mpa": null,
    "condition_thickness_mm": null,
    "source_row_idx": 4,
    "source_col_idx": 3,
    "bound_col_header": "Zytel 70G33L",
    "evidence_quote": "7200",
    "evidence_page": 1,
    "trust_level": "model_extracted",
    "review_status": "auto_approved",
    "conflict_group_id": null,
    "is_latest_revision": true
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
    "conflict_group_id": null,
    "is_latest_revision": true,
    "verifier_report_json": {
      "passed": false,
      "reason_codes": ["plus_minus_unsupported"],
      "checks": {
        "1A": {"ok": true},
        "1B": {"ok": true, "provenance": {"condition_state": "row_header", "condition_temp_c": "row_header"}},
        "2": {"ok": false, "reasons": ["plus_minus_unsupported"]},
        "3": {"ok": true}
      }
    }
  }
]
```

---

### 5.7 逻辑视图：`v_searchable_properties`（可检索放行视图）

- **是干什么的**：普通逻辑 `VIEW`（`pg_class.relkind = 'v'`，实时反映事务状态，无物化延迟），把 `material_properties`、`raw_documents`、`material_grades` 联表，**只暴露满足 4 个硬条件的行**：
  1. `review_status IN ('auto_approved', 'approved')`
  2. `conflict_group_id IS NULL`
  3. `is_latest_revision = TRUE`
  4. `value_role <> 'unspecified'`
- **效果举例**：上面 5.6 里的第 1 条（`7200 MPa`）会立即出现在该视图中供 Mode A 查询和 `property_card` 生成；第 2 条（`275 ± 10 MPa`）因 `pending_review` 自动隐身，绝不会被线上查询误放。

---

### 5.8 L4：`milvus_sync_outbox`（事务发件箱表）

- **是干什么的**：保证 PostgreSQL 与 Milvus 最终强一致的“消息发件箱”。文档入库置 `ready_for_index`、人工审核批准/作废、文档改版/重解析时，均在**同一 PG 事务内**向此表追加 `UPSERT` / `DELETE` 事件；后台 `MilvusSyncWorker` 按 `chunk_id` 把同一块的多次变更折叠到最大 `seq_id` 后串行落地 Milvus，消除并发乱序写覆盖。
- **全部字段**：`seq_id (BIGSERIAL PK)`, `chunk_id`, `chunk_kind ('parsed_chunk'/'property_card')`, `doc_id (FK)`, `grade_id (FK)`, `op_type ('UPSERT'/'DELETE')`, `status ('pending'/'done'/'failed')`, `retry_count`, `last_error`, `created_at`, `processed_at`。
- **真实样例数据（双轨各 1 条）**：

```json
[
  {
    "seq_id": 3554,
    "chunk_id": "doc_ad97454d247b_p1_footnote_570384720eb1",
    "chunk_kind": "parsed_chunk",
    "doc_id": "doc_ad97454d247b",
    "grade_id": null,
    "op_type": "UPSERT",
    "status": "done",
    "retry_count": 0
  },
  {
    "seq_id": 3724,
    "chunk_id": "card_grade_e81715b8f1db_doc_ad97454d247b",
    "chunk_kind": "property_card",
    "doc_id": "doc_ad97454d247b",
    "grade_id": "grade_e81715b8f1db",
    "op_type": "UPSERT",
    "status": "done",
    "retry_count": 0
  }
]
```

---

### 5.9 L4：`review_queue`（人工复核与安全转复核队列）

- **是干什么的**：承接所有未通过确定性自动放行的块级/行级事项（如无表头表格、`±` 容差行、单位拒收、同桶 >10% 冲突组、与已有专家行冲突）。通过 `is_safe_deferral` 字段把“主动安全降级（不计为抽取失败）”和“抽取异常”彻底解耦。
- **全部字段**：`review_id (PK)`, `prop_id (FK)`, `block_id (FK)`, `doc_id (FK)`, `reason_code`, `is_safe_deferral`, `status ('open'/'resolved'/'dismissed')`, `reviewer_note`, `payload_json`, `created_at`, `resolved_at`。
- **真实样例数据（1 条块级安全降级 + 1 条行级 `±` 复核）**：

```json
[
  {
    "review_id": 417,
    "prop_id": null,
    "block_id": "doc_44f9075302d6_p4_table_343c234fc6fc",
    "doc_id": "doc_44f9075302d6",
    "reason_code": "headerless_table_unmerged",
    "is_safe_deferral": true,
    "status": "open",
    "payload_json": {
      "block_id": "doc_44f9075302d6_p4_table_343c234fc6fc",
      "reason_code": "headerless_table_unmerged"
    }
  },
  {
    "review_id": 1641,
    "prop_id": "mp-6518c9241e9845cca4bef47c68e3b488",
    "block_id": "doc_c7c76519f665_p4_table_4e96b5bb0614",
    "doc_id": "doc_c7c76519f665",
    "reason_code": "plus_minus_unsupported",
    "is_safe_deferral": false,
    "status": "open",
    "payload_json": {
      "prop_id": "mp-6518c9241e9845cca4bef47c68e3b488",
      "reason_code": "plus_minus_unsupported"
    }
  }
]
```

---

### 5.10 L4：`eval_runs` 与 `eval_traces`（评测主表与逐题轨迹表）

- **`eval_runs` 是干什么的**：保存每一次消融评测（`E0 / E1 / E2a / E2b / E3 / E4a / E4b`）的加密溯源哈希（代码 SHA、冻结语料锁 SHA、数据集 SHA）和完整汇总指标 JSON，保证评测完全可复现、可审计。
- **`eval_traces` 是干什么的**：保存每次评测中每一道题的路由模式、命中文档/块、门控行、拒答原因、引用校验、异构裁判结论等全量明细轨迹（40 题 × 7 组 = 280 条）。
- **真实样例数据**：

```json
// eval_runs 样例
{
  "run_id": "s502o-20261215T131415Z-E4b",
  "experiment_id": "E4b",
  "git_commit_sha": "ef1b46771b11018cebe5083f94de91a2930fc465",
  "corpus_lock_sha256": "a205e68f82cedc4a3ec14a58da2ed797e29b21c4f0f2b45c7a82eb9001cab4a6",
  "dataset_sha256": "841140e83c2aa29b313703d130bab899349fef0a63d458cd81a1a53390b25b5e",
  "metrics_json": {"official": true, "doc_recall_at_5": 1.0, "block_recall_at_5": 0.9643, "false_admission_items": 0}
}

// eval_traces 样例
{
  "trace_id": 410,
  "run_id": "s502o-20261215T131415Z-E4b",
  "item_id": "test-lookup-zytel-70g33l-dry-tensile",
  "route_mode": "A",
  "detail_json": {
    "query": "Zytel 70G33L 的干态拉伸强度是多少？",
    "doc_hit": 1,
    "block_hit": 1,
    "abstained": false,
    "false_admission": false,
    "citation_valid": "2/2"
  }
}
```

---

## 6. Milvus 2.5.4 Schema、索引参数与双轨真实样例

线上集合名为 `polymer_knowledge_chunks`（定义见 `src/polymer_kb/sync/milvus_store.py`），启用 `consistency_level="Strong"`（无需每次 upsert 阻塞 `flush` 即实现写后立即可读）。

### 6.1 全部 21 个字段与索引配置

| # | 字段名 | Milvus 类型 | 最大字节/维度 | 索引 / 分词器 / 职责 |
| :-: | :--- | :--- | :---: | :--- |
| 1 | `chunk_id` | `VARCHAR (PK)` | 110 B | 主键（Track 1 = `block_id`；Track 2 = `card_{grade_id}_{doc_id}`） |
| 2 | `dense_vector` | `FLOAT_VECTOR` | 1024 维 | **`HNSW`**（`metric_type=COSINE`, `M=16`, `efConstruction=200`）；`text-embedding-v3` 生成 |
| 3 | `searchable_text` | `VARCHAR` | 8192 B | **`analyzer_params={"type": "chinese"}`**（兼容中英文），BM25 输入字段 |
| 4 | `sparse_bm25` | `SPARSE_FLOAT_VECTOR` | 自动 | Milvus 内置 `Function(BM25)` 从 `searchable_text` 自动生成；**`SPARSE_INVERTED_INDEX (BM25)`** |
| 5 | `exact_tokens` | `VARCHAR` | 2048 B | **`analyzer_params={"tokenizer": "whitespace"}`**, `enable_match=True`（精确牌号/标准词元） |
| 6 | `sparse_exact` | `SPARSE_FLOAT_VECTOR` | 自动 | Milvus 内置 `Function(BM25)` 从 `exact_tokens` 自动生成；**`SPARSE_INVERTED_INDEX (BM25)`** |
| 7 | `header_context` | `VARCHAR` | 1024 B | 标题/章节/表头保护区（Rerank 前置保留 ≤ 400 字） |
| 8 | `body_text` | `VARCHAR` | 6144 B | 主体文本 / `\|` 分隔表体 / 属性卡主体（Rerank 保留 ≤ 2300 字） |
| 9 | `footnote_text` | `VARCHAR` | 2048 B | 表块绑定脚注保护区（Rerank 后置保留 ≤ 500 字） |
| 10 | `chunk_kind` | `VARCHAR` | 24 B | 轨道标量：`parsed_chunk` / `property_card` |
| 11 | `block_type` | `VARCHAR` | 24 B | 形态标量：`text` / `table` / `formula` / `card` |
| 12 | `doc_id` | `VARCHAR` | 64 B | 来源文档 ID |
| 13 | `block_id` | `VARCHAR` | 110 B | 原文块 ID（`property_card` 聚合自多块时置 `""`） |
| 14 | `doc_type` | `VARCHAR` | 20 B | `TDS` / `PAPER` / `PATENT` |
| 15 | `polymer_family` | `VARCHAR` | 32 B | `PA66` / `PC` / `EPOXY` / `MULTI` |
| 16 | `canonical_grade` | `VARCHAR` | 128 B | 属性卡填标准牌号；多牌号原表置 `""` |
| 17 | `page_no` | `INT32` | — | PDF 页码 |
| 18 | `bbox_json` | `VARCHAR` | 2048 B | 页面边界框 JSON |
| 19 | `trust_level` | `VARCHAR` | 24 B | `raw_fact` / `model_extracted` / `expert_verified` |
| 20 | `is_searchable` | `BOOL` | — | 是否允许检索 |
| 21 | `scope_tag` | `VARCHAR` | 32 B | 可见域隔离标量（`public` / `internal`） |

### 6.2 Milvus 双轨真实样例（直接采样自线上集合）

#### Track 1 样例：`parsed_chunk`（原始表格块，带表头与绑定脚注）
```json
{
  "chunk_id": "doc_ad97454d247b_p1_table_55caaaa3399b",
  "chunk_kind": "parsed_chunk",
  "block_type": "table",
  "doc_id": "doc_ad97454d247b",
  "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b",
  "doc_type": "TDS",
  "polymer_family": "PA66",
  "canonical_grade": "",
  "page_no": 1,
  "trust_level": "raw_fact",
  "is_searchable": true,
  "scope_tag": "public",
  "header_context": "Open Benchmark TDS — Zytel 70G33L\nProperty | Test Standard | Condition | Zytel 70G33L | Zytel 70G30HSL | Unit",
  "body_text": "Property | Test Standard | Condition | Zytel 70G33L | Zytel 70G30HSL | Unit\nTensile Strength; ISO 527-2/1A; Dry; 23 °C | ISO 527-2/1A | Dry, 23 °C 1) | 195 | 180 | MPa\nTensile Strength; ISO 527-2/1A; Conditioned; 23 °C; 50% RH | ISO 527-2/1A | Conditioned, 23 °C, 50% RH 2) | 135 | 122 | MPa\n...",
  "footnote_text": "1) Dry as molded, 23 °C",
  "exact_tokens": "70G33L 70G30HSL PA66 ISO 527-2/1A ISO 179/1EA 195 180 135 122 10500 9600 7200 6500"
}
```
> 注意：`canonical_grade` 为 `""`，因为一张对比表同时含 `Zytel 70G33L` 和 `Zytel 70G30HSL` 两个牌号；且线上检索返回它时强制标为 `evidence_role = "raw_table_context"`, `can_promote_numbers_as_verified_fact = false`。

#### Track 2 样例：`property_card`（干净全条件结构化属性卡）
```json
{
  "chunk_id": "card_grade_e81715b8f1db_doc_ad97454d247b",
  "chunk_kind": "property_card",
  "block_type": "card",
  "doc_id": "doc_ad97454d247b",
  "block_id": "",
  "doc_type": "TDS",
  "polymer_family": "PA66",
  "canonical_grade": "Zytel 70G33L",
  "page_no": 1,
  "trust_level": "model_extracted",
  "is_searchable": true,
  "scope_tag": "public",
  "header_context": "Zytel 70G33L | PA66 | Celanese-Bench | doc_ad97454d247b",
  "body_text": "hdt: 252 °C (SI: 252 degC) | role=typical | std=ISO 75-2/Af (family=ISO 75, specimen=Af) | state=dry, temp=N/AC, rh=N/A%, load=1.8MPa, thick=N/Amm, freq=N/AHz | [p.2, model_extracted]\nhdt: 260 °C (SI: 260 degC) | role=typical | std=ISO 75-2/Bf (family=ISO 75, specimen=Bf) | state=dry, temp=N/AC, rh=N/A%, load=0.45MPa, thick=N/Amm, freq=N/AHz | [p.2, model_extracted]\nnotched_impact_kj_m2: 13.5 kJ/m2 (SI: 13.5 kJ/m2) | role=typical | std=ISO 179/1eA (family=ISO 179, specimen=1eA) | state=dry, temp=23C, rh=N/A%, load=N/AMPa, thick=N/Amm, freq=N/AHz | [p.1, model_extracted]\ntensile_modulus: 7200 MPa (SI: 7200 MPa) | role=typical | std=ISO 527-2/1A (family=ISO 527, specimen=1A) | state=conditioned, temp=23C, rh=50%, load=N/AMPa, thick=N/Amm, freq=N/AHz | [p.1, model_extracted]\ntensile_modulus: 10500 MPa (SI: 10500 MPa) | role=typical | std=ISO 527-2/1A (family=ISO 527, specimen=1A) | state=dry, temp=23C, rh=N/A%, load=N/AMPa, thick=N/Amm, freq=N/AHz | [p.1, model_extracted]\ntensile_strength: 135 MPa (SI: 135 MPa) | role=typical | std=ISO 527-2/1A (family=ISO 527, specimen=1A) | state=conditioned, temp=23C, rh=50%, load=N/AMPa, thick=N/Amm, freq=N/AHz | [p.1, model_extracted]\ntensile_strength: 195 MPa (SI: 195 MPa) | role=typical | std=ISO 527-2/1A (family=ISO 527, specimen=1A) | state=dry, temp=23C, rh=N/A%, load=N/AMPa, thick=N/Amm, freq=N/AHz | [p.1, model_extracted]\nul94_rating: HB N/A (SI: HB enum) | role=typical | std=UL 94 (family=UL 94, specimen=N/A) | state=unspecified, temp=N/AC, rh=N/A%, load=N/AMPa, thick=0.8mm, freq=N/AHz | [p.2, model_extracted]",
  "footnote_text": "",
  "exact_tokens": "70G33L PA66 AD97454D247B 252 ISO 75 8MPA 260 45MPA M2 13 KJ/M2 179 1EA 23C 7200 527 1A 50 10500 135 195 UL 94 HB 8MM"
}
```
> 注意：Zytel 70G33L 第 2 页那条 `275 ± 10 MPa` 的弯曲强度因处于 `pending_review`，**没有出现在卡片里**；且这张卡片的 `searchable_text = header_context + "\n" + body_text`，使得无论搜牌号、标准还是物性都能精准召回！

---

## 7. 切块策略深度拆解：递归？父子？还是结构感知？

很多人在看 RAG 项目时最关心的核心问题就是：**“进向量库之前，文档到底是怎么切块的？”**

### 7.1 四种主流切块流派对比 & 本项目的选择

| 切块流派 | 核心做法 | 在高分子 TDS / 论文里的表现 | 本项目是否采用 |
| :--- | :--- | :--- | :--- |
| **1. 固定长度滑窗**（Fixed Window） | 按固定字数（如 800 字、120 重叠）机械切分 | 把二维物性表从中腰斩、表头和数值分离、脚注掉到下一块 | **仅用于 `E0` 消融基线**（`pypdf` 800/120，用于量化多模态解析增益） |
| **2. 递归字符切块**（RecursiveCharacterTextSplitter） | 依次按 `\n\n` → `\n` → `。` → 空格递归切到目标长度 | 对纯散文不错，但面对 PDF 多栏排版、合并单元格、跨页表格、公式 LaTeX 依然会破坏表格行列对应关系 | **❌ 未采用** |
| **3. 传统父子切块**（Parent-Child Chunking） | 把大段文本切小块建向量，召回小块后返回大段父块 | 纯文本层级有效，但无法解决“表格单元格数值与条件绑定、跨属性硬筛选”问题 | **升级为「结构化逻辑父子 + 双轨映射」**（见下文） |
| **4. 多模态版面结构感知切块**（Structure-Aware Layout Chunking） | 由版面识别模型（MinerU v4）按视觉语义边界输出段落、标题、整张表格、公式、脚注，保留坐标与层次 | **整张表格原子成块不打碎、自动继承章节标题栈、自动绑定页内脚注、丢弃页眉页脚噪音** | **✅ 本项目生产态核心方案** |

### 7.2 本项目切块与“逻辑父子回溯”全链路细节

本项目的切块不是“一刀切”，而是**三层协同**：

1. **第一层：版面结构感知原子切块（`block_builder.py`）**
   - 直接读取 MinerU v4 的 `content_list` / `middle.json`，**每个语义单元天然就是一个块**：
     - 一个自然段 → 1 个 `text` 块
     - 一整张表格（哪怕跨页合并后）→ **1 个原子 `table` 块**（绝不按字数腰斩表格！）
     - 一个独立公式 → 1 个 `formula` 块
     - 一条标题 → 1 个 `heading` 块（同时推入章节栈，自动作为后面块的 `section_path` 父路径！）
     - 页眉、页脚、页码、装饰图片、旁注 → 直接过滤丢弃，不污染向量库
   - **稳定块 ID**：`block_id = {doc_id}_p{page}_{type}_{sha256(norm_text | quantized_bbox_0.02)[:12]}`。重解析时增删其他无关段落，未变块的 `block_id` 纹丝不动。

2. **第二层：比传统父子切块更强的「结构化逻辑父子」**
   - **子事实 → 原表父块（Mode A）**：PostgreSQL `material_properties` 里存的是**单元格级子事实**（最小粒度：如 `Zytel 70G33L 干态拉伸强度 = 195 MPa`）。查询精准命中子事实后，通过其 `block_id`（`allowed_block_ids`）去 Milvus/PG 回捞**整张原表父块**（含表头 + 全部对比列 + 脚注）作为 `supplementary_context`，既保证数值零幻觉，又保留完整上下文！
   - **聚合父卡 ↔ 原子子事实（Mode B / E4a / E4b）**：`property_card` 把同一 `(grade_id, doc_id)` 的所有放行子事实聚合为一张紧凑、全条件的“材料简历卡”，极大提升模糊筛选与查表召回率（盲测 `E4a - E3` Block Recall@5 直接跳升 **+14.29%**）；命中卡片后可通过 `doc_id` + `page_no` 或 PG `v_searchable_properties` 精确反查来源表块。
   - **章节父路径 + 脚注伴随**：每个 `parsed_chunk` 都自带 `header_context`（文档标题 + 章节路径 + 表头）和 `footnote_text`（绑定的表脚注），即使单块被召回也不丢失上下文。

3. **第三层：超长块的双阶段边界保护截断（不硬拆、不丢头尾）**
   - **入库 Milvus 时**（`property_card.py`）：按 `FIELD_BYTE_LIMITS` 执行 **UTF-8 字节安全截断**（`body_text <= 6144 B`、`searchable_text <= 8192 B`、`header_context <= 1024 B`、`footnote_text <= 2048 B`），从不截断半个多字节汉字；`exact_tokens`（`<= 2048 B`）严格按空格词元边界截断，绝不把 `70G33L` 拦腰截成 `70G33`。
   - **送入 Rerank 时**（`reranker.py`）：三段独立预算截断——`[Header]` 最多 400 字 + `[Body]` 最多 2300 字 + `[Footnote]` 最多 500 字，长表格正文永远无法挤掉表头和脚注！

---

## 8. 从 PDF 到向量库：解析、校验、冲突闭环与 Outbox 同步全流程

### 8.1 完整写入流水线（一步步发生了什么）

1. **Step 1 — MinerU v4 缓存解析**：算 `pdf_sha256` → 命中 `data/parsed_cache/{sha256}/` 直接读本地缓存；未命中则调用 MinerU v4 API 并校验 JSON Schema 契约，落盘缓存。
2. **Step 2 — 建表网格、绑脚注、安全合续表**：展开二维 `table_grid_json`，判定 `has_valid_header`（首行是数据行必判 `False`）；按页内垂直位置绑定脚注；仅当有显式续表词（`continued`/`续表`）且无章节隔断且列数一致时才合并跨页表；无表头未合并表整表记 `safe_deferral`（不送 LLM）。
3. **Step 3 — 牌号收敛 & LLM 候选抽取**：对合法表格块调用 `qwen-plus (temperature=0)`（结果按 `[content_hash, model_id, prompt_version, schema_version]` 哈希落盘 `data/llm_cache/`）。
4. **Step 4 — 四关确定性校验（`verifier.py`）**：
   - 关 1A：核验单元格 `(source_row_idx, source_col_idx)` 与 `evidence_quote` 原文真实匹配；
   - 关 1B：核验列头角色（`typical`/`nominal`/`min`/`max`/`unspecified`）与专属脚注条件（禁串抄无关脚注，表题条件标 `safe_deferral`）；
   - 关 2：核验 17 项物性词表、单位白名单、SI 换算、物理边界与 `±`/有界半开拒收；
   - 关 3：牌号收敛（主牌号补商标、对照牌号与未审批颜色变体保持独立 `grade_id`）。
5. **Step 5 — 冲突检测 & 专家双防线（`conflicts.py`）**：
   - 按 `(grade_id, property_name_std, value_role_bucket)` + `conditions_equal` 分桶；自动跳过双 `NULL` 区间行不抛错；
   - 同桶内区间不相交且相对差异 `> 10%`（最大值作分母）→ 整组标 `conflict` 入 `review_queue`；差异 `≤ 10%` → 合法共存（查询时置 `multi_source_values=true`）；
   - **专家防线 1**：冲突组作废 1 条后若仅剩 1 条模型行，全分区重检若发现已有矛盾 `expert_verified` 专家行，残留行留在 `pending_review`（`conflict_with_expert_verified`），绝不自动放行；
   - **专家防线 2**：人工批准矛盾新专家值时，未传 `--supersede-existing` 必报错 `EXPERT_CONFLICT_BLOCKED`；传入后原子作废旧专家行、放行新行并刷新卡片；
   - **二次全表扫描**：多组恢复 `auto_approved` 后，对同键所有活跃行再做一次全量扫描，捕获新恢复行彼此冲突并重新成组。
6. **Step 6 — 单事务 `ready_for_index` 原子入队**：在 PG 提交文档 `parse_status='ready_for_index'` 的同一事务中，把所有活跃 `parsed_chunk` 和受影响 `property_card` 的 `UPSERT`（以及旧版/失活块的 `DELETE`）写入 `milvus_sync_outbox`。
7. **Step 7 — 后台向量化 & 落库 Milvus（`worker.py`）**：
   - `FOR UPDATE SKIP LOCKED` 优先挑已就绪文档的 `chunk_id`，将同一 `chunk_id` 多条事件折叠到最大 `seq_id`（如先 `UPSERT` 后 `DELETE` 折叠为最终 `DELETE`）；
   - `property_card` 实时回查 PG `v_searchable_properties` 重建文本，若最后一条放行行已被作废则自动转为 `DELETE`；
   - 按 **`embed_batch_size = 10`** 调用 `text-embedding-v3`（1024 维，命中 `data/llm_cache/embedding/` 免重算），批次异常自动回退单条重试，每 128 条 upsert 写入 Milvus（`sparse_bm25` 与 `sparse_exact` 由 Milvus 服务端 BM25 Function 自动计算，客户端无需手算稀疏向量）。
8. **Step 8 — 双轨对账（`reconcile.py`）**：核对 PG 与 Milvus 两条轨道的 `chunk_id` 集合，确保 `total_diff = 0`。

---

## 9. 检索、召回、RRF 融合、Top-K 与 Rerank 全流程（含完整举例推演）

这一节用 **3 个带具体数字和候选对象的真实推演**，彻底讲清楚：“**召回了 A、B、C、D，系统到底是怎么算分、怎么过滤、为什么最终取 A 不取 B/C/D！**”

---

### 9.1 精准三模式路由：第一步就决定走 SQL 硬门控还是走向量检索

```mermaid
flowchart LR
    Q["用户提问"] --> Flag{"enable_mode_a_routing?"}
    Flag -- "False (E0–E4a)" --> B["Mode B: 三路混合检索 + Rerank"]
    Flag -- "True (E4b 线上)" --> Trigger{"含结构化触发信号?<br/>1. 比较符/区间 (>=, >, between)<br/>2. 带单位数值或 UL94 等级<br/>3. 牌号查表/筛牌号意图<br/>(注: 单物性名不触发)"}
    Trigger -- "否" --> B
    Trigger -- "是" --> Parse["确定性解析为 MultiPropertyFilterQuery"]
    Parse -- "失败" --> Refusal["直接拒答 structured_parse_failed<br/>(0 次向量检索, 禁回落 Mode B)"]
    Parse -- "成功" --> PG["PostgreSQL 硬门控 execute_pg_gate"]
    PG -- "交集为空" --> Empty["直接拒答 empty_intersection<br/>(0 次向量检索)"]
    PG -- "有命中行" --> Mech{"同时含机理意图?"}
    Mech -- "否" --> A["Mode A: gated_structured_facts<br/>+ 仅限 allowed_block_ids 原文补全"]
    Mech -- "是" --> C["Mode C: gated_structured_facts<br/>+ 独立轨道 mechanism_context"]
```

---

### 9.2 举例推演 1（Mode B）：召回了 A、B、C、D，怎么融合、怎么取 Top-K、怎么 Rerank、为什么取 A？

**假设用户提问（Mode B 纯机理题）**：
> `"二乙基次磷酸铝（ADP）在环氧树脂中加 CTAB 和 SDBS 表面活性剂后，形貌与阻燃机理有什么变化？"`

#### 第 1 步：构造安全过滤表达式（前置过滤）
`MilvusFilterBuilder` 生成只允许活跃、同域块的过滤条件：
```text
is_searchable == true and scope_tag == "public" and chunk_kind in ["parsed_chunk", "property_card"]
```

#### 第 2 步：三路并行召回（每路各取 `recall_k = 20` 条候选）
系统同时发 3 个 `AnnSearchRequest` 给 Milvus（`consistency_level="Strong"`）：
- **通道 1 `dense`（1024 维 COSINE, `ef=max(64, 20)=64`）**：把整句提问用 `text-embedding-v3` 编码为 1024 维向量，搜语义最相近的 20 块；
- **通道 2 `sparse_bm25`（内置 `chinese` 分词 BM25）**：把原始中文提问送进 `searchable_text` 倒排索引，搜关键词频最高的 20 块；
- **通道 3 `sparse_exact`（`whitespace` 分词 BM25）**：用 `extract_exact_tokens` 提取出精确大写代号 **`"ADP CTAB SDBS"`**，在 `exact_tokens` 中搜精确包含这些代号的 20 块。

假设 4 个代表性候选块在 3 条通道的排名如下（`—` 表示未进该路 Top-20）：

| 候选块 | 块内容简述 | `dense` 排名 | `bm25` 排名 | `exact` 排名 |
| :---: | :--- | :---: | :---: | :---: |
| **块 A** | 论文 004 第 4 页《3 结论》：明确论述 SDBS 改善团聚、CTAB 使 ADP 颗粒变棒状并提升阻燃与分散性 | 第 2 名 | 第 1 名 | 第 1 名 |
| **块 B** | 论文 004 第 1 页《摘要》：概括提到 SDBS、CTAB 对 ADP 形貌与环氧阻燃的影响 | 第 1 名 | 第 4 名 | 第 2 名 |
| **块 C** | 论文 004 第 4 页《表 2 UL94/LOI 测试数据表》（`block_type="table"`，含 `ADP`、`LOI` 数值） | 第 5 名 | 第 2 名 | 第 3 名 |
| **块 D** | 论文 028 第 1 页《摘要》：讲的是另一篇氮磷超支化阻燃剂（TEOPP）阻燃环氧，无 ADP/CTAB | 第 3 名 | 第 6 名 | —（未命中） |

#### 第 3 步：RRF 倒数排名融合（`RRFRanker(k=60)`）取粗排 Top-20
Milvus 自动按公式 $\text{RRF}(d) = \sum_{c} \frac{1}{60 + \text{rank}_c(d)}$ 给所有候选块算融合分（注意：**只看名次不看原始距离量纲**，所以 COSINE 的 `[0,1]` 和 BM25 的无界得分可以公平相加！）：

- **块 A**：$\frac{1}{60+2} + \frac{1}{60+1} + \frac{1}{60+1} = 0.01613 + 0.01639 + 0.01639 = \mathbf{0.04892}$（**RRF 第 1**）
- **块 B**：$\frac{1}{60+1} + \frac{1}{60+4} + \frac{1}{60+2} = 0.01639 + 0.01563 + 0.01613 = \mathbf{0.04815}$（**RRF 第 2**）
- **块 C**：$\frac{1}{60+5} + \frac{1}{60+2} + \frac{1}{60+3} = 0.01538 + 0.01613 + 0.01587 = \mathbf{0.04738}$（**RRF 第 3**）
- **块 D**：$\frac{1}{60+3} + \frac{1}{60+6} + 0 = 0.01587 + 0.01515 + 0 = \mathbf{0.03102}$（**RRF 第 4**）

> **为什么 A 排在 D 前面？** 因为 A 在三路（语义、中文关键词、精确代号 `ADP/CTAB/SDBS`）全部高排名命中，拿到三份 RRF 贡献；D 只是泛泛讲环氧阻燃，精确词元通道直接落空，融合分被迅速拉开。融合后截取前 **`recall_k = 20`** 条送往精排。

#### 第 4 步：表头/脚注保护截断 + 百炼 `gte-rerank-v2` 精排取最终 `top_k = 5`
粗排阶段只是“各自独立算分再拼名次”，**精排（Cross-Encoder）才会把“用户问题”和“每一块全文”拼在一起做深度交叉注意力打分**：

1. **三段保护截断**（`format_rerank_document`）：把每个候选块拼成：
   ```text
   [Header]   ← 保留 ≤ 400 字（论文标题 + 章节路径 + 表头）
   [Body]     ← 保留 ≤ 2300 字（超长表格只裁正文，绝不裁头尾）
   [Footnote] ← 保留 ≤ 500 字（表格脚注条件完整保留）
   ```
2. **精排打分与可能发生的名次反转**：
   - 假设 `gte-rerank-v2` 深度阅读后打分：
     - **块 A（第 4 页结论，直接正面回答 SDBS/CTAB 机理）**：**`0.91`** → **最终第 1**（`evidence_role="literature_text"`, `can_promote_numbers_as_verified_fact=false`）
     - **块 B（第 1 页摘要，高度相关但略概括）**：**`0.84`** → **最终第 2**（`literature_text`）
     - **块 C（第 4 页原始表格，虽含数值但未解释机理）**：**`0.38`** → **最终第 3**，且强制标为 **`evidence_role="raw_table_context"`、`can_promote_numbers_as_verified_fact=false`**（阻止上层模型私自把表里未审核的 `±` 数字当权威事实！）
     - **块 D（另一篇 TEOPP 阻燃论文）**：**`0.12`** → 掉出 Top-5
   - 按 `(-rerank_score, original_index)` 稳定排序，只保留前 **`top_k = 5`** 条返回。

#### 第 5 步：库外低相关性自动拒答（反例推演）
如果用户问库外主题：`"PTFE 涂层的低摩擦系数与氟碳链结构有什么关系？"`
- 第 2–3 步中，Milvus 的 `dense` 通道**一定会硬找出 20 条余弦距离最接近的块**（比如某篇提到“耐磨性/表面能”的碳纤维论文）；
- 第 4 步中，`gte-rerank-v2` 发现这 20 块压根没讲 PTFE，给 Top-1 最高分也只打出 `0.14`；
- 系统检查 **`top_1_score (0.14) < min_relevance_score (0.25)`** → 立即清空全部候选，返回 **`abstained = true, abstention_reason = "low_relevance"`**，实现 0 幻觉拒答！

---

### 9.3 举例推演 2（Mode A）：为什么库里有 A/B/C/D/E/F 六个对象，最终只放行 A 和 B？

**真实查询（可直接在 `http://127.0.0.1:8000/docs` 复现）**：
> `"筛选干态拉伸强度不低于 190 MPa 且拉伸模量不低于 10000 MPa 的 PA66 牌号"`

1. **路由与结构化解析**：
   - 触发信号：`不低于`（比较符 `gte`）、`190 MPa` / `10000 MPa`（带单位数值）、`筛选…牌号`（选材意图）→ 强制锁定 **Mode A**。
   - 解析得到 `MultiPropertyFilterQuery`：
     - `polymer_family = "PA66"`，`allow_cross_doc_join = False`，`caller_scope_filter = "public"`
     - `predicates[0]`：`tensile_strength >= 190.0 MPa`, `condition_state = "dry"`, `value_role = "typical_or_nominal"`, `range_match_policy = "strict_guaranteed"`
     - `predicates[1]`：`tensile_modulus >= 10000.0 MPa`, `condition_state = "dry"`, `value_role = "typical_or_nominal"`, `range_match_policy = "strict_guaranteed"`

2. **PostgreSQL 逐一硬门控淘汰过程（仅查 `v_searchable_properties`）**：

| 候选对象 | 库内真实数据 | 硬门控逐项裁决 | 最终结果 |
| :--- | :--- | :--- | :---: |
| **A: `Zytel 70G33L`** (`doc_ad97454d247b`) | 同文档干态拉伸 `195 MPa` (`>=190` ✅) 且干态模量 `10500 MPa` (`>=10000` ✅)，`auto_approved` | `(grade_id, doc_id)` 交集命中两条谓词 | ✅ **放行** |
| **B: `Ultramid A3EG6`** (`doc_f58a43e2c572`) | 同文档干态拉伸 `190 MPa`（闭区间 `[190,190]` 满足 `>=190` ✅）且干态模量 `10200 MPa` (`>=10000` ✅) | 边界等号严格成立，同文档交集命中 | ✅ **放行** |
| **C: `Ultramid A3WG6`** (`doc_f58a43e2c572`) | 同文档干态模量 `10000 MPa` (✅)，但干态拉伸 `185 MPa` (`<190` ❌) | **跨属性 AND 交集淘汰**（传统向量检索 `E0–E4a` 会把它误召回！） | ❌ **踢除** |
| **D: `Zytel 70G30HSL`** (`doc_ad97454d247b`) | 与 A 在**同一张 TDS 表**里，但干态拉伸 `180 MPa` (❌)、模量 `9600 MPa` (❌) | SQL 剔除；即使后续回捞原表入 `supplementary_context`，原表也标 `can_promote_numbers_as_verified_fact=false` | ❌ **踢除** |
| **E: 跨文档拼凑假设牌号** | 文档 1 只有拉伸 `200 MPa`，文档 2 只有模量 `11000 MPa` | 默认 `allow_cross_doc_join=False` 要求同 `(grade_id, doc_id)` 交集；仅显式开启跨文档才放行并打 `cross_document_synthesis_warning=true` | ❌ **踢除** |
| **F: 湿态行 & 待审行** | `Zytel 70G33L` 湿态拉伸 `135 MPa`；`flexural_strength = 275 ± 10 MPa`（`pending_review`） | 分别被 `condition_state='dry'` 和逻辑视图 `v_searchable_properties` 过滤 | ❌ **踢除** |

3. **受控原文回捞（`allowed_block_ids` 白名单）**：
   - 从放行的 A、B 四个事实行提取出精确 2 个源块 ID：`allowed_block_ids = ["doc_ad97454d247b_p1_table_55caaaa3399b", "doc_f58a43e2c572_p1_table_804dadf5d03d"]`；
   - 仅按 `chunk_id in allowed_block_ids` 去 Milvus 拉回这 2 张原表放进 `supplementary_context`，**绝不带入任何无关文档或诱饵段落**！

---

### 9.4 举例推演 3：为什么 `70G33` 不会误中 `70G33L`？为什么 `185 vs 190` 共存而 `180 vs 220` 报冲突？

- **精确词元防串号**：
  - `Zytel 70G33L` 入库时 `extract_exact_tokens` 生成 `exact_tokens = "70G33L"`，Milvus 用 `{"tokenizer": "whitespace"}` 按空格建倒排，词典中只有完整词项 `70G33L`；
  - 查询 `"70G33"` 时，查询词元是 `70G33`，在 `whitespace` 倒排词典中**精确查无此词**，零误命中！
- **10% 冲突判定阈值（最大值作分母）**：
  - **案例 1（合法多源共存）**：同牌号同条件桶内，来源 1 报 `185 MPa`，来源 2 报 `190 MPa` → 相对差 $\frac{|190 - 185|}{\max(185, 190)} = \frac{5}{190} = 2.63\% \le 10\%$ → 均合法放行，查询时两数全列并置 `multi_source_values = true`。
  - **案例 2（冲突拦截）**：来源 1 报 `180 MPa`，来源 2 报 `220 MPa` → 相对差 $\frac{|220 - 180|}{220} = 18.18\% > 10\%$ → 整组置 `review_status = 'conflict'`，赋予相同 `conflict_group_id` 写入 `review_queue`，全部从 `v_searchable_properties` 与 `property_card` 下架，等待专家用 `review_cli` 裁决。

---

## 10. 仓库目录结构

```text
polymer-kb/
├── README.md                              # 本文档（架构、全表字典与真实样例、切块/召回/精排推演、使用手册）
├── docker-compose.yml                     # PG 16 + Milvus 2.5.4 + MinIO + etcd（含内存上限与 ./volumes 挂载）
├── pyproject.toml                         # 依赖与 ruff / pytest 配置
├── .env.example                           # 环境变量模板（真实 .env 已 gitignore）
├── docs/PRD.md                            # 产品与架构设计规格书（v2.5）
├── sql/001_init_schema.sql                # 幂等 L1–L4 建表、CHECK 约束、逻辑 VIEW 与索引
├── src/polymer_kb/                        # 主系统源码（物理隔离：0 awr 导入）
│   ├── config.py                          # Pydantic Settings 配置
│   ├── domain/                            # 纯领域规则（零外部 IO）
│   │   ├── identity.py                    # 稳定 block_id、MinerU Schema 断言、同源 extract_exact_tokens
│   │   ├── intervals.py                   # 区间解析、±/半开拒收、统一 ε 与 intervals_intersect
│   │   ├── conditions.py                  # NULL 三分支等价与容差比对
│   │   ├── properties.py                  # 17 项核心物性词表、单位白名单与物理边界
│   │   └── standards.py                   # ISO/ASTM/UL/GB 标准族与试样码归一
│   ├── db/{connection.py,migrate.py}      # psycopg3 连接管理与幂等建表迁移 CLI
│   ├── clients/{dashscope.py,mineru.py}   # 百炼（temp=0 本地缓存）与 MinerU v4 缓存客户端
│   ├── ingestion/                         # Stage 2 解析、校验、冲突闭环与入库管道
│   │   ├── table_grid.py                  # 二维表格网格、严格 has_valid_header、页内脚注绑定
│   │   ├── table_merge.py                 # 安全跨页续表合并与无表头 safe_deferral
│   │   ├── block_builder.py               # MinerU payload → L2 结构感知语义块
│   │   ├── grade_resolver.py              # 牌号防吞并收敛
│   │   ├── extractor.py                   # qwen-plus 候选抽取
│   │   ├── verifier.py                    # 四关确定性校验器
│   │   ├── conflicts.py                   # 冲突检测、专家双防线、单残留全量重检、二次扫描、改版清理
│   │   ├── review_cli.py                  # 人工复核队列 CLI
│   │   └── pipeline.py                    # 单文档端到端入库 + 同事务 Outbox 入队
│   ├── sync/                              # Stage 3 双轨向量索引与 Outbox 同步
│   │   ├── property_card.py               # 全条件属性卡渲染、UTF-8 字节与词元边界安全截断
│   │   ├── filter_builder.py              # 白名单转义 MilvusFilterBuilder
│   │   ├── milvus_store.py                # Milvus 2.5.4 三路混合检索与 HNSW/BM25 建表
│   │   ├── pg_fallback.py                 # 低配本地回退检索后端（RETRIEVAL_BACKEND=pg_local_fallback）
│   │   ├── worker.py                      # 分轨串行 MilvusSyncWorker（10 条/批向量化 + 单块隔离）
│   │   └── reconcile.py                   # 双轨对账 reconcile --check / --repair CLI
│   ├── query/                             # Stage 1/3 检索契约、门控与三模式引擎
│   │   ├── models.py                      # PRD §4.5 1:1 强类型契约
│   │   ├── sql_builder.py                 # 参数化跨属性 AND SQL 构造器
│   │   ├── pg_gate.py                     # 硬门控执行、分桶、单桶回显、多源/多桶告警
│   │   ├── router.py                      # 三模式精准路由与确定性结构化解析器
│   │   ├── reranker.py                    # 表头/脚注保护截断 + 百炼 Reranker
│   │   └── retriever.py                   # HybridRetriever（Mode A/B/C 与 E0–E4b 配置矩阵）
│   ├── api/{schemas.py,service.py,app.py} # 共享服务层 + FastAPI 7 端点 REST 服务
│   └── mcp/server.py                      # FastMCP 4 个强类型薄封装工具（stdio 服务）
├── eval/                                  # Stage 5 评测框架（物理隔离：0 awr 导入）
│   ├── tds_generator.py                   # 确定性开放基准 TDS PDF 生成器
│   ├── corpus_freeze.py                   # 12 PDF 冻结、E0 PyPDF 构建与 --verify-only 校验
│   ├── dev_check.py                       # Dev-only 校准（硬编码拒绝读取 test_dataset_v1.jsonl）
│   ├── metrics.py                         # Layer 1–3 纯确定性指标计算器
│   └── blind_eval.py                      # E0–E4b 单次正式盲测与只读归档器
├── data/eval/                             # 受版本控制的锁文件与盲测归档（PDF/缓存/traces 均 gitignore）
│   ├── corpus_manifest.lock.json          # 12 PDF 冻结语料锁（frozen: true, mineru_locked: true）
│   ├── dataset_hashes.lock.json           # 语料与 Dev/Test 双集 SHA-256 锁定文件
│   ├── dev_dataset.jsonl                  # 18 题独立开发校准集
│   ├── test_dataset_v1.jsonl              # 40 题独立正式盲测集
│   └── eval_report_v1_official.md         # 只读归档官方盲测报告（含 40 题逐题附录）
└── tests/                                 # 432 项单元与全量 E2E 集成测试
```

---

## 11. 安装部署与完整使用手册（CLI / FastAPI / FastMCP）

### 11.1 环境准备与初始化（Windows PowerShell）

```powershell
cd D:\codeSpace\BigModel\polymer-kb

# 1. 配置环境变量（填入 MINERU_API_KEY、DASHSCOPE_API_KEY 及端口）
Copy-Item .env.example .env
# 注：若宿主机 19530 端口已被占用，可在 .env 设置 MILVUS_PORT=19531 与 MILVUS_URI=http://127.0.0.1:19531

# 2. 启动 Docker 基础设施（PG 16 + Milvus 2.5.4 + MinIO + etcd，数据卷均在 ./volumes/）
docker compose up -d

# 3. 创建 Python 3.12 虚拟环境并安装依赖
python -m venv .venv
.\.venv\Scripts\pip.exe install -e ".[dev]"

# 4. 执行幂等 SQL 迁移（建 11 张表 + CHECK 约束 + 普通逻辑 VIEW）
.\.venv\Scripts\python.exe -m polymer_kb.db.migrate
```

*(低配降级：若机器内存不足 16 GB，仅运行 `docker compose up -d postgres`，在 `.env` 配置 `RETRIEVAL_BACKEND=pg_local_fallback` 即可无缝切换至 PG 本地回退索引。)*

### 11.2 文档入库、复核与同步对账 CLI

```powershell
# 1. 入库单份 PDF（走 MinerU 缓存、抽取校验、冲突检测与单事务 Outbox 入队）
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.pipeline `
  --pdf "path\to\sample.pdf" `
  --doc-type TDS --polymer-family PA66 --manufacturer "Celanese" --grade "Zytel 70G33L"

# 2. 消费 Outbox 同步至 Milvus 2.5.4
.\.venv\Scripts\python.exe -m polymer_kb.sync.worker --drain --json

# 3. 双轨对账检查（期望 total_diff = 0）与自动修复
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --check --json
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --repair --json

# 4. 人工复核队列 CLI
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli list --status open --json
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli approve <prop_id> --reviewer-note "verified against TDS p.1"
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli approve <new_prop_id> --reviewer-note "new revision" --supersede-existing <old_prop_id>
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli reject <prop_id> --reviewer-note "ocr outlier"
```

### 11.3 启动与使用 FastAPI REST 服务

```powershell
.\.venv\Scripts\uvicorn.exe polymer_kb.api.app:app --host 127.0.0.1 --port 8000
```

打开 **`http://127.0.0.1:8000/docs`** 即可可视化调试全部 **7 个端点**（点 `Try it out` → 填 JSON → `Execute`，注意看 **`Server response → Response body`**，不是下方静态 `Example Value`）：

| 方法与路径 | 功能 | 关键返回契约 |
| :--- | :--- | :--- |
| `GET /healthz` | 存活探测（不触发 DB/Milvus 连接） | `{"status":"ok","service":"polymer-kb"}` |
| `GET /api/v1/entities/resolve` | 牌号实体消歧 | `exact_canonical` / `approved_alias` / `exact_token` + `relations` |
| `POST /api/v1/query/properties` | **1:1 `MultiPropertyFilterQuery`** PG 硬门控 | 单元格 `citation`、单桶完整 `conditions`、`multi_source_values`、`multi_condition_bucket_warning`、`cross_document_synthesis_warning` |
| `POST /api/v1/query` | **三模式路由**（Mode A / B / C + `experiment_id` 开关） | `route`、`abstained`、`gated_structured_facts`、`supplementary_context`、`mechanism_context` |
| `POST /api/v1/search/literature` | 显式 Mode B 混合文献/卡片检索 | 显式 `evidence_role`、`can_promote_numbers_as_verified_fact`、`rerank_score`、`channels` |
| `GET /api/v1/evidence/{block_id}` | 原文块与单元格溯源（可选 `prop_id`） | 完整原文、HTML、LaTeX、`table_grid_json`、`linked_footnote_text`；放行行返 `property_fact`，未放行行仅返 `property_audit` |
| `GET /api/v1/documents/{doc_id}/revisions` | 历史版次审计 | 同 `revision_group_key` 下全部同域版次、活跃块数与各审核状态计数 |

### 11.4 启动与接入 FastMCP 服务（4 个强类型薄封装工具）

FastMCP 通过 stdio 暴露精确 **4 个工具**（共享 `PolymerKBService`，零重复 SQL）：
1. `resolve_material_entity`
2. `query_structured_properties`
3. `search_literature_evidence`
4. `get_evidence_source`

**MCP 客户端配置示例（Cursor / Claude Desktop / Windsurf / 其他 MCP 宿主）**：
```json
{
  "mcpServers": {
    "polymer-kb": {
      "command": "D:\\codeSpace\\BigModel\\polymer-kb\\.venv\\Scripts\\python.exe",
      "args": ["-m", "polymer_kb.mcp.server"],
      "cwd": "D:\\codeSpace\\BigModel\\polymer-kb"
    }
  }
}
```

---

## 12. 单次正式盲测结果（E0–E4b 七组单变量消融）

完整只读归档报告见 [`data/eval/eval_report_v1_official.md`](data/eval/eval_report_v1_official.md)（批次 `s502o-20261215T131415Z`，40 题盲测集 × 7 组 = 280 条轨迹全部落库 PG，冻结后 **0 次** MinerU 重调）。

- **溯源哈希**：
  - `git_commit_sha`: `ef1b46771b11018cebe5083f94de91a2930fc465`
  - `corpus_lock_sha256`: `a205e68f82cedc4a3ec14a58da2ed797e29b21c4f0f2b45c7a82eb9001cab4a6`（12 份真实 PDF：8 篇中英文论文 + 4 份工程塑料基准 TDS，1,055 活跃块，86 条放行物性，22 张属性卡，`E0` 459 块）
  - `test_set_sha256`: `841140e83c2aa29b313703d130bab899349fef0a63d458cd81a1a53390b25b5e`（40 题：查表 8 [含 2 道 `BLOCKED_BY_REVIEW`]、区间筛选 8、条件/牌号对比 7、机理问答 7、无答案拒答 10）

### Layer 2 检索与硬门控七组对照（`n = 28`，`Review-Gated Coverage = 28/30 = 93.3%`）

| 实验组 | 索引与通道配置 | Doc Recall@5 / MRR@5 / NDCG@5 | Block Recall@5 / MRR@5 / NDCG@5 | 误放对照（Top-5 禁入牌号题数 / 命中数 / Mode A 未拒答） |
| :--- | :--- | :---: | :---: | :---: |
| **`E0`** | PyPDF 固定切块（800/120）+ Dense | `0.8750 / 0.8155 / 0.8261` | `n/a` | `11 / 19 / 5` |
| **`E1`** | MinerU L2 `parsed_chunk` + Dense | `0.7321 / 0.7321 / 0.7281` | `0.6071 / 0.4268 / 0.4715` | `7 / 18 / 5` |
| **`E2a`** | `E1` + 中文 BM25 + RRF(`k=60`) | `0.8214 / 0.7798 / 0.7823` | `0.7321 / 0.4637 / 0.5289` | `10 / 21 / 5` |
| **`E2b`** | `E2a` + `sparse_exact` 精确词元 + RRF | `0.9464 / 0.8690 / 0.8777` | `0.6607 / 0.3774 / 0.4336` | `13 / 22 / 5` |
| **`E3`** | `E2b` + 百炼 `gte-rerank-v2`（保护截断） | `0.7321 / 0.7321 / 0.7281` | `0.6786 / 0.5726 / 0.5993` | `7 / 20 / 2` |
| **`E4a`** | `E3` + L3 全条件 `property_card`（强路由关闭） | `0.8571 / 0.8393 / 0.8440` | `0.8214 / 0.7036 / 0.7308` | `10 / 24 / 2` |
| **`E4b`** | **线上完整系统（`E4a` + 三模式路由 + PG 硬门控）** | **`1.0000 / 1.0000 / 1.0000`** | **`0.9643 / 0.9000 / 0.9160`** | **`0 题 / 0 行`（0 误放红线达标；2/2 阻塞题安全拒答）** |

### Layer 1 & Layer 3 核心实测指标（`E4b`）

- **Layer 1**：单元格-列头-角色抽取 F1 **`98.5%`**（P `67/69`, R `67/67`）；错误自动放行 **`0/56 = 0.0%`**；**Safe Deferral Rate = `121/281 = 43.1%`**（5 无表头表 + 86 `±` 行 + 30 缺条件行，与 74 条抽取失败分离统计）。
- **Layer 3**：引用坐标合法率 **`91/91 = 100.0%`**；结构化事实精确率 **`20/21 = 95.2%`**；无答案拒答准确率 **`10/10 = 100.0%`**（Mode A `5/5` + Mode B `5/5`）；开放机理忠实度 **`4/7 = 57.1%`**（异构主裁判 `deepseek-v4.1-flash`，另附 `3/7 = 42.9%` ≥ 30% 盲审抽检表及 `glm-5` 跨族一致率 `2/3 = 66.7%`，人工列保留 `[ ]` 待签字）。

---

## 13. 测试验收、合规红线与 AWR 物理隔离

```powershell
# 静态检查
.\.venv\Scripts\ruff.exe check src tests eval

# 全量 432 项自动化测试（含 PRD §6.1 全部单元测试、§6.2 全链路 E2E 及 Stage 5 冻结校验）
.\.venv\Scripts\pytest.exe -q

# 校验冻结语料与线上索引 0 差异（0 MinerU 调用）
.\.venv\Scripts\python.exe -m eval.corpus_freeze --verify-only
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --check --json
```

- **版权与密钥红线**：`.gitignore` 严格屏蔽 `.env`、`volumes/`、`data/raw_pdfs/`、`data/parsed_cache/`、`data/llm_cache/`、`data/eval/eval_traces/` 及所有 `*.pdf`，严禁商业/期刊 PDF、原文缓存或 API Key 进仓库。
- **AWR 物理隔离**：`src/polymer_kb/` 与 `eval/` 经 AST 静态扫描与屏蔽导入子进程测试验证 **0 处 `awr` 导入**，即使 AWR 离线或被移除，主系统依然独立稳定运行。
- **盲测防覆写守卫**：`eval/blind_eval.py --official` 检测到只读 `data/eval/eval_report_v1_official.md` 已存在时会拒绝覆写；后续基于本轮盲测结果的改进验证请使用 `--exploratory` 输出至 `data/eval/eval_report_exploratory_post_peek.md` 或启用新评测集 `v2`。
