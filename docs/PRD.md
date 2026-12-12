# PRD：面向高分子材料 TDS 与科技文献的多模态解析与混合检索知识底座（Local MVP 工程规格合同）

> **文档版本**：v2.5（建库级最终工程规格合同，无时间排期）  
> **项目主目录**：`D:\codeSpace\BigModel\polymer-kb`（代码、缓存、虚拟环境与 Docker 持久化卷全落盘 D 盘）  
> **项目管理**：AWR v0.8.1（与业务代码物理隔离，仅管研发状态与交付证据；AWR 异常不影响主系统运行）  
> **核心存储引擎**：**PostgreSQL 16**（L1–L4 唯一事实源 + 行级/跨属性硬门控） + **Milvus Standalone 2.5+**（L5 混合检索层）  
> **解析与模型栈**：**MinerU v4 API / 离线包**（契约断言 + 冻结缓存不可重解析） + **阿里云百炼 DashScope**（`temperature=0` + 确定性缓存）

---

## 1. 问题定义、MVP 范围与本轮边界

### 1.1 核心痛点
面向高分子与电子封装材料（**PA66、PC、环氧树脂体系**）的公开厂商物性表（TDS）与开放获取学术论文，解决四个可量化验证的检索与抽取失效问题：
1. **跨页表格与脚注测试条件断裂**：TDS 表格常跨页断开，且干湿态（`DAM` / `Cond.`）、数值角色（`Min / Typ / Max`）、试样代号（`1A / 1B`）、温湿度（`23℃/50%RH`）、载荷（`0.45 / 1.80 MPa`）、厚度（`0.8 / 1.6 mm`）、频率（`1 kHz / 1 MHz`）位于列头或页底脚注，常规切片丢失“数值 ↔ 牌号 ↔ 角色 ↔ 条件”绑定。
2. **多标准、多单位与不可比量纲混用**：ISO/ASTM 与公英制混排，且部分物理量（如 Izod `J/m` vs Charpy/Izod `kJ/m²`）因试样几何依赖**不可跨量纲换算**；CTE 的 `10⁻⁵/K` 与 `10⁻⁶/K` 易发生 10 倍错抽。
3. **纯向量检索在精确牌号、单/跨属性数值区间与多条件筛选中失效**：纯语义相似度无法执行同文档跨属性交集硬约束（如 `HDT(1.8 MPa) ≥ 220℃ AND UL94(0.8 mm) = V-0`），且易混淆相近牌号（如 `70G33L` vs `70G30HSL`）。
4. **信任边界模糊与幻觉无溯源**：原文事实、模型抽取、待审/冲突记录混查；无达标记录时易被无关向量段落污染进而编造数值。

### 1.2 本轮必做验收范围（In-Scope）与显式延后项（Deferred）

| 维度 | 本轮 MVP 必做验收（Core Scope） | 显式延后 / 本轮不做（Deferred / Out-of-Scope） |
| :--- | :--- | :--- |
| **数据底座与门控** | PostgreSQL L1–L4 + 稳定 `block_id` + 数据库级 `CHECK` 状态矩阵 + **PG 单属性与同文档跨属性 AND 行级硬门控** | 多租户登录鉴权（RBAC）、实时分布式爬虫 |
| **多模态解析与抽取** | MinerU v4 契约缓存解析 + 显式续表合并（无表头未合并表整表 `safe_deferral`）+ 单元格-列头-专属脚注绑定 + `value_role` + 不可换算/`±`/有界半开区间拒收 + 不吞对照牌号的 `grade_id` 收敛 + CLI 复核 | 自研 OCR / 微调抽取模型 / React 管理后台 |
| **混合检索与同步** | Milvus 2.5+（Dense + BM25 + 单一函数同源 `exact_tokens`）+ 单事务入队且按 `chunk_kind` 分轨的串行 Outbox 同步与对账 + 表头脚注保护截断 Reranker | K8s 分布式 Milvus Cluster |
| **API 与薄封装 MCP** | FastAPI REST + FastMCP 4 个强类型薄封装工具（跨属性 AND、单桶完整回显条件、同桶多源全列、多桶分桶告警） | 复杂多轮自主规划 Agent 产品前端 |
| **评测范围** | **Layer 1（解析/抽取）+ Layer 2（检索）+ Layer 3（生成/引用/拒答）**，冻结语料、Dev/Test 隔离、Test 单次盲测只读归档、**E0–E4b（7 组严格单变量）**消融、逐题附录 | **Layer 4（Agent 轨迹指标）在独立路由器冻结前不纳入本轮 DoD**（预留规格见第 5.4 节） |

---

## 2. 系统架构、资源基线与合规红线

### 2.1 系统架构与数据流

```mermaid
flowchart TD
    PDF["公开材料 PDF (仅限合法公开文档)"] --> L1["L1 Raw Layer (PG SHA-256去重 + 版次管理)"]
    L1 --> MinerU["MinerU v4 API / 离线包 (Schema断言 + 冻结缓存)"]
    MinerU --> Grid["二维表格矩阵 + 显式续表合并 + 无表头表整表safe_deferral"]
    Grid --> L2["L2 Parsed Layer (PG 稳定哈希 block_id)"]

    L2 --> LLMExt["百炼 LLM 抽取 (temperature=0 + 缓存) + 牌号归一(禁吞对照牌号)"]
    LLMExt --> Verifier["确定性校验器 (单元格列头角色+专属脚注 / 单位SI与±/半开拒收 / 冲突含专家行)"]
    Verifier -- "全通过且无冲突" --> L3["L3 Structured Layer (auto_approved)"]
    Verifier -- "任一失败 / 冲突 / safe_deferral" --> ReviewQ["人工复核队列 (pending_review / conflict)"]
    ReviewQ -- "CLI 专家裁决 (批准前查专家冲突)" --> L3

    L3 --> L4["L4 Derived Layer (实体别名 + 标准号族与试样代号)"]
    L2 --> ReadyTx["单事务置 ready_for_index 并统一写入 milvus_sync_outbox"]
    L3 --> ReadyTx
    ReadyTx --> SyncW["MilvusSyncWorker (按 chunk_kind 分轨 + chunk_id 串行最新态)"]
    SyncW --> L5["L5 Milvus 2.5+ (Dense + BM25 + exact_tokens + footnote_text)"]

    Q["查询请求"] --> ParseQ["实体消歧与路由 (比较符/带单位数/阻燃/筛查牌号走模式A; 纯机理走模式B)"]
    ParseQ -- "模式A: 结构化约束 / 跨属性 AND" --> GatePG["PG 硬门控 (先滤实体再按 (grade_id,doc_id) 交集 -> G_rows)"]
    GatePG -- "交集 G_rows 为空" --> Abstain["直接结构化拒答 (禁止向量放行)"]
    GatePG -- "交集 G_rows 非空" --> RenderG["事实 100% 从 G_rows 渲染 + 单元格主引用 + 同桶多源全列"]
    GatePG -- "需补充上下文" --> ScopedM["Milvus 仅在 chunk_id in G_rows.block_ids 内取证"]
    ParseQ -- "模式B: 纯机理 / 趋势 / 文献问答" --> FullM["Milvus BM25 + exact_tokens + Dense + RRF (角色隔离表块与全条件卡片)"]

    ScopedM --> Rerank["Reranker 精排 (保护表头与脚注截断)"]
    FullM --> Rerank
    RenderG --> API["FastAPI + FastMCP 薄封装工具"]
    Rerank --> API
```

