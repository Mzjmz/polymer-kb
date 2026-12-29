# 一份 PDF 从入库落全表到线上查询调用的全景指南

本文档系统梳理在 `polymer-kb` 中，**一份 PDF 文档（TDS 物性表 / 学术论文 / 专利）从解析入库、拆分校验、落盘全库各表、异步同步向量库，到线上 Mode A / B / C 三模式查询调用**的完整端到端流程。

---

## 1. 全景架构图

### 1.1 入库存储全链路（1 份 PDF 如何写入 PG 全表与 Milvus 双轨）

```mermaid
flowchart TB
    PDF["1 份原始 PDF 文件\n(TDS / 学术论文 / 专利)"]
    MinerU["MinerU v4 多模态解析\n(按 PDF SHA-256 永久缓存)"]
    Builder["结构感知分块 block_builder\n正文/表格/公式/脚注/标题 + 二维网格 + 绑脚注 + 算稳定 block_id"]
    Extract["LLM 结构化抽取 (qwen-plus, temp=0)\n+ 牌号防吞并收敛 (grade_resolver)"]
    Verify["4 关确定性校验 (verifier.py)\n1A 单元格/角色/牌号 | 1B 条件/脚注 | 2 词表/单位/物理边界 | 3 必填条件"]
    Conflict["跨行冲突检测 + 专家双防线 (conflicts.py)\n同条件桶 >10% 冲突锁定"]

    subgraph PG["PostgreSQL 16 (L1-L4 唯一事实真源)"]
        T_DOC["L1: raw_documents\n文档元数据 / SHA-256 / 版次 / 状态机"]
        T_BLK["L2: parsed_blocks\n全部原块 (含整张表 HTML / 二维网格 / 脚注 / bbox)"]
        T_GRD["L4: material_grades\n标准牌号主表 (唯一 grade_id)"]
        T_ALS["L4: entity_aliases & entity_relations\n审批别名 / 颜色变体与对照关系"]
        T_PROP["L3: material_properties\n所有拆行子数值 (放行 + 待审 + 冲突 + 旧版)\n外键关联 doc_id / block_id / grade_id"]
        V_SRCH["逻辑视图: v_searchable_properties\n实时过滤窗口: 仅暴露 最新 + 已审核 + 无冲突 行"]
        T_REV["L4: review_queue\n人工复核工单 (无表头 / ± / 缺条件 / 冲突)"]
        T_OUT["L4: milvus_sync_outbox\n同事务原子入队 (UPSERT / DELETE)"]
    end

    Worker["后台同步器 MilvusSyncWorker\n按 chunk_id 串行折叠 + text-embedding-v3 (1024维)"]

    subgraph Milvus["Milvus 2.5.4 (L5 派生向量检索库: polymer_knowledge_chunks)"]
        M_T1["Track 1: parsed_chunk\nchunk_id == block_id (同 ID 联动)\n所有活跃原文块 + 完整原表 (表头/表体/脚注三段)"]
        M_T2["Track 2: property_card\nchunk_id = card_grade_doc\n仅聚合视图里放行的干净数值生成材料简历卡"]
    end

    PDF --> T_DOC
    PDF --> MinerU --> Builder --> T_BLK
    Builder --> Extract
    Extract --> T_GRD
    Extract --> T_ALS
    Extract --> Verify --> Conflict
    Conflict --> T_PROP
    Conflict -- "未通过 / 冲突 / 无表头" --> T_REV
    T_PROP --> V_SRCH

    T_DOC & T_BLK & T_PROP -- "同事务置 ready_for_index" --> T_OUT
    T_OUT --> Worker
    T_BLK -. "读原块" .-> Worker
    V_SRCH -. "实时重建干净卡" .-> Worker
    Worker --> M_T1
    Worker --> M_T2
```

### 1.2 线上查询全链路（Mode A / B / C 分别如何调用各表与索引）

