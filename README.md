# polymer-kb — 高分子材料 TDS 与科学文献多模态混合知识库

面向高分子材料物性表（TDS）与中英文科学文献的本地可验证知识库引擎。基于 **PostgreSQL 16（L1–L4 事实真源）+ Milvus 2.5.4（L5 三路混合索引）+ MinerU v4（多模态版面解析）+ 阿里云百炼 DashScope（确定性缓存）+ FastAPI / FastMCP** 构建，核心目标是在工程选材与机理检索中实现**跨属性精确筛选、硬门控 0 误放、单元格级原文溯源、以及无答案安全拒答**。

---

## 目录

1. [为什么这样设计（解决的核心痛点）](#1-为什么这样设计解决的核心痛点)
2. [整体架构与端到端数据流](#2-整体架构与端到端数据流)
3. [材料分类、实体定义与 17 项物性标准体系](#3-材料分类实体定义与-17-项物性标准体系)
4. [双库分工与完整表结构字典（PG 16 vs Milvus 2.5.4）](#4-双库分工与完整表结构字典pg-16-vs-milvus-254)
5. [解析、切块、抽取校验与 Outbox 向量同步全流程](#5-解析切块抽取校验与-outbox-向量同步全流程)
6. [三模式路由、混合检索、Top-K 融合与保护截断 Rerank 全流程](#6-三模式路由混合检索top-k-融合与保护截断-rerank-全流程)
7. [仓库目录结构](#7-仓库目录结构)
8. [安装部署与完整使用手册（CLI / FastAPI / FastMCP）](#8-安装部署与完整使用手册cli--fastapi--fastmcp)
9. [单次正式盲测结果（E0–E4b 七组单变量消融）](#9-单次正式盲测结果e0e4b-七组单变量消融)
10. [测试验收、合规红线与 AWR 物理隔离](#10-测试验收合规红线与-awr-物理隔离)

---

## 1. 为什么这样设计（解决的核心痛点）

传统“PyPDF 固定切块 + 向量 Top-K + LLM 总结”的 RAG 方案在高分子材料场景下存在 5 个结构性失效点：

| 传统 RAG 痛点 | polymer-kb 的工程解法 |
| :--- | :--- |
| **数值/区间与跨属性筛选失真**：向量相似度无法理解“拉伸强度 `≥ 190 MPa` 且 `HDT > 240 °C`”，经常把 `180 MPa` 对照牌号误召回并放行 | **Mode A 硬门控**：数值筛选强制走 PostgreSQL 参数化 SQL，默认在同文档 `(grade_id, doc_id)` 内求跨属性交集，`E4b` 盲测硬门控误放 **0 条** |
| **牌号精确匹配串号**：普通分词会把 `70G33` 和 `70G33L`、`Makrolon 2405` 和 `2405 NC010` 混淆 | **同源精确词元 + 防吞并收敛**：入库/查询共用 `extract_exact_tokens` 与 Milvus `whitespace` 精确通道；对照牌号和未登记颜色后缀严格保持独立 `grade_id` |
| **条件张冠李戴**：干态 195 MPa 与湿态 135 MPa、HDT 1.8 MPa 与 0.45 MPa、UL94 0.8 mm 与 3.0 mm 混为一谈 | **全条件模型 + 多桶告警**：每条事实显式记录测试标准、试样、干/湿态、温湿度、载荷、厚度、频率；命中 ≥ 2 个不等价条件桶强制置 `multi_condition_bucket_warning=true` 并分桶返回 |
| **表格错行与脚注丢失**：纯文本切块打碎二维表格结构，或 Rerank 截断丢掉表头与底部脚注 | **二维表格网格 + 脚注绑定 + 保护截断**：L2 保留 `table_grid_json` 与 `linked_footnote_text`；Rerank 强制按 `Header(400) / Body(2300) / Footnote(500)` 独立预算拼接 |
| **未审核/冲突数据污染答案**：`±` 容差、无表头表格、跨源矛盾数字被直接当成事实输出 | **安全转复核（Safe Deferral）+ 专家双防线**：异常/冲突数据进入 `pending_review`/`conflict`，`v_searchable_properties` 与 `property_card` 严禁放行；模式 B 原表块强制标记 `raw_table_context`（`can_promote_numbers_as_verified_fact=false`） |

---

## 2. 整体架构与端到端数据流

系统采用 **L1–L5 五层数据底座**，所有关系型事实以 PostgreSQL 为唯一真源（Source of Truth），Milvus 仅作为异步派生检索索引并通过事务 Outbox 保持强一致：

```mermaid
flowchart TB
    subgraph Ingest["离线/准实时入库管道（Stage 2）"]
        PDF["PDF 原始文档<br/>(TDS / PAPER / PATENT)"]
        MinerU["MinerU v4 多模态解析<br/>(data/parsed_cache 永久缓存)"]
        L2Build["版面语义切块 + 二维表网格<br/>+ 脚注绑定 + 安全续表合并"]
        Extract["结构化抽取 (qwen-plus, temp=0)<br/>+ 牌号收敛 + 确定性校验器"]
        Conflict["冲突检测 (跳过双空区间)<br/>+ 专家双防线 + review_queue"]
    end

    subgraph PG["PostgreSQL 16 — L1–L4 事实真源"]
        L1["L1: raw_documents<br/>(版次/哈希/状态/scope_tag)"]
        L2["L2: parsed_blocks<br/>(稳定 block_id / 表网格 / 脚注 / bbox)"]
        L3["L3: material_properties<br/>(SI 区间 / 完整测试条件 / 审核状态)<br/>+ CHECK 约束 + VIEW v_searchable_properties"]
        L4["L4: material_grades / entity_aliases<br/>/ entity_relations / review_queue"]
        Outbox["milvus_sync_outbox<br/>(同事务 ready_for_index 原子入队)"]
    end

    subgraph Sync["分轨串行同步与对账（Stage 3）"]
        Worker["MilvusSyncWorker<br/>(FOR UPDATE SKIP LOCKED<br/>按 chunk_id 折叠至最大 seq_id)"]
        Embed["DashScope text-embedding-v3<br/>(1024 维, 10 条/批, 本地缓存)"]
        Reconcile["reconcile --check / --repair<br/>(双轨 0 差异对账)"]
    end

    subgraph Milvus["Milvus 2.5.4 — L5 混合索引 (或 pg_local_fallback)"]
        Coll["polymer_knowledge_chunks<br/>Track 1: parsed_chunk (正文/表格/公式)<br/>Track 2: property_card (干净全条件物性卡)<br/>Dense(HNSW) + BM25(chinese) + Exact(whitespace)"]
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

### 3.1 文档与材料基础分类

所有文档和牌号在入库时均受数据库 `CHECK` 约束强制规范化：

| 维度 | 字段名 | 允许枚举值 | 说明 |
| :--- | :--- | :--- | :--- |
| **文档类型** | `doc_type` | `TDS`、`PAPER`、`PATENT` | 区分工程物性表、学术论文、专利；论文启用 `allow_sample_codes=True` 以保留实验配方代号（如 `PA6 + 30 wt.% rAF`），不影响 TDS 严格牌号规则 |
| **高分子大类** | `polymer_family` | `PA66`、`PC`、`EPOXY`、`MULTI` | 聚焦三大工程高分子家族，`MULTI` 用于跨体系/共混/PA6 等多材料文献 |
| **数据可见域** | `scope_tag` | 默认 `public`（支持 `internal` 等自定义域） | 非鉴权隔离字段，全部查询、检索、溯源、版次审计接口均按 `caller_scope_filter` 做严格等值过滤 |
| **数据可信等级** | `trust_level` | `expert_verified` > `model_extracted` > `raw_fact` | 原文解析块恒为 `raw_fact`；模型自动放行为 `model_extracted`；人工专家审核通过升格为 `expert_verified` |

### 3.2 材料牌号实体定义与收敛规则

牌号由 `material_grades`、`entity_aliases`、`entity_relations` 三张表联合定义（实现见 `src/polymer_kb/ingestion/grade_resolver.py`）：

- **`canonical_grade`**：唯一标准牌号名称（如 `Zytel 70G33L`、`Makrolon 2405`、`Araldite LY 556`）。
- **`base_grade_code`**：基础型号码（如 `70G33L`、`2405`）。
- **`color_variant_code`**：颜色/变体后缀（如 `NC010`、`BK010`）。
- **防吞并三大边界铁律**：
  1. **主牌号商标补全**：在主牌号为 `Zytel 70G33L` 的 TDS 中，列头简写 `70G33L` 自动补商标收敛为同一 `grade_id`；
  2. **绝不吞并对照牌号**：同表中的对照列 `70G30HSL` 必须生成独立 `grade_id`，绝不合并进主牌号；
  3. **绝不吞并颜色变体**：未在 `entity_aliases` 登记为 `approved=TRUE` 的 `Zytel 70G33L NC010` 保持独立 `grade_id`，并可在 `entity_relations` 记录 `color_variant` 关系；
  4. **绝不前缀截断匹配**：`70G33` 不会匹配 `70G33L`（`resolve_material_entity` 采用全词元集合等值比对）。

### 3.3 17 项核心高分子物性标准词表

定义在 `src/polymer_kb/domain/properties.py`（`PROPERTY_VOCABULARY`），不在词表内、单位不在白名单、或超出物理上下限的值一律拒收转复核：

| 类别 | `property_name_std` | 标准 SI 单位 | 允许源单位与换算规则 | 物理合法边界 | 统一容差 `abs_eps` | 显式拒收单位 / 备注 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Physical** | `density` | `g/cm3` | `g/cm³`, `g/cm3`, `g/cc`, `kg/m³ (÷1000)` | `[0.8, 3.5]` | `1e-4` | — |
| **Physical** | `water_absorption_24h` | `%` | `%` | `[0.0, 15.0]` | `1e-4` | — |
| **Physical** | `mold_shrinkage` | `%` | `%`, `mm/mm (×100)` | `[0.01, 5.0]` | `1e-4` | — |
| **Mechanical** | `tensile_strength` | `MPa` | `MPa`, `GPa (×1000)`, `psi (×0.00689476)` | `[5.0, 500.0]` | `1e-4` | — |
| **Mechanical** | `tensile_modulus` | `MPa` | `MPa`, `GPa (×1000)`, `psi (×0.00689476)` | `[50.0, 60000.0]` | `1e-3` | — |
| **Mechanical** | `elongation_at_break` | `%` | `%` | `[0.1, 1000.0]` | `1e-4` | — |
| **Mechanical** | `flexural_strength` | `MPa` | `MPa`, `GPa (×1000)`, `psi (×0.00689476)` | `[10.0, 600.0]` | `1e-4` | — |
| **Mechanical** | `flexural_modulus` | `MPa` | `MPa`, `GPa (×1000)`, `psi (×0.00689476)` | `[50.0, 60000.0]` | `1e-3` | — |
| **Mechanical** | `notched_impact_kj_m2` | `kJ/m2` | `kJ/m²`, `kJ/m2`, `kJ·m⁻²`, `J/m² (÷1000)` | `[0.5, 200.0]` | `1e-4` | **拒收** `J/m`, `ft·lb/in`（不同量纲不可换算） |
| **Mechanical** | `notched_impact_j_m` | `J/m` | `J/m`, `ft·lb/in (×53.3786)` | `[5.0, 2000.0]` | `1e-3` | **拒收** `kJ/m²`, `J/m²` |
| **Thermal** | `hdt` | `degC` | `°C`, `°F ((F-32)×5/9)`, `K (-273.15)` | `[30.0, 350.0]` | `1e-4` | — |
| **Thermal** | `glass_transition_temp` | `degC` | `°C`, `°F`, `K` | `[-120.0, 350.0]` | `1e-4` | — |
| **Thermal** | `melting_temp` | `degC` | `°C`, `°F`, `K` | `[50.0, 420.0]` | `1e-4` | — |
| **Thermal** | `cte` | `ppm/K` | `ppm/K`, `ppm/°C`, `10⁻⁶/K (×1)`, `10⁻⁵/K (×10)`, `10⁻⁴/K (×100)` | `[1.0, 300.0]` | `1e-4` | **拒收**缺倍率的 `/K`, `/°C`, `1/K` |
| **Electrical** | `volume_resistivity` | `Ohm*cm` | `Ω·cm`, `Ω·m (×100)` | `[1e6, 1e19]` | `0.0`（纯相对容差） | 跨数量级属性使用纯相对容差 `rel_eps = 1e-6` |
| **Electrical** | `dielectric_constant` | `dimensionless` | `dimensionless` | `[1.5, 20.0]` | `1e-4` | — |
| **Flame** | `ul94_rating` | `enum` | `V-0`, `V-1`, `V-2`, `HB`, `5VA`, `5VB` | 枚举值 | 无 | 存 `enum_value_std`，`si_lower`/`si_upper` 为 `NULL` |

### 3.4 数值角色、区间形式化与条件空值（NULL）规则

- **数值角色 `value_role`**：
  - `typical`（典型值，无标注单值列默认归此）、`nominal`（名义值）、`min`（下限值，默认不自动放行）、`max`（上限值，默认不自动放行）、`unspecified`（列头矛盾或不明，严禁放行）。
  - 查询默认 `value_role = "typical_or_nominal"`，仅返回 `typical` 与 `nominal`；`property_card` 亦仅收录此两类。
- **区间表达 `value_relation`**（`src/polymer_kb/domain/intervals.py`）：
  - 允许落库放行：`exact`（`[v, v]`）、`range_closed`（`[a, b]`）、`gt`（`(a, +∞)`）、`gte`（`[a, +∞)`）、`lt`（`(-∞, b)`）、`lte`（`(-∞, b]`）、`approx`（`~v`, `is_approximate=TRUE`）、`enum`（UL94）。
  - **显式拒收转复核**：`plus_minus_unsupported`（如 `185 ± 5`，双端存 `NULL`）、`bounded_open_unsupported`（如 `(100, 200]`），防止把实验方差或半开区间误解为闭区间；冲突扫描会自动跳过双空区间行不抛错。
  - **区间相交判定 `intervals_intersect`**（含统一容差 $\varepsilon$）：
    - 闭端点放宽 $\varepsilon$，开端点保持严格不等，保证 `(220, +∞)` 与 `[200, 220]` 为 `FALSE`，而 `(220, +∞)` 与 `[220.0001, 220.0001]` 为 `TRUE`（开区间内侧点不误判冲突）。
- **测试条件 `NULL` 三分支等价规则**（`src/polymer_kb/domain/conditions.py`）：
  1. 两行对应条件字段均为 `NULL` → **等价**（同桶）；
  2. 一方为 `NULL`、另一方非 `NULL` → **不等价**（分桶）；
  3. 双方均非 `NULL` → 数值条件在容差内等价（温度 `±2 °C`、湿度 `±5%`、载荷 `±0.05 MPa`、厚度 `±0.05 mm`、频率 `±5%` 相对容差），标准按归一化 `test_standard_family` + `specimen_code` 比对（如 `ISO 527-2/1A` 与 `1B` 因试样码不同不误冲突）。
  4. **查询语义**：用户显式传入某条件（如 `condition_temp_c=23`）时，**不命中**该条件列为 `NULL` 的行；用户未传条件时，命中多桶会触发 `multi_condition_bucket_warning=true` 分桶返回。

---

## 4. 双库分工与完整表结构字典（PG 16 vs Milvus 2.5.4）

### 4.1 关系库 vs 向量库职责分工

| 存储引擎 | 定位 | 存什么 | 不存什么 |
| :--- | :--- | :--- | :--- |
| **PostgreSQL 16**（L1–L4） | **唯一事实真源 + 硬门控查询引擎** | 文档版次与状态、原始解析块（含二维 `table_grid_json` / HTML / LaTeX / 脚注 / bbox）、全部结构化物性（含待审/冲突/作废/改版历史）、牌号与别名关系、Outbox 队列、复核队列、评测记录 | 不存 1024 维向量（仅低配降级 `pg_local_fallback` 时才建辅助表） |
| **Milvus 2.5.4**（L5） | **高性能多通道混合检索引擎（派生索引）** | `polymer_knowledge_chunks` 集合：两轨活跃文档的 `parsed_chunk` 与已放行 `property_card`，含 `dense_vector(1024)` + `sparse_bm25` + `sparse_exact` + 保护截断三段文本 + 过滤标量 | 不存未就绪文档、非活跃重解析块、历史改版文档、未审核/冲突物性、也不做结构化区间数学过滤 |

---

### 4.2 PostgreSQL 16 表结构与全字段字典（`sql/001_init_schema.sql`）

共 **11 张核心表 + 1 个普通逻辑 `VIEW`**（经 `pg_class.relkind = 'v'` 校验，严禁物化视图）：

#### 1) L1 `raw_documents`（文档与版次主表）
| 字段名 | 类型 / 约束 | 说明 |
| :--- | :--- | :--- |
| `doc_id` | `VARCHAR(64) PK` | 文档 ID（如 `doc_{sha256[:12]}`） |
| `sha256` | `CHAR(64) NOT NULL UNIQUE` | 原 PDF 内容 SHA-256，天然防重复解析 |
| `revision_group_key` | `VARCHAR(128) NOT NULL` | 同文档多版次分组键（如同一份 TDS 的 `v1`/`v2`） |
| `doc_revision` | `VARCHAR(32) NOT NULL` | 版次号（如 `v1`、`v2`、`2026-02`） |
| `is_latest_revision` | `BOOLEAN DEFAULT TRUE` | 是否为最新版次；改版时旧版置 `FALSE` |
| `doc_type` | `VARCHAR(20)` `CHECK` | `TDS` / `PAPER` / `PATENT` |
| `polymer_family` | `VARCHAR(32)` `CHECK` | `PA66` / `PC` / `EPOXY` / `MULTI` |
| `manufacturer` | `VARCHAR(100)` | 生产商（论文可为 `NULL`） |
| `scope_tag` | `VARCHAR(32) DEFAULT 'public'` | 数据可见域隔离标签 |
| `parser_fingerprint` | `VARCHAR(64)` | 解析器指纹 `{model_version}:{schema_sig[:8]}` |
| `parse_status` | `VARCHAR(20)` `CHECK` | 状态机：`pending` → `parsed` → `extracted` → `ready_for_index` / `failed` |
| `milvus_synced_at` | `TIMESTAMPTZ` | 最近一次 Milvus 同步时间 |
| `source_url` / `file_name` | `TEXT` | 来源链接与文件名 |
| `created_at` / `updated_at` | `TIMESTAMPTZ` | 创建与更新时间 |

#### 2) L2 `parsed_blocks`（多模态版面解析块）
| 字段名 | 类型 / 约束 | 说明 |
| :--- | :--- | :--- |
| `block_id` | `VARCHAR(110) PK` | 稳定块 ID：`{doc}_p{page}_{type}_{sha256(norm\|bbox)[:12]}` |
| `doc_id` | `VARCHAR(64) FK → raw_documents` | 所属文档（级联删除） |
| `parser_run_id` | `VARCHAR(64) NOT NULL` | 本次解析批次 ID |
| `is_active_parse` | `BOOLEAN DEFAULT TRUE` | 重解析时消失的旧块置 `FALSE` 并触发 Milvus 删除 |
| `page_no` / `page_span` | `INT (>=1)` / `JSONB` | 首页页码与跨页列表（合并续表时记录多页） |
| `reading_order_idx` | `INT NOT NULL` | 页内阅读顺序号（不参与 `block_id` 哈希） |
| `block_type` | `VARCHAR(20)` `CHECK` | `text` / `table` / `formula` / `footnote` / `heading` |
| `section_path` | `TEXT` | 章节面包屑路径（如 `3 结论`） |
| `bbox` | `JSONB` | 页面边界框坐标数组 `[{"page":1,"coords":[x0,y0,x1,y1]}]` |
| `content_text` / `content_html` / `content_latex` | `TEXT` | 纯文本 / 原始表格 HTML / 公式 LaTeX |
| `table_grid_json` | `JSONB`（`table` 时非空 `CHECK`） | 结构化二维网格（`has_valid_header`、`header_row_count`、`cells`、`footnote_map`） |
| `linked_footnote_ids` / `linked_footnote_text` | `JSONB` / `TEXT` | 绑定到本表的脚注块 ID 列表及拼接脚注全文（同步进 Milvus `footnote_text`） |
| `is_cross_page_merged` / `merge_audit_json` | `BOOLEAN` / `JSONB` | 是否经过跨页续表合并及合并审计信息 |
| `content_hash` | `CHAR(64) NOT NULL` | 块内容 SHA-256 |

#### 3) L3 `material_properties`（结构化高分子物性事实核心表）
| 分组 | 字段名 | 类型 / 约束 | 说明 |
| :--- | :--- | :--- | :--- |
| **主键外键** | `prop_id`, `doc_id`, `block_id`, `grade_id` | `VARCHAR` + FK | 指向来源文档、来源块、归一化牌号 |
| **物性标识** | `property_category`, `property_name_std`, `property_name_raw` | `VARCHAR` | 大类、17 项标准物性名、原文表项名 |
| **数值区间** | `value_role`, `raw_value_str`, `raw_unit`, `value_relation`, `si_lower`, `si_lower_inclusive`, `si_upper`, `si_upper_inclusive`, `is_approximate`, `si_unit`, `enum_value_std` | `VARCHAR` / `DOUBLE PRECISION` / `BOOLEAN` | 完整保真原文值 + 归一化 SI 开闭区间 + UL94 枚举 |
| **测试条件** | `test_standard_raw`, `test_standard_family`, `specimen_code`, `condition_state`, `condition_temp_c`, `condition_humidity_pct`, `condition_frequency_hz`, `condition_thickness_mm`, `condition_load_mpa`, `condition_extra_json` | `VARCHAR` / `DOUBLE PRECISION` / `JSONB` | 全维度测试条件（缺失保持 `NULL`，严禁填 `0`；`condition_state` 为 `dry`/`conditioned`/`unspecified`） |
| **单元格溯源** | `source_row_idx`, `source_col_idx`, `bound_col_header`, `bound_footnote_markers`, `condition_provenance_json`, `evidence_quote`, `evidence_page`, `evidence_bbox` | `INT` / `TEXT` / `JSONB` | 精确到表格第几行第几列、绑定列头、专属脚注标记、单元格原文摘录、页码与框坐标 |
| **治理状态** | `trust_level`, `review_status`, `conflict_group_id`, `is_latest_revision`, `verifier_report_json`, `llm_self_note`, `extraction_meta_json` | `VARCHAR` / `BOOLEAN` / `JSONB` | 状态机：`auto_approved`、`approved`、`pending_review`、`conflict`、`rejected`、`superseded` |

**数据库级可执行 `CHECK` 铁律（防止任何代码 bug 污染可检索视图）**：
- `chk_mp_si_bounds_order`：拒绝 `si_lower > si_upper` 倒序区间；
- `chk_mp_state_trust_matrix`：
  - `auto_approved` 必须 `conflict_group_id IS NULL`、`value_role <> 'unspecified'`、且非 `plus_minus_unsupported` / `bounded_open_unsupported`；
  - `approved` 必须 `trust_level = 'expert_verified'` 且 `conflict_group_id IS NULL`；
  - `conflict` 必须 `conflict_group_id IS NOT NULL`；
- `chk_mp_searchable_value_valid`：所有放行行（`auto_approved`/`approved`）必须满足其 `value_relation` 对应的严格端点与开闭标志不变量（如 `exact` 必须 `si_lower = si_upper` 且双闭，`gt` 必须 `NOT si_lower_inclusive AND si_upper IS NULL`）。

#### 4) 逻辑视图 `v_searchable_properties`（`relkind = 'v'`）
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
> Mode A 硬门控 SQL 仅查询此视图，数据库层面天然隔绝待审行、冲突行、作废行、历史版次与不确定角色行。

#### 5) L4 实体、同步、复核与评测表
| 表名 | 核心字段 | 作用 |
| :--- | :--- | :--- |
| **`material_grades`** | `grade_id(PK)`, `canonical_grade(UNIQUE)`, `polymer_family`, `manufacturer`, `base_grade_code`, `color_variant_code`, `exact_tokens` | 标准牌号主目录 |
| **`entity_aliases`** | `alias_id`, `grade_id(FK)`, `alias_text`, `alias_normalized`, `alias_type`, `approved` | 已审批牌号别名表（`UNIQUE(alias_normalized, grade_id)`） |
| **`entity_relations`** | `relation_id`, `source_grade_id`, `target_grade_id`, `relation_type`, `doc_id`, `metadata_json` | 牌号间关系（如颜色变体 `color_variant`、对照关系） |
| **`milvus_sync_outbox`** | `seq_id(BIGSERIAL PK)`, `chunk_id`, `chunk_kind`, `doc_id`, `grade_id`, `op_type(UPSERT/DELETE)`, `status(pending/done/failed)`, `retry_count`, `last_error`, `processed_at` | 单事务原子入队、按 `chunk_id` 串行有序同步 Milvus 的事务发件箱 |
| **`review_queue`** | `review_id`, `prop_id`, `block_id`, `doc_id`, `reason_code`, `is_safe_deferral`, `status(open/resolved/dismissed)`, `reviewer_note`, `payload_json`, `resolved_at` | 人工复核队列；`is_safe_deferral=TRUE` 将安全降级与抽取失败解耦统计 |
| **`eval_runs`** | `run_id(PK)`, `experiment_id(E0..E4b)`, `git_commit_sha`, `corpus_lock_sha256`, `dataset_sha256`, `metrics_json`, `created_at` | 评测批次主表（带全套加密溯源哈希） |
| **`eval_traces`** | `trace_id`, `run_id(FK)`, `item_id`, `route_mode`, `detail_json`, `created_at` | 逐题检索/门控/裁判全轨迹明细 |

---

### 4.3 Milvus 2.5.4 向量库 Schema 与索引（`polymer_knowledge_chunks`）

定义在 `src/polymer_kb/sync/milvus_store.py` 与 `src/polymer_kb/sync/property_card.py`，Collection 创建时启用 `consistency_level="Strong"`（写后立即可读，无需每次 upsert 阻塞 `flush`）：

| 字段名 | Milvus 类型 | 长度 / 维度（UTF-8 字节） | 分词器 / 索引 / 说明 |
| :--- | :--- | :--- | :--- |
| **`chunk_id`** | `VARCHAR` (PK) | `110` | 主键（原块=`block_id`；属性卡=`card_{grade_id}_{doc_id}`） |
| **`dense_vector`** | `FLOAT_VECTOR` | `1024` | 索引：**`HNSW`**（`metric_type=COSINE`, `M=16`, `efConstruction=200`）；由 `text-embedding-v3` 生成 |
| **`searchable_text`** | `VARCHAR` | `8192` | `enable_analyzer=True`, **`analyzer_params={"type": "chinese"}`**（同时兼容中英文分词），作为 BM25 函数输入 |
| **`sparse_bm25`** | `SPARSE_FLOAT_VECTOR` | 自动生成 | 由 Milvus 内置 `Function(BM25)` 从 `searchable_text` 自动计算；索引：**`SPARSE_INVERTED_INDEX` (`BM25`)** |
| **`exact_tokens`** | `VARCHAR` | `2048` | `enable_analyzer=True`, **`analyzer_params={"tokenizer": "whitespace"}`**, `enable_match=True`，由 `extract_exact_tokens` 生成精确牌号/标准/UL94 词元 |
| **`sparse_exact`** | `SPARSE_FLOAT_VECTOR` | 自动生成 | 由 Milvus 内置 `Function(BM25)` 从 `exact_tokens` 自动计算；索引：**`SPARSE_INVERTED_INDEX` (`BM25`)** |
| **`header_context`** | `VARCHAR` | `1024` | 标题/章节/表头上下文（Rerank 保护区 1） |
| **`body_text`** | `VARCHAR` | `6144` | 正文 / `\|` 分隔表体 / 属性卡主体文本（Rerank 保护区 2） |
| **`footnote_text`** | `VARCHAR` | `2048` | 表块绑定脚注原文（Rerank 保护区 3） |
| **`chunk_kind`** | `VARCHAR` | `24` | 轨道标识：`parsed_chunk` / `property_card` |
| **`block_type`** | `VARCHAR` | `24` | 块形态：`text` / `table` / `formula` / `card`（`heading`/`footnote` 映射为 `text`） |
| **`doc_id`** / **`block_id`** | `VARCHAR` | `64` / `110` | 关联 PG 文档 ID 与稳定块 ID |
| **`doc_type`** / **`polymer_family`** | `VARCHAR` | `20` / `32` | 标量过滤字段（`TDS`/`PAPER`/`PATENT`；`PA66`/`PC`/`EPOXY`/`MULTI`） |
| **`canonical_grade`** | `VARCHAR` | `128` | 属性卡写入标准牌号；多牌号原表置 `""` |
| **`page_no`** | `INT32` | — | PDF 页码（用于引用坐标校验） |
| **`bbox_json`** | `VARCHAR` | `2048` | 页面边界框坐标 JSON |
| **`trust_level`** | `VARCHAR` | `24` | `raw_fact` / `model_extracted` / `expert_verified` |
| **`is_searchable`** | `BOOL` | — | 活跃可检索标记 |
| **`scope_tag`** | `VARCHAR` | `32` | 可见域过滤标签（`public` / `internal` 等） |

> **UTF-8 字节安全截断**：Milvus `VARCHAR(max_length)` 按 **UTF-8 字节数**计费（1 个汉字占 3 字节）。写入前 `prepare_chunk_document` 会对内容字段按码点边界安全截断；对 `exact_tokens` 仅按空格边界丢弃尾部词元，**绝不从牌号中间切开**（杜绝 `70G33L` 被截成 `70G33`）。

---

## 5. 解析、切块、抽取校验与 Outbox 向量同步全流程

### 5.1 PDF 解析与语义切块（怎么切块？）

#### 生产管道（`E1–E4b`，`src/polymer_kb/ingestion/block_builder.py`）
不做破坏结构的固定字符滑窗切块，而是按 **MinerU v4 多模态版面语义单元** 切块：

1. **MinerU v4 一次性解析与永久缓存**（`src/polymer_kb/clients/mineru.py`）：
   - 按 `sha256(pdf)` 命中 `data/parsed_cache/{sha256}/` 时直接离线复用；未命中时调用 MinerU v4 Cloud API（`file_urls` 批上传 + 无 `Content-Type` PUT + Schema 契约断言）并落盘缓存。
2. **版面元素过滤与映射**：
   - 保留 `title`/`heading` → `heading`、`text`/`list`/`index`/`ref_text` → `text`、`table` → `table`、`equation`/`formula` → `formula`、`footnote`/`table_footnote` → `footnote`；
   - 自动丢弃噪音元素：`image`、`header`、`footer`、`page_number`、`aside_text`、`discarded`。
3. **章节面包屑继承**：按标题层级维护栈，为后续每个正文/表格/公式块写入 `section_path`（用于拼接 `header_context`）。
4. **二维表格网格与严格表头判定**（`table_grid.py`）：
   - 将表格 HTML（含 `rowspan`/`colspan` 与学术论文无 `<thead>` 的 `<td>` 表格）展开为规则二维矩阵 `table_grid_json`，同时渲染 `|` 分隔文本存入 `content_text`；
   - 严格判定 `has_valid_header`：首行为数据行（如 `Tensile Strength | ISO 527 | 185 | MPa`）必判 `has_valid_header=False`，整表标 `safe_deferral` 禁止自动放行。
5. **页内脚注精准绑定**：按同一页垂直位置将脚注绑定到对应表格，写入 `linked_footnote_ids` 与 `linked_footnote_text`，避免一页双表串绑与公式乘号 `*` 误绑。
6. **安全跨页续表合并**（`table_merge.py`）：
   - 默认 `ENABLE_HEADERLESS_TABLE_MERGE=False`：仅当后表带显式续表标记（`continued` / `续表`）、两表间无章节标题隔断且列数一致时才合并并去重表头；无表头未合并表整表转 `safe_deferral`（`headerless_table_unmerged`）。
7. **稳定 `block_id` 分配**（`domain/identity.py`）：
   - 将坐标量化到 `0.02` 归一化网格，计算 `{doc_id}_p{page_no}_{block_type}_{sha256(norm_text|bbox_bucket)[:12]}`（同页同哈希碰撞追加 `_c1`）。重解析增删其他块时，未变块 ID 稳定不变。

#### 对照基线（`E0` 仅用于消融评测，`eval/corpus_freeze.py`）
- 使用 `pypdf.PdfReader` 逐页提取纯文本，按 **800 字符窗口、120 字符重叠**切分（`CHUNK_CHARS=800, CHUNK_OVERLAP=120`），写入独立评测集合 `polymer_eval_e0_pypdf`，仅用于量化 `E1 - E0` 的多模态解析收益。

---

### 5.2 结构化抽取、确定性校验与冲突闭环

1. **LLM 候选抽取**（`extractor.py`）：
   - 仅对 `has_valid_header=True` 的表格块（及含明显物性信号的文本块）调用百炼 `qwen-plus`（`temperature=0`），所有请求按 `sha256([content_hash, model_id, prompt_version, schema_version])` 落盘 `data/llm_cache/`。
   - 严禁把 `has_valid_header=False` 的无表头表格送给 LLM。
2. **确定性校验器**（`verifier.py`）：
   - 核验单元格坐标 `(source_row_idx, source_col_idx)` 与原文摘录 `evidence_quote` 真实存在；
   - 校验列头角色（单值无标归 `typical`，`Min`/`Max` 与列头矛盾拦截）、专属脚注条件（严禁串抄无关脚注）、表题条件转 `safe_deferral`；
   - 校验 17 项词表、单位白名单与 SI 换算（兼容 LaTeX `$13.7 \pm 0.5$`、`kJ·m⁻²`）、物理边界与 `±`/半开区间拒收。
3. **冲突检测与专家双防线**（`conflicts.py` & `review_cli.py`）：
   - 同 `(grade_id, property_name_std, value_role_bucket)` 下按 `conditions_equal` 分桶；跳过双 `NULL` 区间行不回滚整批；
   - 同桶内区间不相交且相对差异 **`> 10%`**（最大值做分母）→ 整组标 `conflict` 入 `review_queue`；差异 **`≤ 10%`** 合法共存并在查询时置 `multi_source_values=true`；
   - **专家防线 1（单残留全量重检）**：冲突组作废一条后若仅剩 1 条模型行，必须对该分区做全量重检；若库内已存在矛盾的 `expert_verified` 专家行，残留行留在 `pending_review`（原因 `conflict_with_expert_verified`），绝不自动放行；
   - **专家防线 2（原子覆盖保护）**：CLI 人工批准第二条矛盾专家值时未传 `--supersede-existing` 直接报错 `EXPERT_CONFLICT_BLOCKED`；传入后在同一事务中原子作废旧专家行、批准新行并入队刷新 `property_card`；
   - **二次全表同键扫描**：多组恢复为 `auto_approved` 后，对同键所有活跃行再做一次全量扫描，捕获新恢复行彼此冲突并重新成组。

---

### 5.3 `property_card` 生成与同源 `exact_tokens`

每对 `(grade_id, doc_id)` 只要在 `v_searchable_properties` 中存在至少 1 条 `typical`/`nominal` 放行行，即实时渲染 1 张属性卡（若最后一条被 `reject`/`superseded`，则自动从 Milvus 删除该卡片）：

- **`header_context`**：`{canonical_grade} | {polymer_family} | {manufacturer} | {doc_id}`
- **`body_text`（逐行全条件模板）**：
  ```text
  tensile_strength: 195 MPa (SI: 195 MPa) | role=typical | std=ISO 527-2/1A (family=ISO 527, specimen=1A) | state=dry, temp=23C, rh=N/AC, load=N/AMPa, thick=N/Amm, freq=N/AHz | [p.1, model_extracted]
  ```
- **`searchable_text`**：`{header_context}\n{body_text}`（确保按牌号/厂商搜 BM25 和 Dense 均能命中卡片）。
- **`exact_tokens`**：调用与查询端完全同源的 `extract_exact_tokens(text, alias_registry)`，提取大写去重牌号码（如 `70G33L`、`2405`）、标准号（`ISO 527-2/1A`）与阻燃等级（`V-0`），绝不派生截断前缀。

---

### 5.4 单事务入队、分轨串行 Worker 与向量落库（怎么存向量？）

1. **原子入队**：文档在 PG 事务内将 `raw_documents.parse_status` 更新为 `'ready_for_index'` 的**同一事务**中，向 `milvus_sync_outbox` 写入该文档全部 `parsed_chunk`（`UPSERT`）与受影响 `property_card`（`UPSERT`）事件；改版或重解析时同步入队旧块/旧卡的 `DELETE` 事件。
2. **分轨串行 `MilvusSyncWorker`**（`src/polymer_kb/sync/worker.py`）：
   - 使用 `FOR UPDATE SKIP LOCKED` 挑选待处理 `chunk_id`（优先挑选 `ready_for_index` 块，避免未就绪文档队头阻塞），对同一 `chunk_id` 将多条历史事件（如先 `UPSERT` 后 `DELETE`）**串行折叠至最大 `seq_id`**；
   - **分支 0（文档未就绪）**：若 `parse_status != 'ready_for_index'`，保持 `pending` 不消费；
   - **分支 1（`parsed_chunk` 轨）**：若为 `UPSERT` 且原块仍活跃且属最新版次，构建 `ChunkDocument`（表格块带入 `linked_footnote_text → footnote_text`）；否则转为 `DELETE`；
   - **分支 2（`property_card` 轨）**：实时回查 PG `v_searchable_properties` 重建最新全条件卡片；若该 `(grade_id, doc_id)` 已无合格行，自动转为 `DELETE`；
   - **批量向量化与单条故障隔离**：以 **`embed_batch_size = 10`**（匹配百炼 `text-embedding-v3` 单次最大 10 条上限）调用 `dashscope_embedder` 生成 1024 维 `dense_vector` 并写入 Milvus（`upsert` 每批 128 条）；若批次失败自动回退为单条重试，确保单块故障不拖累同批其他块。
3. **双轨对账 `reconcile`**（`src/polymer_kb/sync/reconcile.py`）：
   - 分别比对 PG 期望集合与 Milvus 实际集合的 `parsed_chunk` 与 `property_card` 两条轨道，`--check` 输出差异清单，`--repair` 自动补写缺失、删除冗余直至 `total_diff = 0`。

---

## 6. 三模式路由、混合检索、Top-K 融合与保护截断 Rerank 全流程

### 6.1 精准三模式路由（`src/polymer_kb/query/router.py`）

```mermaid
flowchart LR
    Q["用户提问"] --> Check{"路由总开关<br/>enable_mode_a_routing?"}
    Check -- "False (E0–E4a 消融)" --> MB["Mode B<br/>三路混合检索 + Rerank"]
    Check -- "True (E4b 线上)" --> Sig{"是否触发结构化信号?<br/>1. 比较符/区间 (>=, >, between...)<br/>2. 带单位数值或 UL94 等级<br/>3. 牌号查表/筛牌号意图<br/>(注: 单物性名不误触发)"}
    Sig -- "否 (纯机理/概念)" --> MB
    Sig -- "是" --> Parse["确定性解析为<br/>MultiPropertyFilterQuery"]
    Parse -- "解析失败" --> Fail["立即拒答<br/>structured_parse_failed<br/>(0 次向量检索, 严禁回落 Mode B)"]
    Parse -- "解析成功" --> Gate["PG execute_pg_gate<br/>同文档 (grade_id, doc_id) AND 门控"]
    Gate -- "交集为空" --> Empty["立即拒答<br/>empty_intersection<br/>(0 次向量检索)"]
    Gate -- "有放行行" --> Mech{"是否同时含机理意图?<br/>(为什么/机理/如何影响...)"}
    Mech -- "否" --> MA["Mode A<br/>gated_structured_facts<br/>+ 仅限 allowed_block_ids 补全上下文"]
    Mech -- "是" --> MC["Mode C<br/>gated_structured_facts<br/>+ 独立轨道 mechanism_context"]
```

- **单物性名不误杀机理题**：如 `"为什么玻纤会提高拉伸模量、降低冲击强度？"` 或 `"PA66 的拉伸模量是多少"` 不满足精确牌号/数值信号，直走 Mode B；
- **防绕过红线**：一旦触发 Mode A 信号但无法解析为合法结构化查询（如未知玄学指标 `>= 150 MPa`），直接返回 `abstained=true, abstention_reason="structured_parse_failed"`，**0 次调用 Milvus / Embedder / Reranker**，绝不滑落 Mode B 凑答案。

---

### 6.2 Mode A：PG 跨属性硬门控与结果组织（`sql_builder.py` & `pg_gate.py`）

1. **多属性 AND 交集**：默认 `allow_cross_doc_join=False`，按 `(grade_id, doc_id)` 要求**同一份文档**内同时满足所有 `predicates`（避免把 A 论文的拉伸强度和 B 论文的 HDT 拼成一个不存在的牌号）；显式开启 `allow_cross_doc_join=True` 时按 `grade_id` 跨文档关联并置 `cross_document_synthesis_warning=true`。
2. **区间匹配策略**：
   - 默认 `range_match_policy="strict_guaranteed"`（如查 `≥ 150`，则闭区间 `[160, 180]` 满足，而 `[140, 180]` 不保证全部达标故不放行）；
   - 可选 `"overlap_candidate"`（允许交集候选并标 `match_certainty="possible_overlap"`）。
3. **单桶回显 / 多源全列 / 多桶告警**：
   - 即使只命中 1 个条件桶，也强制回显全部 10 个 `ConditionEcho` 字段；
   - 同条件桶内差异 ≤ 10% 的多源合法数值全部列出并置 `multi_source_values=true`；
   - 同一 `(grade_id, property_name_std)` 命中 ≥ 2 个不等价条件桶时置 `multi_condition_bucket_warning=true` 并分桶呈现。
4. **受控原文补全**：仅将命中行产出的 `allowed_block_ids` 拼进 `RetrievalFilter(chunk_ids=...)` 去 Milvus 拉取对应原表/段落填入 `supplementary_context`，绝不带入无关诱饵块。

---

### 6.3 怎么检索向量、怎么取 Top-K、怎么 Rerank？（`milvus_store.py` & `retriever.py` & `reranker.py`）

整个召回 → 融合 → 重排 → 角色隔离的精确参数链条如下：

#### 第一步：构造安全标量过滤表达式（`MilvusFilterBuilder`）
所有标量过滤走白名单字段 + 引号转义，生成 Milvus `expr`：
```text
is_searchable == true and scope_tag == "public" and chunk_kind in ["parsed_chunk", "property_card"]
```
（可选叠加 `polymer_family`、`doc_type`、`canonical_grade`、`chunk_ids`、`doc_id`、`trust_level`）。

#### 第二步：三路并行召回（每路取 `recall_k = 20`）
在 `MilvusIndexStore.hybrid_search` 中同时构造最多 3 个 `AnnSearchRequest`（每路 `limit = recall_k = 20`，均带同一 `expr` 前置过滤与 `consistency_level="Strong"`）：

| 通道 | 索引字段 | 查询输入 | 相似度 / 搜索参数 | 负责召回什么 |
| :--- | :--- | :--- | :--- | :--- |
| **1. `dense`** | `dense_vector` | `text-embedding-v3` 1024 维向量 | `COSINE`, `ef = max(64, recall_k)` | 跨语言/同义词语义匹配（如中文问英文论文机理） |
| **2. `bm25`** | `sparse_bm25` | 原始 `query_text`（内置 `chinese` 分词） | `BM25` | 中文专有名词、助剂/工艺术语精确词频匹配 |
| **3. `exact`** | `sparse_exact` | `extract_exact_tokens(query_text, alias_registry)` | `BM25`（`whitespace` 精确词元） | 牌号（`70G33L`、`2405`）、标准（`ISO 527-2/1A`）、UL94（`V-0`）精准命中 |

#### 第三步：RRF 倒数排名融合（`k = 60`）取粗排 Top-20
- 当开启多路通道时，调用 Milvus 原生 **`RRFRanker(k=60)`** 计算融合分：
  $$\text{RRF\_Score}(d) = \sum_{c \in \{\text{dense},\,\text{bm25},\,\text{exact}\}} \frac{1}{60 + \text{rank}_c(d)}$$
- 融合后截断保留前 **`recall_k = 20`** 条候选（当 `use_rerank=False` 如 `E0/E1/E2a/E2b` 时，直接截断返回最终 `top_k = 5`）。

#### 第四步：表头/脚注保护截断 + 百炼 Rerank 取最终 Top-K（`top_k = 5`）
开启精排（`E3 / E4a / E4b` 与线上默认）时，进入 `src/polymer_kb/query/reranker.py`：

1. **三段独立预算截断**（`format_rerank_document`），防止长表格正文把表头和底部脚注挤掉：
   ```text
   [Header]    ← 独立保留最多 MAX_HEADER_CHARS = 400 字符
   {header_context[:400]}
   [Body]      ← 独立保留最多 MAX_BODY_CHARS = 2300 字符
   {body_text[:2300]}
   [Footnote]  ← 独立保留最多 MAX_FOOTNOTE_CHARS = 500 字符
   {footnote_text[:500]}
   ```
2. **精排打分与稳定排序**：将最多 20 条候选送入 `gte-rerank-v2`（结果缓存于 `data/llm_cache/rerank/`），按 `(-relevance_score, original_index)` 降序稳定排序并取前 **`top_k = 5`**（API 可传 `top_k` 范围为 `1..50`）。
3. **相关性拒答门控**：在 Mode B 中，若最终 Top-1 的 `rerank_score < min_relevance_score (0.25)`，直接清空结果并置 `abstained=true, abstention_reason="low_relevance"`，拒绝强行回答库外问题。
4. **证据角色强制贴标**（`classify_evidence_role`）：
   - `chunk_kind == "property_card"` → `evidence_role = "verified_property_card"`，`can_promote_numbers_as_verified_fact = true`；
   - `block_type == "table"` → `evidence_role = "raw_table_context"`，`can_promote_numbers_as_verified_fact = false`；
   - 其他解析块（`text`/`formula`）→ `evidence_role = "literature_text"`，`can_promote_numbers_as_verified_fact = false`。

---

## 7. 仓库目录结构

```text
polymer-kb/
├── README.md                              # 本文档
├── docker-compose.yml                     # PG 16 + Milvus 2.5.4 + MinIO + etcd（含内存上限与 ./volumes 挂载）
├── pyproject.toml                         # 依赖与 ruff / pytest 配置
├── .env.example                           # 环境变量模板（真实 .env 已 gitignore）
├── docs/
│   └── PRD.md                             # 项目产品与架构设计规格书（v2.5）
├── sql/
│   └── 001_init_schema.sql                # 幂等 L1–L4 建表、CHECK 约束、逻辑 VIEW 与索引
├── src/polymer_kb/                        # 主系统源码（物理隔离：0 awr 导入）
│   ├── config.py                          # Pydantic Settings 配置加载
│   ├── domain/
│   │   ├── identity.py                    # 稳定 block_id、MinerU Schema 断言、同源 extract_exact_tokens
│   │   ├── intervals.py                   # 区间解析、±/半开拒收、统一 ε 与 intervals_intersect
│   │   ├── conditions.py                  # NULL 三分支等价与容差比对
│   │   ├── properties.py                  # 17 项核心物性词表、单位白名单与物理边界
│   │   └── standards.py                   # ISO/ASTM/UL/GB 标准族与试样码归一
│   ├── db/
│   │   ├── connection.py                  # psycopg3 连接管理
│   │   └── migrate.py                     # 幂等 SQL 迁移 CLI
│   ├── clients/
│   │   ├── dashscope.py                   # 百炼客户端（temp=0、Embedding/Rerank/Chat 本地磁盘缓存、防密钥泄露）
│   │   └── mineru.py                      # MinerU v4 Cloud API + 离线解析包缓存
│   ├── ingestion/
│   │   ├── table_grid.py                  # 二维表格网格展开、严格表头判定、按页脚注绑定
│   │   ├── table_merge.py                 # 安全跨页续表合并与无表头 safe_deferral
│   │   ├── block_builder.py               # MinerU payload → L2 ParsedBlockDraft
│   │   ├── grade_resolver.py              # 牌号收敛（防吞并对照牌号与颜色变体）
│   │   ├── extractor.py                   # qwen-plus 候选抽取
│   │   ├── verifier.py                    # 单元格-列头-角色-脚注确定性校验器
│   │   ├── conflicts.py                   # 冲突分组、专家双防线、单残留全量重检、二次扫描、改版清理
│   │   ├── review_cli.py                  # 人工复核队列 CLI（list/approve/edit-approve/reject）
│   │   └── pipeline.py                    # 单文档端到端入库 + 同事务 ready_for_index Outbox 入队
│   ├── sync/
│   │   ├── property_card.py               # 全条件属性卡渲染、UTF-8 字节与词元边界安全截断
│   │   ├── filter_builder.py              # 白名单转义 MilvusFilterBuilder 与 RetrievalFilter
│   │   ├── milvus_store.py                # Milvus 2.5.4 三路混合检索与 HNSW/BM25 建表
│   │   ├── pg_fallback.py                 # 低配本地回退检索后端（RETRIEVAL_BACKEND=pg_local_fallback）
│   │   ├── worker.py                      # 分轨串行 MilvusSyncWorker（批量向量化 + 单块隔离）
│   │   └── reconcile.py                   # 双轨对账 reconcile --check / --repair CLI
│   ├── query/
│   │   ├── models.py                      # PRD §4.5 1:1 强类型契约（MultiPropertyFilterQuery / GatedQueryResult）
│   │   ├── sql_builder.py                 # 参数化跨属性 AND SQL 构造器
│   │   ├── pg_gate.py                     # 硬门控执行、分桶、单桶回显、多源/多桶告警
│   │   ├── router.py                      # 精准三模式路由与确定性结构化解析器
│   │   ├── reranker.py                    # 表头/脚注保护截断 + 百炼 Reranker 封装
│   │   └── retriever.py                   # HybridRetriever（Mode A/B/C 与 E0–E4b 实验配置矩阵）
│   ├── api/
│   │   ├── schemas.py                     # FastAPI / FastMCP 共享 Pydantic 契约
│   │   ├── service.py                     # 共享业务服务层（懒加载默认 retriever）
│   │   └── app.py                         # FastAPI 7 端点 REST 服务
│   └── mcp/
│       └── server.py                      # FastMCP 4 个强类型薄封装工具（stdio 服务）
├── eval/                                  # 评测框架（物理隔离：0 awr 导入）
│   ├── tds_generator.py                   # 确定性开放基准 TDS PDF 生成器（输出至 gitignored data/raw_pdfs/）
│   ├── corpus_freeze.py                   # 12 PDF 语料冻结、E0 PyPDF 索引构建与 --verify-only 校验
│   ├── dev_check.py                       # Dev-only 校准脚本（硬编码拒绝读取 test_dataset_v1.jsonl）
│   ├── metrics.py                         # Layer 1–3 纯确定性指标计算器
│   └── blind_eval.py                      # E0–E4b 单次正式盲测与只读报告归档器
├── data/eval/                             # 受版本控制的锁文件与盲测归档（raw_pdfs/cache/traces 均 gitignore）
│   ├── corpus_manifest.lock.json          # 12 PDF 冻结语料锁（frozen: true, mineru_locked: true）
│   ├── dataset_hashes.lock.json           # 语料与 Dev/Test 双集 SHA-256 锁定文件
│   ├── dev_dataset.jsonl                  # 18 题独立开发校准集
│   ├── test_dataset_v1.jsonl              # 40 题独立正式盲测集
│   └── eval_report_v1_official.md         # 只读归档官方盲测报告（含 40 题逐题附录）
└── tests/                                 # 432 项单元与全量 E2E 集成测试
```

---

## 8. 安装部署与完整使用手册（CLI / FastAPI / FastMCP）

### 8.1 环境准备与初始化（Windows PowerShell）

```powershell
cd D:\codeSpace\BigModel\polymer-kb

# 1. 配置本地环境变量（填入 MINERU_API_KEY、DASHSCOPE_API_KEY 及端口）
Copy-Item .env.example .env
# 编辑 .env：若本机 19530 端口已被占用，可设置 MILVUS_PORT=19531 和 MILVUS_URI=http://127.0.0.1:19531

# 2. 拉起 Docker 基础设施（PG 16 + Milvus 2.5.4 + MinIO + etcd，数据卷均在 ./volumes/）
docker compose up -d

# 3. 创建 Python 3.12 虚拟环境并安装依赖
python -m venv .venv
.\.venv\Scripts\pip.exe install -e ".[dev]"

# 4. 执行幂等建表与逻辑 VIEW 迁移
.\.venv\Scripts\python.exe -m polymer_kb.db.migrate
```

*(若机器内存不足 16 GB，可只启动 `docker compose up -d postgres` 并在 `.env` 设置 `RETRIEVAL_BACKEND=pg_local_fallback` 切换至纯 PG 本地回退索引。)*

---

### 8.2 文档入库、复核与同步对账 CLI

```powershell
# 1. 入库单个 PDF（自动走 MinerU 缓存、抽取校验、冲突检测与单事务 Outbox 入队）
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.pipeline `
  --pdf "path\to\sample.pdf" `
  --doc-type TDS --polymer-family PA66 --manufacturer "Celanese" --grade "Zytel 70G33L"

# 2. 消费 Outbox 同步至 Milvus 2.5.4（支持批量 10 条向量化 + 串行折叠）
.\.venv\Scripts\python.exe -m polymer_kb.sync.worker --drain --json

# 3. 双轨对账检查（期望 total_diff = 0）与一键修复
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --check --json
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --repair --json

# 4. 人工复核队列 CLI（查看待审/冲突、专家批准、覆盖旧专家值、作废）
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli list --status open --json
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli approve <prop_id> --reviewer-note "verified against TDS p.1"
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli approve <new_prop_id> --reviewer-note "new revision" --supersede-existing <old_prop_id>
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli reject <prop_id> --reviewer-note "ocr outlier"
```

---

### 8.3 启动与使用 FastAPI REST 服务

```powershell
.\.venv\Scripts\uvicorn.exe polymer_kb.api.app:app --host 127.0.0.1 --port 8000
```

启动后浏览器打开 **`http://127.0.0.1:8000/docs`** 可直接交互调试。全部 **7 个端点**如下：

| 方法与路径 | 功能 | 关键返回契约 |
| :--- | :--- | :--- |
| `GET /healthz` | 存活探测（不触发 DB/Milvus 连接） | `{"status":"ok","service":"polymer-kb"}` |
| `GET /api/v1/entities/resolve` | 牌号实体消歧（支持 `query`, `polymer_family`, `manufacturer`, `limit`） | `exact_canonical` / `approved_alias` / `exact_token` 与 `relations`（防前缀截断） |
| `POST /api/v1/query/properties` | **1:1 `MultiPropertyFilterQuery`** PG 跨属性硬门控 | 单元格 `citation`、单桶完整 `conditions`、`multi_source_values`、`multi_condition_bucket_warning`、`cross_document_synthesis_warning` |
| `POST /api/v1/query` | **三模式智能路由**（Mode A / B / C 与 `experiment_id` 消融开关） | `route`、`abstained`、`gated_structured_facts`、`supplementary_context`、`mechanism_context` |
| `POST /api/v1/search/literature` | 显式 Mode B 文献/卡片混合检索（支持 `polymer_family`, `doc_type`, `grade`, `include_property_cards`, `top_k`） | 显式 `evidence_role`、`can_promote_numbers_as_verified_fact`、`rerank_score`、`channels` |
| `GET /api/v1/evidence/{block_id}` | 原文块与单元格溯源（可选 `prop_id`, `caller_scope_filter`） | 完整原文、HTML、LaTeX、`table_grid_json`、`linked_footnote_text`；放行行返 `property_fact`，未放行行仅返 `property_audit` |
| `GET /api/v1/documents/{doc_id}/revisions` | 文档历史版次审计（支持 `caller_scope_filter`） | 同 `revision_group_key` 下全部同域版次、活跃块数及按 `review_status` 分组统计 |

**调用示例（PowerShell）**：
```powershell
# Mode A 跨属性硬筛选
$body = @{
  query = "筛选干态拉伸强度不低于 190 MPa 且拉伸模量不低于 10000 MPa 的 PA66 牌号"
  top_k = 5
} | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/v1/query" `
  -ContentType "application/json; charset=utf-8" `
  -Body ([System.Text.Encoding]::UTF8.GetBytes($body)) | ConvertTo-Json -Depth 8
```

---

### 8.4 启动与接入 FastMCP 服务（4 个强类型薄封装工具）

FastMCP 服务与 FastAPI 共享同一 `PolymerKBService`，通过 stdio 暴露精确 **4 个工具**：

1. **`resolve_material_entity`**：归一化牌号、已审批别名与精确词元解析；
2. **`query_structured_properties`**：与 `MultiPropertyFilterQuery` 1:1 对应的 PG 硬门控查询；
3. **`search_literature_evidence`**：带证据角色隔离的 Mode B 混合文献检索；
4. **`get_evidence_source`**：按 `block_id`（及可选 `prop_id`）拉取原文块、表格网格与脚注。

**客户端 MCP 配置示例（Cursor / Claude Desktop / Windsurf / 其他 MCP Host）**：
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

## 9. 单次正式盲测结果（E0–E4b 七组单变量消融）

完整只读归档报告见 [`data/eval/eval_report_v1_official.md`](data/eval/eval_report_v1_official.md)（批次 `s502o-20261215T131415Z`，PG 已落库 `eval_runs` 7 条 + `eval_traces` 280 条）。

- **溯源哈希**：
  - `git_commit_sha`: `ef1b46771b11018cebe5083f94de91a2930fc465`
  - `corpus_lock_sha256`: `a205e68f82cedc4a3ec14a58da2ed797e29b21c4f0f2b45c7a82eb9001cab4a6`（12 份真实 PDF：8 篇中英文论文 + 4 份工程塑料基准 TDS，1,055 活跃块，86 条放行物性，22 张属性卡，`E0` 459 块，冻结后 0 次 MinerU 重调）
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

## 10. 测试验收、合规红线与 AWR 物理隔离

```powershell
# 代码风格检查
.\.venv\Scripts\ruff.exe check src tests eval

# 全量 432 项自动化测试（含 PRD §6.1 全部单元测试、§6.2 全链路 E2E 及 Stage 5 冻结校验）
.\.venv\Scripts\pytest.exe -q

# 校验冻结语料与线上索引 0 差异（0 MinerU 调用）
.\.venv\Scripts\python.exe -m eval.corpus_freeze --verify-only
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --check --json
```

- **版权与密钥红线**：`.gitignore` 严格屏蔽 `.env`、`volumes/`、`data/raw_pdfs/`、`data/parsed_cache/`、`data/llm_cache/`、`data/eval/eval_traces/` 及所有 `*.pdf`，严禁将商业/期刊 PDF、原文缓存或 API Key 写入版本库。
- **AWR 物理隔离**：`src/polymer_kb/` 与 `eval/` 均经 AST 静态扫描与屏蔽导入子进程测试，确认 **0 处 `awr` 导入**；即使移除或停用 AWR，主系统仍独立稳定运行无报错。
- **评测只读归档**：`eval/blind_eval.py --official` 在检测到 `data/eval/eval_report_v1_official.md` 已存在时会拒绝覆写；后续基于本轮盲测结果的优化探索请使用 `--exploratory` 输出至 `data/eval/eval_report_exploratory_post_peek.md` 或启用新评测集 `v2`。