### 2.2 本机资源基线与低配降级底线
- **当前开发机实测基线**：Windows + Python 3.12.1 + Docker 29.7.2 + **63.9 GB 物理内存**（无独立 NVIDIA GPU）。
- **容器内存上限钉死（`docker-compose.yml`）**：`milvus-standalone: 4G`、`minio: 1G`、`etcd: 512M`、`postgres: 1G`（合计约 `6.5 GB`），持久化卷全部 bind mount 到 `D:\codeSpace\BigModel\polymer-kb\volumes\`。
- **低配机器降级底线**：启用 Milvus 建议宿主机内存 **≥ 16 GB（分配 Docker ≥ 8 GB）**；若低配机器无法拉起 Milvus，支持 `RETRIEVAL_BACKEND=pg_local_fallback`（**PG L1–L4 与行级/跨属性硬门控 100% 不变**，L5 降级为进程内 `rank_bm25` + 本地轻量稠密索引）。

### 2.3 版权、数据出域与开源仓库提交红线
- **数据出域声明**：MinerU 云端 API 与阿里云百炼 API 会将文档/文本发送至外部服务，**严禁输入企业内部/涉密/未公开 TDS**。
- **公开仓库 `.gitignore` 红线**：严禁提交受商业版权保护的厂商原 PDF、含商业文档大段全文的 `parsed_cache/`、以及含大段原文摘录的 `eval_traces`；公开仓仅提交代码、`sources.csv`（公开 URL + SHA-256 + 元数据）、OA/CC-BY 或脱敏合成测试 Fixture、以及脱敏聚合与逐题审计报告。

### 2.4 AWR 故障解耦边界
- **AWR（v0.8.1）仅作研发期状态管理与交付审计层**；`src/polymer_kb/` 与 `eval/` 严禁 import 或依赖 AWR，AWR 故障不阻塞任何入库、同步、检索与评测功能。

---

## 3. 五层数据底座与形式化约束（Schema Contract）

### 3.1 稳定 `block_id` 与解析冻结铁律
- **稳定键公式**：
  - `norm_text` = 对核心内容（`content_html` / `content_latex` / `content_text`）折叠空白并去首尾空格；
  - `bbox_bucket` = 页面归一化坐标 `[x0/W, y0/H, x1/W, y1/H]` 量化至 `0.02` 网格；
  - **`block_id = f"{doc_id}_p{page_no}_{block_type}_{sha256(norm_text + '|' + bbox_bucket)[:12]}"`**（仅当同页同网格文本碰撞时加 `_c{n}`）。阅读顺序存入非主键列 `reading_order_idx`。
- **解析指纹与冻结禁重解析**：`parser_fingerprint = f"{model_version}:{json_schema_signature[:8]}"` 仅钉住输出 JSON 字段拓扑签名，**无法钉住云端 VLM 模型权重静默升级**；铁律：**语料一旦冻结（生成 `corpus_manifest.lock.json`），严禁对已冻结文档重新调用 MinerU 云端 API 或更换 `parser_fingerprint` 重解析**，全量复现与评测只准读取本地冻结缓存。

### 3.2 L1–L4 PostgreSQL 核心表结构与可执行 `CHECK` 约束

#### L1：`raw_documents`
| 字段名 | 类型 | 约束 / 说明 |
| :--- | :--- | :--- |
| `doc_id` | `VARCHAR(64)` | PK |
| `sha256` | `CHAR(64)` | **UNIQUE NOT NULL**（物理去重） |
| `revision_group_key` | `VARCHAR(128)` | 逻辑文档族键（如 `dupont_zytel_70g33l_tds`），识别同牌号 TDS 改版 |
| `doc_revision` | `VARCHAR(32)` | 版次或发布日期（如 `2024-03`） |
| `is_latest_revision` | `BOOLEAN` | **DEFAULT TRUE**；同组摄入新版时，事务内将旧版及关联 L3 行置为 `FALSE` / `superseded` |
| `doc_type` | `VARCHAR(20)` | `TDS` / `PAPER` / `PATENT` |
| `polymer_family` | `VARCHAR(32)` | `PA66` / `PC` / `EPOXY` / `MULTI` |
| `manufacturer` | `VARCHAR(100)` | 厂商或出版源 |
| `scope_tag` | `VARCHAR(32)` | 数据作用域标签，默认 `public`（由调用方传入过滤条件，本轮不做鉴权验收） |
| `parser_fingerprint` | `VARCHAR(64)` | 解析器版本 + 输出 JSON 字段拓扑签名 |
| `parse_status` | `VARCHAR(20)` | 单向状态：`pending` → `parsed` → `extracted` → **`ready_for_index`**（PG 入库全完成并同事务入队 Outbox） / `failed` |
| `milvus_synced_at` | `TIMESTAMPTZ` | 最近一次全量同步至 Milvus 完成时间 |

#### L2：`parsed_blocks`
| 字段名 | 类型 | 约束 / 说明 |
| :--- | :--- | :--- |
| `block_id` | `VARCHAR(110)` | **PK（稳定内容哈希键）** |
| `doc_id` | `VARCHAR(64)` | FK -> `raw_documents.doc_id` |
| `parser_run_id` / `is_active_parse` | `VARCHAR` / `BOOL` | 解析批次 ID / 活跃标记（DEFAULT TRUE） |
| `page_no` / `page_span` / `reading_order_idx` | `INT`/`JSONB`/`INT` | 起始页码（1-based）、跨页数组、当次阅读顺序（非主键） |
| `block_type` | `VARCHAR(20)` | `text` / `table` / `formula` / `footnote` / `heading` |
| `section_path` / `bbox` | `TEXT` / `JSONB` | 章节面包屑 / `[{"page": 1, "coords": [x0, y0, x1, y1], "page_size": [w, h]}]` |
| `content_text` / `content_html` / `content_latex` | `TEXT` | 纯文本、合并后 HTML `<table>`、LaTeX 公式 |
| `table_grid_json` | `JSONB` | **表格块必填**：含 `has_valid_header: bool`、`cells[row][col] {text, row_headers, col_headers, footnote_markers}` 与 `footnote_map: {marker: text}` |
| `linked_footnote_ids` / `linked_footnote_text` | `JSONB` / `TEXT` | 经空间归属 + 标记交集绑定后的脚注引用与全文（同步至 Milvus `footnote_text`） |
| `is_cross_page_merged` / `merge_audit_json` | `BOOL` / `JSONB` | 是否续表合并及合并依据审计记录 |
| `content_hash` | `CHAR(64)` | 完整内容 SHA-256（LLM 抽取缓存键组成） |

#### L3：`material_properties`
| 字段名 | 类型 | 约束 / 说明 |
| :--- | :--- | :--- |
| `prop_id` | `VARCHAR(64)` | PK |
| `doc_id` / `block_id` / `grade_id` | `VARCHAR` | FK 分别指向 L1 / L2 / L4（`grade_id` 按 4.2 节收敛且严禁吞并对照牌号） |
| `property_category` / `property_name_std` / `property_name_raw` | `VARCHAR` | 属性分类、标准属性名（3.5 节词表）、原文属性名 |
| `value_role` | `VARCHAR(20)` | `typical` / `nominal` / `min` / `max` / `unspecified`（无 Min/Max/Typ 标注单值列归 `typical`；`nominal` 与 `typical` 同桶；`unspecified` 仅用于列头矛盾并强制入复核） |
| `raw_value_str` / `raw_unit` | `VARCHAR` | 原始提取串与原始单位 |
| `value_relation` | `VARCHAR(30)` | `exact` / `range_closed` / `gt` / `gte` / `lt` / `lte` / `approx` / `enum` / `plus_minus_unsupported` / `bounded_open_unsupported` |
| `si_lower` / `si_lower_inclusive` / `si_upper` / `si_upper_inclusive` | `DOUBLE`/`BOOL` | SI 归一化区间上下界及闭合标记 |
| `is_approximate` / `si_unit` / `enum_value_std` | `BOOL`/`VARCHAR`/`VARCHAR` | 近似标记 / 标准目标单位 / 枚举标准化值 |
| `test_standard_raw` / `test_standard_family` / `specimen_code` | `VARCHAR` | 原文标准号、主标准族（如 `ISO 527`）、可空试样代号（如 `1A`/`1B`） |
| `condition_state` | `VARCHAR(20)` | `dry` / `conditioned` / `unspecified` |
| `condition_temp_c` / `condition_humidity_pct` / `condition_frequency_hz` / `condition_thickness_mm` / `condition_load_mpa` | `DOUBLE` | 可空测试条件（**严禁将 NULL 填 0**） |
| `condition_extra_json` | `JSONB` | 其余长尾条件（速率、固化工艺、MD/TD 方向） |
| `source_row_idx` / `source_col_idx` | `INTEGER` | **表格抽取必填**：对应 `table_grid_json` 精确坐标 |
| `bound_col_header` / `bound_footnote_markers` / `condition_provenance_json` | `TEXT`/`JSONB` | 绑定列头、本格专属脚注标号与每项条件的白名单来源 |
| `evidence_quote` / `evidence_page` / `evidence_bbox` | `TEXT`/`INT`/`JSONB` | **单元格级**精确原文摘录与视觉坐标（主引用） |
| `trust_level` | `VARCHAR(20)` | `model_extracted` / `expert_verified` / `raw_fact`（本轮 LLM 抽取赋 `model_extracted`，人工审核升级 `expert_verified`；`raw_fact` 为无 LLM 参与的结构化直录保留枚举，**本轮不参与任何路由**） |
| `review_status` | `VARCHAR(20)` | `auto_approved` / `approved` / `pending_review` / `conflict` / `rejected` / `superseded` |
| `conflict_group_id` / `is_latest_revision` | `VARCHAR`/`BOOL` | 未裁决冲突组 ID / 最新版次标记 |
| `verifier_report_json` / `llm_self_note` / `extraction_meta_json` | `JSONB`/`TEXT`/`JSONB` | 确定性校验明细、模型备注（不参与排序）、模型/Prompt 快照 |

#### 可直接落库的 PostgreSQL `CHECK` 约束与普通逻辑 `VIEW`
```sql
ALTER TABLE material_properties
ADD CONSTRAINT chk_mp_si_bounds_order
  CHECK (si_lower IS NULL OR si_upper IS NULL OR si_lower <= si_upper),