```mermaid
flowchart LR
    Q["用户提问"] --> Route["route_query() 纯规则分类\n(router.py)"]

    Route -- "Mode A (纯查数/筛牌号)" --> ParseA["正则解析 -> 失败则 llm_parser\n-> Pydantic 严格校验"]
    Route -- "Mode C (既查数又问机理)" --> ParseC["正则解析 -> 失败则 llm_parser\n-> Pydantic 严格校验"]
    Route -- "Mode B (纯机理问答)" --> MilvusB

    ParseA --> PGA["查 PG: v_searchable_properties\n+ entity_aliases\n参数化 SQL 交集硬门控"]
    PGA -- "解析失败 / 空交集" --> AbstA["直接拒答\n(0 次 Milvus)"]
    PGA -- "命中" --> ResA["纯代码渲染 PG 数字\n(0 次聊天 LLM)"]
    PGA -. "默认开启: 取命中 block_id 白名单" .-> SuppA["查 Milvus Track 1\nchunk_id in allowed_block_ids\n回捞完整原表与脚注"]

    ParseC --> PGC["先查 PG: v_searchable_properties\n+ entity_aliases\n前置硬门控"]
    PGC -- "解析失败 / 空交集" --> AbstC["整题直接拒答\n(0 次 Milvus)"]
    PGC -- "命中" --> Part1["上半段: 纯代码渲染 PG 数字\n(+ 白名单回捞原表)"]
    PGC -- "命中后另起独立轨" --> MilvusC["查 Milvus Track 1 + Track 2\n三路召回 + RRF + 去噪 + Rerank"]
    MilvusC --> LLMC["下半段: 双 LLM\n合成(answer-v3) + 审稿(answer-verify-v1)"]

    MilvusB["查 Milvus Track 1 + Track 2\n三路召回(dense/bm25/exact)\n+ RRF + 去噪 + Rerank"]
    MilvusB -- "无命中 / Top-1 < 0.25" --> AbstB["低相关性拒答"]
    MilvusB -- "命中" --> LLMB["双 LLM\n合成(answer-v3) + 审稿(answer-verify-v1)"]
```

---

## 2. 一张原表从 MinerU 解析到最终落盘的变形过程（真实例子）

以项目内置样例 `tds_pa66_zytel_70g33l.pdf`（`doc_id = doc_ad97454d247b`）第 1 页物性对比表为例。

### 2.1 PDF 第 1 页原表原貌

| Property | Test Standard | Condition | Zytel 70G33L | Zytel 70G30HSL | Unit |
| :--- | :--- | :--- | :---: | :---: | :---: |
| Tensile Strength | ISO 527-2/1A | Dry, 23 °C `1)` | **195** | **180** | MPa |
| Tensile Strength | ISO 527-2/1A | Conditioned, 23 °C, 50% RH `2)` | 135 | 122 | MPa |

表底脚注：
- `1) Dry as molded, 23 °C`
- `2) Conditioned, 23 °C, 50% RH`

### 2.2 第 1 站：MinerU 原始解析与结构感知分块

- MinerU v4 将 PDF 解析为 `content_list` / `middle.json` 并按 PDF SHA-256 永久缓存至 `data/parsed_cache/`。
- `block_builder.py` 直接过滤页眉、页脚、页码、装饰图片和旁注，仅保留 5 种合法 `block_type`：
  - `text`（正文段落）、`table`（整张表格）、`formula`（独立公式）、`footnote`（脚注）、`heading`（标题，同时维护章节路径 `section_path`）。
- **核心原则**：整张表格原子成块，绝不按固定字数切碎。

### 2.3 第 2 站：二维网格化、脚注绑定、续表合并与稳定 `block_id`

1. **二维网格化与脚注绑定（`table_grid.py`）**：
   - 将表格 HTML（含 `rowspan`/`colspan` 合并单元格）拉平展开为二维数组 `table_grid_json`，每个单元格自带 `text`、`row_headers`、`col_headers`、`footnote_markers`；
   - 严格判定 `has_valid_header`（防止把无表头数据行误判为表头）；
   - 按页内垂直位置与标记交集，将表底脚注绑定到 `table_grid_json["footnote_map"]` 与 `linked_footnote_text`。
2. **安全跨页续表合并（`table_merge.py`）**：
   - 仅在无章节/新表题隔断、有效列数一致且次页带显式续表词（`continued`/`cont.`/`续表`）时合并成同一张表；
   - 未合并的无表头断表整表标记 `headerless_table_unmerged`（`is_safe_deferral=true`），不送 LLM 自动放行。
3. **计算内容 + 位置指纹的稳定 `block_id`（`domain/identity.py`）**：
   - 公式：`{doc_id}_p{page_no}_{block_type}_{sha256(规范化文本 | 量化坐标)[:12]}`
   - **量化坐标算法（`quantize_bbox`）**：先将 `[x0, y0, x1, y1]` 除以页面宽高归一化到 `[0, 1]`，再按步长 `grid = 0.02` 吸合到整数格点 `floor(v / 0.02 + 0.5)`，拼成 `p{page}:{sx0},{sy0},{sx1},{sy1}`。
     - 例：第 1 页 `1000 × 1000` 上坐标 `[73, 145, 959, 304]` → 归一化 `[0.073, 0.145, 0.959, 0.304]` → 量化为 `p1:4,7,48,15`。即使重解析时坐标轻微抖动 1~2 像素，仍落入同一格点，`block_id` 保持稳定。
   - **唯一性保障**：同文档不同表的页码、文本与位置均不同，12 位哈希各不相同；极端完全重合时由 `assign_block_ids()` 自动追加 `_c1`、`_c2` 后缀。
   - 本例生成的父表 ID：**`doc_ad97454d247b_p1_table_55caaaa3399b`**。