ADD CONSTRAINT chk_mp_state_trust_matrix CHECK (
  (review_status = 'auto_approved'
    AND trust_level IN ('model_extracted', 'raw_fact')
    AND conflict_group_id IS NULL
    AND value_role <> 'unspecified'
    AND value_relation NOT IN ('plus_minus_unsupported', 'bounded_open_unsupported'))
  OR (review_status = 'approved'
    AND trust_level = 'expert_verified'
    AND conflict_group_id IS NULL
    AND value_role <> 'unspecified'
    AND value_relation NOT IN ('plus_minus_unsupported', 'bounded_open_unsupported'))
  OR (review_status = 'pending_review'
    AND trust_level = 'model_extracted')
  OR (review_status = 'conflict'
    AND trust_level = 'model_extracted'
    AND conflict_group_id IS NOT NULL)
  OR (review_status = 'rejected'
    AND trust_level IN ('model_extracted', 'expert_verified', 'raw_fact'))
  OR (review_status = 'superseded'
    AND conflict_group_id IS NULL)
),

ADD CONSTRAINT chk_mp_searchable_value_valid CHECK (
  review_status NOT IN ('auto_approved', 'approved')
  OR (value_relation = 'enum' AND enum_value_std IS NOT NULL AND si_lower IS NULL AND si_upper IS NULL)
  OR (value_relation = 'exact' AND si_lower IS NOT NULL AND si_upper = si_lower AND si_lower_inclusive AND si_upper_inclusive)
  OR (value_relation = 'range_closed' AND si_lower IS NOT NULL AND si_upper IS NOT NULL AND si_lower_inclusive AND si_upper_inclusive)
  OR (value_relation = 'gt' AND si_lower IS NOT NULL AND NOT si_lower_inclusive AND si_upper IS NULL)
  OR (value_relation = 'gte' AND si_lower IS NOT NULL AND si_lower_inclusive AND si_upper IS NULL)
  OR (value_relation = 'lt' AND si_lower IS NULL AND si_upper IS NOT NULL AND NOT si_upper_inclusive)
  OR (value_relation = 'lte' AND si_lower IS NULL AND si_upper IS NOT NULL AND si_upper_inclusive)
  OR (value_relation = 'approx' AND si_lower IS NOT NULL AND si_upper = si_lower AND is_approximate)
);

-- 强制仅使用普通逻辑 VIEW（严禁物化视图，事务提交即刻可见）
CREATE VIEW v_searchable_properties AS
SELECT mp.*, rd.scope_tag, rd.doc_revision, mg.canonical_grade, mg.polymer_family, mg.manufacturer
FROM material_properties mp
JOIN raw_documents rd ON mp.doc_id = rd.doc_id
JOIN material_grades mg ON mp.grade_id = mg.grade_id
WHERE mp.review_status IN ('auto_approved', 'approved')
  AND mp.conflict_group_id IS NULL
  AND mp.is_latest_revision = TRUE
  AND mp.value_role <> 'unspecified';
```

#### L4 派生表与分轨有序 Outbox 表
- `material_grades`、`entity_aliases`、`entity_relations`。
- **`milvus_sync_outbox`**：`seq_id BIGSERIAL PRIMARY KEY`, `chunk_id VARCHAR(110) NOT NULL`, `chunk_kind VARCHAR(24) NOT NULL` (`parsed_chunk` / `property_card`), `doc_id VARCHAR(64) NOT NULL`, `grade_id VARCHAR(64)`, `op_type VARCHAR(16) NOT NULL` (`UPSERT` / `DELETE`), `status VARCHAR(16) DEFAULT 'pending'`, `retry_count INT DEFAULT 0`, `last_error TEXT`, `created_at TIMESTAMPTZ`, `processed_at TIMESTAMPTZ`。索引 `(chunk_id, seq_id DESC)` 与 `(status, seq_id ASC)`。
- `review_queue` & `eval_runs` & `eval_traces`。

---

### 3.3 区间、不等号、统一容差 `ε` 与 `intervals_intersect` 形式化规则

- **单一真源区间模块（`src/polymer_kb/domain/intervals.py`）**：冲突检测与查询判定共用同一套 `NormalizedInterval`、容差 `tol(T) = max(abs_eps[property], rel_eps * abs(T))`（默认 `rel_eps = 1e-6`）、`intervals_intersect` 与 `interval_satisfies`。
- **两类明确拒收表达（禁止猜测或静默改写为闭区间）**：
  1. **`185 ± 5`** → `value_relation='plus_minus_unsupported'`，置 `si_lower=NULL, si_upper=NULL`，转 `review_queue`；
  2. **有界半开/全开区间如 `(100, 200]`、`[100, 200)`、`(100, 200)`** → `value_relation='bounded_open_unsupported'`，置 `si_lower=NULL, si_upper=NULL`，转 `review_queue`，**严禁静默收成闭区间 `[100, 200]`**。
- **`intervals_intersect(I1, I2, tol)` 精确定义（修复开区间内侧方向）与 5 条标准边界例**：
  - 前置断言：若任一方 `lower IS NULL AND upper IS NULL`（空值区间），**抛出 `InvalidIntervalError`**（冲突扫描在调用前必须跳过此类行，防整批回滚）。
  - 定义 `strictly_left(A, B, tol)`：
    ```python
    def strictly_left(A: NormalizedInterval, B: NormalizedInterval, tol: float) -> bool:
        if A.upper is None or B.lower is None:
            return False
        if A.upper_inc and B.lower_inc:
            # 双方均为闭端点：允许浮点换算容差内贴边相交
            return A.upper < B.lower - tol
        # 至少一方为开端点：仅当 A.upper 落在开端点外侧或正好压在开端点上 (A.upper <= B.lower) 才判不相交；
        # 凡落在开区间内侧 (A.upper > B.lower) 一律判相交！
        return A.upper <= B.lower
    ```
  - `intervals_intersect(I1, I2, tol) = NOT (strictly_left(I1, I2, tol) OR strictly_left(I2, I1, tol))`。
  - **5 条强制单测边界例**：
    1. **开区间压端点**：`(220, +∞)` vs `[200, 220]` → `220 <= 220` → **`FALSE`（不相交）**；
    2. **开区间内侧贴边点**：`(220, +∞)` vs `[220.0001, 220.0001]` → `220.0001 <= 220` 为 `False` → **`TRUE`（相交，绝不误判冲突）**；
    3. **闭区间容差贴边**：`[219.999999, 219.999999]`（psi 换算）vs `[220.0, +∞)` → `219.999999 < 220 - tol` 为 `False` → **`TRUE`（相交）**；
    4. **半开对闭区间**：`(-∞, 100)` vs `[100, 200]` → **`FALSE`（不相交）**；`(-∞, 100]` vs `[100, 200]` → **`TRUE`（相交）**；
    5. **空值区间**：`(NULL, NULL)` vs `[100, 200]` → **抛出 `InvalidIntervalError`**。
- **SQL 查询判定真值表（与 `strictly_left` 方向完全对齐）**：
  - 默认模式 `strict_guaranteed`（零误放 / Sound Guarantee——严禁为了补召回改松为 `overlap_candidate`）：
    - 空值一律 `FALSE`；`is_approximate=TRUE` 默认 `FALSE`（除非显式 `allow_approximate=True`）。
    - `>= T`：`si_lower IS NOT NULL AND si_lower >= T - tol(T)`（`110–125` 查 `>= 120` 判 `FALSE`）；
    - `> T`：`si_lower IS NOT NULL AND (si_lower > T OR (ABS(si_lower - T) <= tol(T) AND si_lower_inclusive = FALSE))`（验证：`exact(220.0001)` 查 `> 220` 为 `TRUE`，`exact(220.0)` 查 `> 220` 为 `FALSE`，`gt(220.0)` 查 `> 220` 为 `TRUE`）；
    - `<= T`：`si_upper IS NOT NULL AND si_upper <= T + tol(T)`；
    - `< T`：`si_upper IS NOT NULL AND (si_upper < T OR (ABS(si_upper - T) <= tol(T) AND si_upper_inclusive = FALSE))`；
    - `between [A, B]`：同时满足 `>= A` 且 `<= B`；`== T`：`value_relation = 'exact' AND ABS(si_lower - T) <= tol(T)`。
  - 可选模式 `overlap_candidate`：`>= T` 为 `(si_upper IS NULL) OR (si_upper >= T - tol(T))`，响应强制标注 `match_certainty="possible_overlap"`。

---

### 3.4 L5 Milvus 2.5+ Schema、卡片全条件模板与同源精确词元函数

Collection **`polymer_knowledge_chunks`**：
- `chunk_id` (`VARCHAR(110)`, PK：`parsed_chunk` 等于稳定 `block_id`，`property_card` 等于 `card_{grade_id}_{doc_id}`)
- `dense_vector` (`FLOAT_VECTOR(1024)`, HNSW `COSINE`)
- `sparse_bm25` (`SPARSE_FLOAT_VECTOR`, 由 `searchable_text` 经 BM25 Function 自动生成)
- `sparse_exact` (`SPARSE_FLOAT_VECTOR`, 由 `exact_tokens` 经 `whitespace` 分词器 BM25 Function 自动生成)
- `searchable_text` (`VARCHAR(8192)`)、`exact_tokens` (`VARCHAR(2048)`, `whitespace` + `enable_match=True`)
- `header_context` (`VARCHAR(1024)`)、`body_text` (`VARCHAR(6144)`)、`footnote_text` (`VARCHAR(2048)`)（表块同步时强制将 `parsed_blocks.linked_footnote_text` 写入 `footnote_text`，专供 Reranker 表头/脚注保护截断）
- Scalar 字段：`chunk_kind` (`parsed_chunk` / `property_card`), `block_type` (`text` / `table` / `formula` / `card`), `doc_id`, `block_id`, `doc_type`, `polymer_family`, `canonical_grade`, `page_no`, `bbox_json`, `trust_level`, `is_searchable`（默认强制 `is_searchable == true`）, `scope_tag`。

**`property_card` 强制全条件模板**：仅由 `v_searchable_properties` 中 `value_role IN ('typical', 'nominal')` 的已放行行生成，每行必须渲染完整条件：
`{property_name_std}: {raw_value_str} {raw_unit} (SI: {si_bounds_repr} {si_unit}) | role={value_role} | std={test_standard_raw} (family={test_standard_family}, specimen={specimen_code}) | state={condition_state}, temp={condition_temp_c}C, rh={condition_humidity_pct}%, load={condition_load_mpa}MPa, thick={condition_thickness_mm}mm, freq={condition_frequency_hz}Hz | [p.{evidence_page}, {trust_level}]`

**单一真源精确词元函数 & 安全过滤构造器**：`extract_exact_tokens(text, alias_registry)` 同时用于实体消歧、牌号归一、Milvus 入库写入与查询侧构造 `sparse_exact`（不生成截断前缀，确保 `70G33` 不命中 `70G33L`）；所有 Milvus 过滤表达式经白名单+转义器 `MilvusFilterBuilder` 生成。

---

### 3.5 高分子核心物性词表、NULL 三分支等价规则与冲突闭环

| 类别 | 标准属性名 `property_name_std` | 目标单位 `si_unit` | 允许换算源单位（**未列出一律拒收**） | 物理边界 | `abs_eps` |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Physical | `density` | `g/cm3` | `g/cm³`, `kg/m³ (÷1000)`, `g/cc` | `[0.8, 3.5]` | `1e-4` |
| Physical | `water_absorption_24h` | `%` | `%` | `[0.0, 15.0]` | `1e-4` |
| Physical | `mold_shrinkage` | `%` | `%`, `mm/mm (×100)` | `[0.01, 5.0]` | `1e-4` |
| Mechanical | `tensile_strength` | `MPa` | `MPa`, `GPa (×1000)`, `psi (×0.00689476)` | `[5.0, 500.0]` | `1e-4` |
| Mechanical | `tensile_modulus` | `MPa` | `MPa`, `GPa (×1000)`, `psi (×0.00689476)` | `[50.0, 60000.0]` | `1e-3` |
| Mechanical | `elongation_at_break` | `%` | `%` | `[0.1, 1000.0]` | `1e-4` |
| Mechanical | `flexural_strength` | `MPa` | `MPa`, `GPa (×1000)`, `psi (×0.00689476)` | `[10.0, 600.0]` | `1e-4` |
| Mechanical | `flexural_modulus` | `MPa` | `MPa`, `GPa (×1000)`, `psi (×0.00689476)` | `[50.0, 60000.0]` | `1e-3` |
| Mechanical | **`notched_impact_kj_m2`** | `kJ/m2` | 仅 `kJ/m²`, `J/m² (÷1000)`（**拒收 `J/m`**） | `[0.5, 200.0]` | `1e-4` |
| Mechanical | **`notched_impact_j_m`** | `J/m` | 仅 `J/m`, `ft·lb/in (×53.3786)`（**拒收 `kJ/m²`**） | `[5.0, 2000.0]` | `1e-3` |
| Thermal | `hdt` | `degC` | `°C`, `°F ((F-32)×5/9)`, `K (-273.15)` | `[30.0, 350.0]` | `1e-4` |
| Thermal | `glass_transition_temp` | `degC` | `°C`, `°F`, `K` | `[-120.0, 350.0]` | `1e-4` |
| Thermal | `melting_temp` | `degC` | `°C`, `°F`, `K` | `[50.0, 420.0]` | `1e-4` |
| Thermal | `cte` | `ppm/K` | **强制核验倍率**：`ppm/K`, `10⁻⁶/K (×1)`, `10⁻⁵/K (×10)`, `10⁻⁴/K (×100)`；缺倍率拒收 | `[1.0, 300.0]` | `1e-4` |
| Electrical | `volume_resistivity` | `Ohm*cm` | `Ω·cm`, `Ω·m (×100)` | `[1e6, 1e19]` | `0.0` (纯 `rel_eps=1e-6`) |
| Electrical | `dielectric_constant` | `dimensionless` | 无量纲数值 | `[1.5, 20.0]` | `1e-4` |
| Flame | `ul94_rating` | `enum` | 仅 `{V-0, V-1, V-2, HB, 5VA, 5VB}` | 枚举集 | — |

#### 条件空值（NULL）三分支等价规则与查询 NULL 语义
对全部可空条件列（`condition_temp_c`, `condition_humidity_pct`, `condition_thickness_mm`, `condition_load_mpa`, `condition_frequency_hz`, `specimen_code`, `test_standard_family`），严禁将 NULL 当 0：
1. `a IS NULL AND b IS NULL` → **`TRUE`**；
2. `(a IS NULL) != (b IS NULL)` → **`FALSE`**（不同条件）；
3. 双非空：温度 `≤ 2.0℃`、湿度 `≤ 5.0%RH`、厚度 `≤ 0.05 mm`、载荷 `≤ 0.05 MPa`、频率相对差 `≤ 5%`、`specimen_code` / `test_standard_family` 精确相等。
- 查询侧：参数传 `None` 不按该列过滤；传具体数值则仅匹配 `IS NOT NULL` 且在公差内的行。

#### 冲突判定、专家双审保护与恢复后二次全表扫描
1. **前置跳过空区间**：冲突扫描**显式跳过所有非 `enum` 且 `si_lower IS NULL AND si_upper IS NULL` 的行**（不可换算/`±`/有界半开拒收行），严禁触发 `InvalidIntervalError` 导致整批入库事务回滚。
2. **冲突等价键**：同 `grade_id` + 同 `property_name_std` + 同角色桶（`{typical, nominal}` 同桶，`min`/`max` 独立）+ 同 `condition_state` + 上述 7 个可空条件列全部满足 `cond_equal == TRUE`。
3. **分情况冲突判定（调用 3.3 节 `intervals_intersect`）**：开/半开区间不相交即冲突；双方有界区间不相交且中心相对差 `> 10%` 判冲突；枚举类不等即冲突。
4. **专家审核双防线**：
   - **防线 A（自动抽取不冲击专家行）**：新抽取与已 `approved (expert_verified)` 冲突时，绝不降级专家行，仅新抽取进 `pending_review`（`conflict_with_expert_verified`）。
   - **防线 B（人工批准第二条专家值前强制冲突校验）**：CLI/API 执行 `approve` 或 `edit_approve` 写入 `approved (expert_verified)` **之前**，必须先对库中同条件等价键的所有活跃 `approved (expert_verified)` 记录跑同一套冲突检测——若超过冲突阈值则**拒绝批准（`EXPERT_CONFLICT_BLOCKED`）**，严禁静默插入两条互相矛盾的 `approved` 行；仅当审核员显式传 `--supersede-existing <old_prop_id>` 时，才在同一事务内将旧专家行置为 `rejected`（记录 `reviewer_note`）并批准新行。
5. **改版解耦 + 单残留全量重检 + 二次全表同键扫描**：
   - 改版时旧版置 `superseded, is_latest_revision=FALSE, conflict_group_id=NULL`；新版绝不继承旧组。
   - 当冲突组因成员退出仅剩 1 条活跃记录时，事务内重检**对照全集覆盖所有同键有效活跃行（含 `approved / expert_verified`）**：与专家行冲突则留在 `pending_review`；无冲突且原校验通过则恢复 `auto_approved`。
   - **恢复后二次闭环扫描**：任意单残留恢复提交前，在同一事务内对该 `(grade_id, property_name_std)` 分区执行一次**全表同键活跃行冲突二次扫描**，杜绝多个原冲突组分别恢复后新恢复行之间彼此冲突而漏检（如检测到新冲突则立即重新成组置 `conflict`）。

---

## 4. 核心管道与检索接口规格

### 4.1 MinerU v4 解析管道、严格表头判定与无表头次页阻断
1. **MinerU v4 Cloud API 精确契约（`https://mineru.net/api/v4`）**：`POST /api/v4/file-urls/batch`（取 `file_urls` 数组）→ 原始二进制 `PUT`（**无 `Content-Type` 或任何额外 Header**）→ 轮询 `GET /api/v4/extract-results/batch/{batch_id}` 下载 `full_zip_url`（链接约 30 天过期）解压落地永久缓存 `data/parsed_cache/{sha256}/{parser_fingerprint}/`；入库前过 Pydantic JSON 断言；语料冻结后严禁重调云端 API。
2. **安全续表合并 + 有效表头 `has_valid_header` 严格判定**：
   - 相同列头视为新表模板，严禁作为续表证据。
   - **默认 `ENABLE_HEADERLESS_TABLE_MERGE = False`**：仅当无章节/新表题隔断 + 有效列数一致 + 次页含显式 `continued` / `cont.` / `续表` 时合并（去重重复表头）。
   - **`has_valid_header` 精确判定规则（禁止把数据行误判为表头）**：仅当表格存在 `<thead>` 或首行满足 **(a) 包含列头语义词（如 `Property`/`Test Method`/`Standard`/`Unit`/`Value`/`Typical`/`Min`/`Max`/`DAM`/`Cond.` 或纯牌号标识）且 (b) 不属于“属性名 + 具体数值 + 单位”的数据行（如 `Tensile Strength | ISO 527 | 185 | MPa` 明确判定为数据行而非表头；严禁把“出现数字”当成表头依据）** 时，才置 `has_valid_header = True`。
   - **未合并无表头次页整表 `safe_deferral`**：任何未合并且 `has_valid_header == False` 的表格，禁止把首行数据当表头自动抽取，整表标记 `headerless_table_unmerged` 转入 `review_queue`（计为 `Safe Deferral`，严禁自动放行入 `v_searchable_properties`）。