### 2.4 第 3 站：抽取、4 关确定性校验与跨行冲突检测

- **LLM 候选抽取（`extractor.py`）**：对合法表格块调用 `qwen-plus`（`temperature=0`，结果本地永久缓存；宽表按 `max_cells_per_call=30` 自动拆批）。
- **4 关确定性代码校验（`verifier.py`）**：
  - **`1A`（坐标、原文对齐与表头一致性）**：核验 `(source_row_idx, source_col_idx)` 合法、`raw_value_str` 精确出现在该单元格内（防偷丢 `±` 或括号区间）、角色 `value_role`（`typical`/`nominal`/`min`/`max`/`unspecified`）、干湿态 `condition_state`、以及牌号防吞并收敛（如 `Zytel 70G30HSL` 保持独立 `grade_id`，绝不并入 `Zytel 70G33L`）。
  - **`1B`（条件白名单与专属脚注隔离）**：温度、湿度、载荷、厚度、频率、干湿态、测试标准均需在 `单元格 / 行头 / 列头 / 专属脚注 / 同行元数据列` 中找到原文证据并写入 `condition_provenance_json`；串抄无关脚注报 `unrelated_footnote_leak`，仅在表题中出现报 `table_caption_condition_deferred`（安全降级），无依据报 `ungrounded_condition`。
  - **`2`（词表、区间、单位换算与物理边界）**：校验 17 项标准物性词表、解析数学区间（显式拒收 `±` 与有界半开区间如 `(100, 200]`）、按白名单换算 SI 单位（拒收不可换算量纲及缺倍率 CTE）、校验物理上下限。
  - **`3`（高风险物性必填条件）**：`hdt` 必带载荷 `condition_load_mpa`，`ul94_rating` 必带厚度 `condition_thickness_mm`，`dielectric_constant` 必带频率 `condition_frequency_hz`。
- **跨行冲突检测与专家双防线（`conflicts.py`）**：
  - 同一 `(grade_id, property_name_std, value_role_bucket)` 且测试条件等价的桶内，若区间不相交且中心相对差 `> 10%`（或开/半开不相交、枚举不等），整组置 `conflict` 进入 `review_queue`；自动抽取绝不降级已有 `expert_verified` 专家行。

### 2.5 第 4 站：最终落盘的 3 个核心位置与存储思路

1. **PG L2 `parsed_blocks`（1 张表 = 1 行“父档案”）**：
   - 存 `block_id = doc_ad97454d247b_p1_table_55caaaa3399b`、`content_text`、`content_html`、`table_grid_json`、`linked_footnote_text`、`bbox`。
2. **PG L3 `material_properties`（1 个单元格数值 = 1 行“子事实”）**：
   - 如 `Zytel 70G33L | tensile_strength | [195, 195] MPa | dry, 23°C | block_id=doc_ad97454d247b_p1_table_55caaaa3399b | row=1, col=3`。
   - 审核通过且无冲突的最新版行实时暴露在逻辑视图 **`v_searchable_properties`** 中。
3. **Milvus `polymer_knowledge_chunks`（通过 `milvus_sync_outbox` 同事务入队、后台 Worker 异步同步）**：
   - **Track 1 `parsed_chunk`（完整原表副本）**：主键 **`chunk_id == block_id`**（`doc_...`），分三段存储 `header_context`（表题+表头）、`body_text`（完整表体）、`footnote_text`（表底脚注），并建 `dense_vector`（1024 维 HNSW）+ `sparse_bm25`（中文 BM25）+ `sparse_exact`（`whitespace` 精确代号 BM25）。
   - **Track 2 `property_card`（干净材料简历卡）**：主键 `chunk_id = card_{grade_id}_{doc_id}`（`card_...`），实时聚合 `v_searchable_properties` 中单个牌号的全部放行行，不混对照牌号与待审脏数。

> **核心存储思路一句话总结**：**「逻辑父子分离 + 双库同 `block_id` 联动 + 三段式保护」**——PG L3 负责对子事实做 0 误差数学过滤，PG L2 与 Milvus Track 1 整表原子保留表头与脚注；两者共用 `block_id`，让 PG 命中后能凭白名单一步精准回捞完整原表，同时 Rerank 按 `Header(400) / Body(2300) / Footnote(500)` 截断永不丢失表头和脚注条件。

---

## 3. 全库存储表清单（存什么 / 怎么写 / 查询怎么调）

| 存储位置 | 表 / 视图 / 轨道名 | 存什么 | 入库怎么写 | 线上查询怎么调 |
| :--- | :--- | :--- | :--- | :--- |
| **PG (L1)** | `raw_documents` | PDF 文件名、SHA-256、版次链、17 族分类、`parse_status`、`scope_tag` | 每份 PDF 写 1 行；改版时旧版置 `is_latest_revision=FALSE` | 视图自动 JOIN；按可见域/最新版过滤；文档版次历史查询 |
| **PG (L2)** | `parsed_blocks` | 段落/表格/公式/脚注/标题原块、表格 HTML、`table_grid_json`、`linked_footnote_text`、`bbox` | MinerU 解析加工后批量落库；每块分配稳定 `block_id` | 供同步 Worker 建 Milvus 原文块；人工复核与证据溯源回看原表 |
| **PG (L3)** | `material_properties` | 拆行后的每条物性数值（SI 区间、全测试条件、行列坐标、审核/冲突状态、四关报告） | LLM 抽取 → 4 关校验 → 冲突检测后落库 | **线上严禁直查底表**（含未审核/冲突数据），仅后台管理与复核 CLI 修改 |
| **PG (视图)** | **`v_searchable_properties`** | 实时过滤窗：只含最新 + `auto_approved/approved` + 无冲突行（联表带出牌号、大类、厂商、可见域） | 逻辑 `VIEW` 不占存储，底层一改毫秒级生效 | **Mode A / C 硬门控唯一查询入口**；Worker 实时聚合 `property_card` |
| **PG (L4)** | `material_grades` | 唯一标准牌号（如 `Zytel 70G33L`）、基础型号、颜色后缀、精确词元 | `grade_resolver` 按防吞并规则收敛建档 | 视图 JOIN；牌号查询 API |
| **PG (L4)** | `entity_aliases` / `entity_relations` | 已审批牌号别名、颜色变体/对照牌号关系 | 入库记录关系；审批别名人工登记 | SQL 硬门控查牌号别名；构建 `extract_exact_tokens` 词典 |
| **PG (L4)** | `review_queue` | 未过 4 关、无表头表、抽取失败降级、同桶冲突工单 | 校验/冲突拦截时写入；审核员通过 `review_cli` 批准/驳回闭环 | 人工复核运维使用，线上查询不读 |
| **PG (L4)** | `milvus_sync_outbox` | 待同步给 Milvus 的 `UPSERT`/`DELETE` 事件队列（递增 `seq_id`） | 文档就绪、人工审批、改版时在**同一 PG 事务**写入 | 后台 `MilvusSyncWorker` 异步消费，线上查询不读 |
| **PG (L4 评测)** | `eval_runs` / `eval_traces` | 消融实验批次哈希与逐题轨迹明细 | 仅运行离线盲测脚本 `eval/blind_eval.py` 时写入 | 仅离线评测归档使用，不参与日常入库与线上查询 |
| **Milvus (L5)** | `polymer_knowledge_chunks` (**Track 1 `parsed_chunk`**) | 活跃原文块 + 完整原表（`chunk_id == block_id`，表头/表体/脚注三段 + 三路索引） | Worker 读 PG `parsed_blocks` 向量化写入 | **Mode B / C** 机理三路检索；**Mode A / C** 按 `allowed_block_ids` 白名单回捞原表 |
| **Milvus (L5)** | `polymer_knowledge_chunks` (**Track 2 `property_card`**) | 按 `(grade_id, doc_id)` 聚合的干净全条件物性简历卡（`chunk_id = card_...`） | Worker 实时读 PG `v_searchable_properties` 重建并向量化写入 | **Mode B / C** 三路检索一起召回，提升模糊选材/查表召回率 |

---

## 4. 线上三模式查询调用机制速览

### 4.1 入口分类（`router.py: route_query`）
- **纯确定性规则分类（不调 LLM）**：
  - 判断是否含**机理意图**（为什么 / 机理 / 原因 / 如何提高 / 影响规律 / why / mechanism / how does...）；
  - 判断是否命中 **Mode A 触发信号**（三选一，单出现物性名不触发）：比较符或区间词、阻燃枚举或带单位数值、明确筛选/查询具体牌号；
  - 组合输出：未触发 Mode A → **Mode B**；触发且无机理 → **Mode A**；触发且有机理 → **Mode C**。

### 4.2 三模式执行差异对比