3. **单元格级脚注归属**：构建本表专属 `footnote_map: dict[marker, text]`（排除公式与乘号 `*`，按垂直域 + 标记交集防一页多表串扰），在 `table_grid_json` 单元格/行头/列头独立记录 `footnote_markers`。

### 4.2 入库前牌号收敛（禁吞对照牌号）、结构化抽取与确定性校验
1. **入库前 `grade_id` 收敛边界规则（`resolve_or_create_grade_id`）**：
   - 仅当列头缺少商标前缀或存在大小写/空格/`®`/`™`/连字符格式差异时，`doc_context` **只允许补齐商标、去 `®/™`、规范空格与连字符**（例如主牌号 `Zytel 70G33L`，列头写 `70G33L` → 收敛为 `Zytel 70G33L`）；
   - **严禁替换对照牌号**：若列头牌号去除厂商商标后的核心型号 `exact_tokens` 与 `doc_context` 主牌号不同（例如主牌号 `70G33L` vs 同表对照列 `70G30HSL`），**强制分配两个独立 `grade_id`**，绝不允许被文档主牌号吞并；
   - **颜色/变体后缀默认不合并**：如 `Zytel 70G33L NC010` 默认独立成 `grade_id`，**严禁默认并入基牌号 `Zytel 70G33L`**，除非 `entity_aliases` 表中显式登记了该映射；
   - 仅单牌号表的无牌号通用列（如 `Value`/`Typical`/`Dry`/`Cond.`）才绑定至 `doc_context.primary_grade_id`。