| 环节 | Mode A（纯查数 / 筛牌号） | Mode B（纯机理 / 文献问答） | Mode C（既查数又问机理） |
| :--- | :--- | :--- | :--- |
| **查询解析** | 正则解析 → 失败则 `qwen-plus` (`llm_parser`) 兜底 → **Pydantic 严格校验**（17 项词表、枚举、区间自洽、非负容差）；库外树脂直接拒答 `unsupported_polymer_family` | 无需结构化解析 | 同 Mode A |
| **PG 硬门控** | ✅ 必跑：参数化 SQL 查 `v_searchable_properties` + `entity_aliases`，默认按同文档 `(grade_id, doc_id)` 求多条件交集；空交集直接拒答（0 次 Milvus） | ❌ 不跑 | ✅ **前置必跑**（一票否决：解析失败或空交集直接整题拒答，0 次 Milvus） |
| **原表白名单回捞** | 命中后实时取 `allowed_block_ids = sorted({fact.block_id})`；Milvus 前置 `chunk_id in 白名单` + Python 二次校验，仅回捞原表与脚注至 `supplementary_context`（标为 `raw_table_context`，可关闭） | ❌ 不适用 | 同 Mode A |
| **Milvus 三路混合检索** | ❌ 不跑全库机理检索 | ✅ 唯一主轨：`dense`（1024 维语义）+ `sparse_bm25`（中文关键词）+ `sparse_exact`（空格精确代号）各召回 20 → `RRFRanker(k=60)` → 过滤论文噪声 → 三段保护截断 + `gte-rerank-v2` 精排 Top-5（Top-1 `< 0.25` 拒答） | ✅ PG 通过后**另起独立轨道**跑同一套三路 + RRF + 去噪 + Rerank，结果单放 `mechanism_context`（**不与 PG 混排 RRF**；机理轨无结果时 PG 数字仍照常返回） |
| **`/api/v1/answer` 生成** | 纯代码确定性渲染 `gated_structured_facts`（**0 次聊天 LLM**） | 双 LLM：`qwen-plus` 合成草稿（`answer-v3`，句句挂坐标）→ 独立 `qwen-plus` 审稿核查（`answer-verify-v1`） | **物理分两段**：上半段纯代码渲染 PG 事实 + 下半段双 LLM 合成与核查机理 |

---

## 5. 对应核心源码索引

- **入库解析与分块**：
  - `src/polymer_kb/domain/identity.py`（稳定 `block_id`、量化坐标 `quantize_bbox`、精确词元 `extract_exact_tokens`）
  - `src/polymer_kb/ingestion/block_builder.py`（MinerU 产物转 L2 版面块）
  - `src/polymer_kb/ingestion/table_grid.py`（二维表格网格、有效表头判定、页内脚注绑定）
  - `src/polymer_kb/ingestion/table_merge.py`（安全跨页续表合并与无表头降级）
- **抽取、校验、冲突与入库事务**：
  - `src/polymer_kb/ingestion/extractor.py`（`qwen-plus` 候选抽取与宽表分片）
  - `src/polymer_kb/ingestion/grade_resolver.py`（牌号防吞并收敛）
  - `src/polymer_kb/ingestion/verifier.py`（`1A` / `1B` / `2` / `3` 四关确定性校验器）
  - `src/polymer_kb/ingestion/conflicts.py`（跨行冲突检测、专家双防线与改版清理）
  - `src/polymer_kb/ingestion/pipeline.py`（单文档端到端入库与同事务 Outbox 入队）
- **数据库 Schema 与 Milvus 同步**：
  - `sql/001_init_schema.sql`、`sql/002_expand_polymer_families.sql`（L1–L4 建表、约束与 `v_searchable_properties` 视图）
  - `src/polymer_kb/sync/property_card.py`（`parsed_chunk` 三段组装与 `property_card` 渲染）
  - `src/polymer_kb/sync/worker.py`、`src/polymer_kb/sync/milvus_store.py`（Outbox 串行同步器与三路混合索引）
- **线上路由、门控、检索与回答**：
  - `src/polymer_kb/query/router.py`（三模式分类 `route_query`、正则 + `llm_parser` 解析）
  - `src/polymer_kb/query/models.py`（Pydantic 强类型查询与结果契约）
  - `src/polymer_kb/query/sql_builder.py`、`src/polymer_kb/query/pg_gate.py`（参数化 SQL 交集硬门控与分桶）
  - `src/polymer_kb/query/retriever.py`、`src/polymer_kb/query/reranker.py`（Mode A/B/C 编排、白名单回捞、去噪与保护截断精排）
  - `src/polymer_kb/query/answerer.py`（Mode A 代码渲染与 Mode B/C 双 LLM 合成核查）