2. **百炼抽取缓存**：`temperature=0`，缓存键 `sha256(block.content_hash + model_id + prompt_version + schema_version)`。
3. **确定性校验器**：
   - **校验 1A**：拒绝 `has_valid_header == False` 的无表头表（整表 `safe_deferral`）；正常表执行单元格 `(row, col)` 精确 token 匹配（禁整表扫、禁数值 `rapidfuzz`）；常规无角色单值归 `typical`；核验列头牌号、干湿态与 `value_role` 一致。
   - **校验 1B**：每项条件须来自 `row_headers`、`col_headers` 或 `cell ∪ row_header ∪ col_header` 的专属 `footnote_markers` 在 `footnote_map` 中对应的脚注子集；表外大表题条件拦截归为 **`Safe Deferral`**（不计作抽取失败）。
   - **校验 2/3/4**：单位白名单 / `±` 与有界半开区间 `(a, b]` 拒收 / CTE 倍率；物理边界与必带条件；3.5 节冲突检测（前置跳过双空区间、全量对照含专家行）。

### 4.3 单事务入队、分轨且按 `chunk_id` 串行有序的 Outbox 同步器
1. **单事务原子入队**：文档完成 L2+L3 入库后，在**同一 PG 事务**内将 `raw_documents.parse_status` 置为 `'ready_for_index'` 并一次性为该文档全部活跃 `parsed_blocks`（`parsed_chunk`）与涉及的 `(grade_id, doc_id)`（`property_card`）写入 Outbox `UPSERT` 事件；人工审批/拒绝、重解析或改版亦在业务同事务入队。
2. **Worker 分轨消费（`SELECT ... FOR UPDATE SKIP LOCKED`，按 `chunk_id` 串行折叠至最大 `seq_id`）**：
   - **分支 0（未就绪）**：`parse_status IN ('pending', 'parsed', 'extracted')` → 保持 `pending`（不删除不 ack）；
   - **分支 1（`chunk_kind == 'parsed_chunk'`）**：仅看 `parse_status == 'ready_for_index' AND is_latest_revision = TRUE AND parsed_blocks.is_active_parse = TRUE`（严禁查物性视图）——成立则 `UPSERT (is_searchable=true)`，否则 `DELETE`；**同步 `block_type == 'table'` 时强制将 `parsed_blocks.linked_footnote_text` 写入 Milvus `footnote_text` 字段**；
   - **分支 2（`chunk_kind == 'property_card'`）**：若 `parse_status == 'ready_for_index' AND is_latest_revision = TRUE`，实时从 `v_searchable_properties`（`value_role IN ('typical', 'nominal')`）按 3.4 节全条件模板重建卡片——非空则 `UPSERT`，为空或失效则 `DELETE`。
3. 提供 `reconcile --check / --repair` 分轨对账（DoD 要求差异 = 0）。

### 4.4 精准三模式路由、同文档跨属性 AND 硬门控与模式 B 角色隔离

1. **精准三模式路由规则（仅在线上完整系统 `E4b` 启用；`E0–E4a` 消融实验强制关闭此路由！）**：
   - **触发结构化硬门控（模式 A）的精确条件（三选一，单出现物性名绝不触发！）**：
     1. 问句含数值比较符或区间词（`>=`, `<=`, `>`, `<`, `≥`, `≤`, `不低于`, `高于`, `低于`, `至少`, `不超过`, `范围`, `区间`）；
     2. 问句含**带单位的具体数值**或**阻燃枚举等级**（如 `220℃`, `150 MPa`, `1.8 MPa`, `0.8 mm`, `1 MHz`, `UL94`, `V-0/V-1/V-2/HB`）；
     3. 问句明确要求**筛选牌号或查询具体牌号物性表值**（如“筛选/推荐满足…的牌号”、“Zytel 70G33L 的拉伸模量是多少”）。
   - **触发机理检索（模式 B）**：不满足上述 3 条的机理、趋势、原因解释或文献问答（如“为什么玻纤增强会提高拉伸模量、降低缺口冲击强度？”——即使出现多个物性名，依然直接走模式 B，绝不误判为 `structured_parse_failed`！）。
   - **触发复合查询（模式 C）**：同时满足模式 A 触发条件 **且** 包含机理/原因解释诉求 → PG 硬门控产出 `gated_structured_facts` + 模式 B 产出 `mechanism_context`（两者物理隔离）。
   - **防绕过硬约束**：凡已命中模式 A 触发条件的问句，若无法解析出合法 `MultiPropertyFilterQuery`，必须返回 `structured_parse_failed` 拒答/澄清，**严禁静默回落模式 B 并从 `raw_table_context` 抄数**。
2. **模式 A（PG 行级与同文档跨属性 AND 硬门控）**：
   - 先对 `v_searchable_properties` 应用顶层过滤（`grade`、`polymer_family`、`manufacturer`、`scope_tag = caller_scope_filter`、`min_trust_level`）；
   - 默认 `allow_cross_doc_join = False`：按 **`(grade_id, doc_id)`** 求跨属性交集得 `G_rows`；显式 `True` 时放宽至 `grade_id` 且置 `cross_document_synthesis_warning=True`，逐条标明来源文档并严禁合并为单一事实句；
   - 空交集即直接拒答（绝不叫 Milvus）；非空时事实 100% 从 `G_rows` 渲染，主引用用单元格级 `evidence_quote` + `(row, col)` + `bound_col_header`，补充上下文 Milvus 过滤限定为 `chunk_id in G_rows.block_ids`。
3. **模式 B（纯机理 / 非结构化语义查询）**：
   - 检索 `is_searchable == true AND scope_tag == caller_scope_filter` 下的活跃 `parsed_chunk` 与干净 `property_card`（`E1–E3` 仅检索 `parsed_chunk`）；
   - 强制标定 `evidence_role`：`property_card` → `verified_property_card`、`text/formula` → `literature_text`、原始 `table` → **`raw_table_context`（其中数字不可升格为已验证结构化事实）**；
   - 经 `RRFRanker(k=60)` → Reranker（`header_context ≤ 400 + footnote_text ≤ 500 + body_text ≤ 2300` 保护截断）；低于阈值触发拒答。

### 4.5 FastAPI 与 FastMCP 强类型契约

```python
class PropertyPredicate(BaseModel):
    property_name_std: str
    comparator: Literal["eq", "gt", "gte", "lt", "lte", "between"] | None = None
    value_si: float | None = None
    value_si_min: float | None = None
    value_si_max: float | None = None
    enum_value_std: str | None = None
    range_match_policy: Literal["strict_guaranteed", "overlap_candidate"] = "strict_guaranteed"
    allow_approximate: bool = False
    value_role: Literal["typical_or_nominal", "typical", "nominal", "min", "max", "any"] = "typical_or_nominal"
    test_standard_family: str | None = None
    test_standard_raw: str | None = None
    specimen_code: str | None = None
    condition_state: Literal["dry", "conditioned", "unspecified"] | None = None
    condition_temp_c: float | None = None
    condition_temp_tol_c: float = 2.0
    condition_humidity_pct: float | None = None
    condition_humidity_tol_pct: float = 5.0
    condition_load_mpa: float | None = None
    condition_load_tol_mpa: float = 0.05
    condition_thickness_mm: float | None = None
    condition_thickness_tol_mm: float = 0.05
    condition_frequency_hz: float | None = None
    condition_frequency_rel_tol: float = 0.05

class MultiPropertyFilterQuery(BaseModel):
    grade: str | None = None
    polymer_family: str | None = None
    manufacturer: str | None = None
    predicates: list[PropertyPredicate] = Field(..., min_length=1)
    allow_cross_doc_join: bool = False  # 默认同文档 (grade_id, doc_id) 交集
    caller_scope_filter: str = "public"  # 调用方传入过滤条件（非鉴权）
    min_trust_level: Literal["model_extracted", "expert_verified"] | None = None
```
- **单桶完整回显 + 同桶多源全列 + 多桶强制分组**：单桶亦强制完整回显测试条件；同桶内差异 ≤ 10% 的多源合法数值必须全部列出并置 `multi_source_values=True`；命中 `≥ 2` 桶额外置 `multi_condition_bucket_warning=True` 并分桶。
- **FastMCP 4 个薄封装工具**：`resolve_material_entity`、`query_structured_properties`、`search_literature_evidence`、`get_evidence_source`；历史版次由独立 `GET /api/v1/documents/{doc_id}/revisions` 审计。

---

## 5. 评测诚信、复核队列解耦与七组严格单变量消融

### 5.1 五条评测铁律
1. **语料与解析缓存先冻结**：生成 `data/eval/corpus_manifest.lock.json` 后冻结，严禁增删 PDF 或重调 MinerU。
2. **Dev/Test 隔离与 Test Set 单次盲测只读归档**：`dev_dataset.jsonl`（15–20 题）用于调优；`test_dataset_v1.jsonl`（独立 40 题：查表 8、区间筛选 8、条件/牌号对比 7、机理问答 7、无答案/超范围拒答 10）仅许单次正式盲测并只读归档 `data/eval/eval_report_v1_official.md`（写入 `git_commit_sha`、`corpus_lock_sha256`、`test_set_sha256`）；看错题改代码后 `v1` 标 Burned，复跑仅写 `eval_report_exploratory_post_peek.md`。
3. **复核阻塞题解耦**：正式集仅收录冻结时已放行事实；因安全转复核/冲突无放行行的题标 **`BLOCKED_BY_REVIEW`**，不计入 Layer 2 Recall@5 与 `E4b` 零误放分母，单独披露 `Review-Gated Coverage`。
4. **确定性优先 + 异构裁判**：Layer 1/2 及 Layer 3 引用坐标、数值精确比对、拒答二分类 100% 程序评判；开放机理忠实度用异构模型裁判 + ≥ 30% 人工盲审抽检。
5. **强制逐题审计附录**：正式报告附完整 40 题逐题表。

### 5.2 七组严格单变量消融矩阵（`E0–E4a` 均关闭模式 A 强路由；`E4b` 为线上完整系统）

| 实验编号 | 切块 / 索引范围 | 检索通道 | 重排 | 模式 A 强路由与 PG 硬门控 | 纯净单变量归因 |
| :--- | :--- | :--- | :---: | :---: | :--- |
| **`E0`** | PyPDF 固定切块（仅 `text`） | `dense_vector` | 无 | **关闭** | 端到端起止基线 |
| **`E1`** | **MinerU L2** 仅活跃 `parsed_chunk` | `dense_vector` | 无 | **关闭** | **`E1 - E0` = 多模态解析收益** |
| **`E2a`** | 同 `E1` | `dense_vector` + **`sparse_bm25`** + RRF | 无 | **关闭** | **`E2a - E1` = 常规 BM25 收益** |
| **`E2b`** | 同 `E1` | `dense_vector` + `sparse_bm25` + **`sparse_exact`** + RRF | 无 | **关闭** | **`E2b - E2a` = 精确牌号词元收益** |
| **`E3`** | 同 `E1` | `dense_vector` + `sparse_bm25` + `sparse_exact` + RRF | **+ 百炼 Reranker** | **关闭** | **`E3 - E2b` = 精排收益** |
| **`E4a`** | `E3` + **干净全条件 `property_card`** | `dense_vector` + `sparse_bm25` + `sparse_exact` + RRF | + 百炼 Reranker | **关闭**（全题走检索通道，防数值题被拒答） | **`E4a - E3` = L3 结构化卡片纯净收益** |
| **`E4b`** | 同 `E4a`（**线上完整系统**） | `dense_vector` + `sparse_bm25` + `sparse_exact` + RRF | + 百炼 Reranker | **开启**（模式 A/B/C 路由 + PG 行级/跨属性硬门控） | **`E4b - E4a` = PG 硬门控纯净收益**（`E4b - E3` = L3 联合效应） |

> **零误放口径界定**：**「硬门控 0 误放率」仅作为 `E4b` 的验收红线**；`E0–E4a` 输出各自不达标误放条数作横向对照。

### 5.3 核心三层指标（本轮必报）与 5.4 Layer 4 延后门槛
- **本轮必报（Layer 1–3）**：
  - Layer 1：续表合并 P/R、脚注绑定率、单元格-列头-角色抽取 F1、自动放行率、**安全转复核率（Safe Deferral Rate，含无表头未合并表与表题条件，不计作抽取失败）**、误放行率；
  - Layer 2：Recall@5、MRR@5、NDCG@5（排除 `BLOCKED_BY_REVIEW` 并按 5 题型切片）+ **`E4b` 硬门控 0 误放率**（对照输出 `E0–E4a` 误放条数）；
  - Layer 3：引用坐标合法率（程序）、结构化事实精确率（程序）、开放机理忠实度（异构裁判 + 人工抽审）、无答案拒答准确率（10 题，报 `x/10` 与百分数）。
- **Layer 4（Agent 轨迹，Deferred）**：本轮 DoD 不包含 Layer 4；仅在独立 `PolymerAgentRunner` 落地冻结并自由路由产出 `eval_traces` 后启用。

---

## 6. 测试计划与可验收 DoD 清单

### 6.1 `pytest` 单元测试（离线必过）
- `test_stable_block_id.py`：重解析增删无关块，未变块 `block_id` 不变；MinerU JSON 结构键突变契约断言报错。
- `test_table_merge_and_footnote.py`：
  - 正向：带 `continued`/`续表` 且无隔断、列数一致的跨页表正确合并并去重表头；
  - 负例 1：相邻两页列头同为 `Property | Standard | Value | Unit`、无章节标题（力学 → 热学首行 `HDT`）→ 拒绝合并；
  - 负例 2：默认 `ENABLE_HEADERLESS_TABLE_MERGE=False` 下无显式续表标记 → 拒绝合并；且**首行为 `Tensile Strength | ISO 527 | 185 | MPa` 的数据行必须判定 `has_valid_header=False`（不因含数字误当表头）**，整表转 `safe_deferral` 禁止自动放行；
  - 一页双表：表 1 的 `1)` 不误绑表 2，公式乘号 `*` 不触发脚注误绑。
- `test_cell_role_grade_and_footnote_binding.py`：
  - **牌号收敛边界测试**：主牌号 `Zytel 70G33L` 的 TDS 中，列头 `70G33L` 补商标收敛为同一 `grade_id`；对照列 `70G30HSL` 保持独立 `grade_id`（绝不被主牌号吞并）；未在别名表登记的 `Zytel 70G33L NC010` 保持独立 `grade_id`；
  - 无 Min/Max/Typ 标注单值列归 `typical`；`nominal` 随 `typical_or_nominal` 查出；列头矛盾标 `unspecified` 拦截；`Min`/`Max` 默认不放行；从无关脚注串抄条件被拦截；表题条件拦截记 `safe_deferral`。
- `test_intervals_nulls_and_cross_property_gate.py`：
  - **`intervals_intersect` 5 条标准边界例全过**：
    1. `(220, +∞)` vs `[200, 220]` → `FALSE`；
    2. **`(220, +∞)` vs `[220.0001, 220.0001]` → `TRUE`（开区间内侧点不误判冲突）**；
    3. `[219.999999, 219.999999]` vs `[220.0, +∞)` → `TRUE`；
    4. `(-∞, 100)` vs `[100, 200]` → `FALSE`、`(-∞, 100]` vs `[100, 200]` → `TRUE`；
    5. `(NULL, NULL)` vs `[100, 200]` → 抛出 `InvalidIntervalError`；
  - SQL `> 220` 对 `exact(220.0001)` 返回 `TRUE`、对 `exact(220.0)` 返回 `FALSE`；倒序区间被 PG `CHECK` 拒绝；`185 ± 5` 与有界半开 `(100, 200]` 明确拒收；
  - NULL 三分支测试与查询显式条件不命中 NULL 行；
  - **精准三模式路由测试**：纯机理问句“为什么玻纤会提高拉伸模量、降低冲击强度”直走模式 B（不被误杀）；含比较符/带单位数值/阻燃等级/筛牌号的问句强制走模式 A（解析失败拒答，禁回落模式 B）；两者兼有走模式 C；`E0–E4a` 关闭强路由；
  - 同文档跨属性 AND 默认按 `(grade_id, doc_id)` 求交集；显式 `allow_cross_doc_join=True` 置 `cross_document_synthesis_warning=True`；多牌号表主引用返回单元格 `evidence_quote`，Milvus 过滤限 `G_rows.block_ids`。
- `test_standards_conflicts_and_revisions.py`：
  - `J/m` 与 `kJ/m²` 拒收；CTE 缺倍率拒收；`ISO 527-2/1A` 与 `1B` 因 `specimen_code` 不同不误冲突；
  - **冲突扫描跳过双空区间行测试**：批次中含 `plus_minus_unsupported`（双 NULL）行时，冲突扫描安全跳过且绝不抛 `InvalidIntervalError` 回滚整批事务；
  - **专家双防线与二次闭环扫描测试**：
    1. 2 条模型行成冲突组且库内已有 180 MPa 专家行，作废 1 条后残留 200 MPa 行全量重检看到专家行，留在 `pending_review`；
    2. 人工批准第二条矛盾专家值时未传 `--supersede-existing` 被 `EXPERT_CONFLICT_BLOCKED` 拒绝；传入后原子覆盖旧专家行；
    3. 两组分别恢复为 `auto_approved` 后，二次全表同键扫描捕获新恢复行彼此冲突并重新成组；
  - 同桶多源差异 ≤ 10% 全列并置 `multi_source_values=True`；单条件桶完整回显条件；多桶触发 `multi_condition_bucket_warning`。
- `test_outbox_mode_b_and_tokens.py`：
  - 文档未就绪保持 `pending`；`ready_for_index` 同事务入队后论文正文块写入 Milvus 不误删；
  - 表块同步 Milvus 时 `linked_footnote_text` 写入 `footnote_text`，Reranker 超长截断后保留表头与脚注；
  - `property_card` 仅含 `typical`/`nominal` 已放行行且必含全条件字段，最后一行被 `reject` 后删除；
  - 同 `chunk_id` 先 `UPSERT` 后 `DELETE` 串行折叠后已删除；模式 B 原始表块带 `raw_table_context`；`extract_exact_tokens` 入库/查询对称且 `70G33` 不命中 `70G33L`；`MilvusFilterBuilder` 转义引号；`caller_scope_filter` 隔离。

### 6.2 集成测试与本轮验收标准（DoD）
- `test_e2e_sync_and_reparse.py`：Docker 拉起 PG 16 + Milvus 2.5+ → 验证 PG `CHECK` 约束与普通逻辑 `VIEW` → 摄入 Fixture（含 TDS 表 + 论文正文）→ 验证 `ready_for_index` 单事务 Outbox 分轨同步（含表块 `footnote_text`）与 `reconcile --check` 0 差异 → 验证模式 A/B/C、CLI 审批（含专家防矛盾）、单残留全量重检与二次扫描、改版与重解析清理 → 验通 FastAPI 与 FastMCP 4 个工具。
- **最终验收清单**：
  - [ ] 代码与 Docker 数据卷全落盘 `D:\codeSpace\BigModel\polymer-kb`，`.gitignore` 严守版权与全文出域红线。
  - [ ] `docker compose up -d` 全绿，`reconcile --check` 分轨对账 0 差异；AWR 离线时主系统独立运行无报错。
  - [ ] 第 6.1 与 6.2 节全部 `pytest` 用例 100% 通过。
  - [ ] 冻结语料清单 `corpus_manifest.lock.json`（冻结后零重解析）与 `dev_dataset.jsonl` / `test_dataset_v1.jsonl` 锁定哈希落盘。
  - [ ] 在冻结 `test_dataset_v1.jsonl` 上完成单次正式盲测（**E0 / E1 / E2a / E2b / E3 / E4a / E4b**），只读归档 `eval_report_v1_official.md`（含 Layer 1–3 指标、`Review-Gated Coverage`、`E4b` 0 误放与 `E0–E4a` 误放对照、Safe Deferral 单独统计、异构+人工抽审一致率、完整 40 题逐题附录）。
  - [ ] FastAPI 与 FastMCP 4 个工具验通，强制返回单元格级 `citation`、完整条件对象（单桶必回显）、同桶多源全列 `multi_source_values`、`trust_level`、`review_status`、`doc_revision`、`value_role` 与多条件桶分组告警。

---

## 7. 模块化研发切分（无时间排期，按依赖顺序逐阶段触发）

由 AWR 管理 5 个无时间绑定的逻辑阶段，**严格按用户指令逐阶段启动**：

1. **Stage 1（核心契约与事实底座）**：D 盘 `docker-compose.yml`（含内存上限）、PG L1–L4 表与 3.2 节可执行 `CHECK` 约束、普通逻辑 `VIEW v_searchable_properties`、共享 `intervals.py`（修正方向后的 `strictly_left` + 5 边界用例）与 NULL 三分支等价函数、同文档 `(grade_id, doc_id)` 跨属性 AND SQL Builder、物性词表/标准号族与试样归一/不可换算与 `±`/有界半开拒收器、稳定 `block_id`、单一 `extract_exact_tokens` 函数、百炼客户端（确定性缓存）。
2. **Stage 2（解析、校验与 PG 行级硬门控闭环）**：MinerU v4 API（`file_urls` 数组 + 无 `Content-Type` PUT + Schema 断言）/离线包缓存、二维 `table_grid_json`（严格 `has_valid_header` + `footnote_map`）、安全续表合并与无表头次页整表 `safe_deferral`、不吞对照牌号与颜色后缀的 `grade_id` 收敛、单元格-列头-角色-专属脚注校验、跳过双空区间的冲突检测 + 专家双防线 + 单残留全量重检与二次同键扫描、CLI 复核队列（用首批 5 份 PDF 跑通端到端 PG 行级/跨属性硬门控）。
3. **Stage 3（Milvus 混合索引与单事务分轨 Outbox 同步）**：`polymer_knowledge_chunks`（同源 `exact_tokens`、表块 `linked_footnote_text → footnote_text`、全条件 `property_card` 模板）、`MilvusFilterBuilder`、`ready_for_index` 单事务入队 + 分轨串行 `MilvusSyncWorker` + `reconcile` 分轨对账、精准三模式路由（`E0–E4a` 可关闭）+ 行级 `block_id` 取证与模式 B `raw_table_context` 隔离、表头脚注保护 Reranker 截断。
4. **Stage 4（FastAPI、FastMCP 与全量集成测试）**：`MultiPropertyFilterQuery` 全条件列 1:1 API、单桶完整回显 / 同桶多源全列 / 多桶分组告警、历史版次审计接口、4 个薄封装 FastMCP 工具与全套集成测试。
5. **Stage 5（冻结语料与 E0–E4b 七组纯单变量盲测归档）**：扩充并冻结语料（禁止重调 MinerU）→ 标注隔离 Dev/Test 双集（复核阻塞题标 `BLOCKED_BY_REVIEW`）→ 仅在 Dev Set 调优 → 在 `test_dataset_v1.jsonl` 单次正式跑完 `E0/E1/E2a/E2b/E3/E4a/E4b` 并只读归档带逐题附录的正式评测报告。
