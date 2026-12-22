# 课题全量实验数据接入与实验方案辅助决策规划（Wave 6 / Roadmap）

> **提出背景（2026-12-18）**：当前 `polymer-kb` 仅覆盖 `TDS`（厂商物性表）、`PAPER`（学术论文）、`PATENT`（专利）三类外部静态文献资料。但在真实高分子材料研发中，还存在第四类核心资产——**某一具体课题（Project / Topic）下的全量内部实验数据**。沉淀这类数据的根本目标不是“归档查旧账”，而是**让历史试错记录反哺并指导后期实验方案（Next-Experiment Proposal）**。  
> **状态**：✅ **Wave 6A + 6B + 6C 与 Wave 7A 对抗加固已完成并验收提交**（2026-12-22，commits `869bb2b`、`508080a`，全量 `681 passed`）；剩余 `Wave 6D` 高级闭环与 `Wave 7B/7C` 详见统一总账 [OPTIMIZATION_CHANGELOG.md](./OPTIMIZATION_CHANGELOG.md)。  
> **原基线 Commit**：`84479e6`（`sql/001_init_schema.sql` 校验和锁定，新增库表通过 `sql/003_project_experiment_schema.sql` 完成迁移）

---

## 1. 为什么必须引入第四类资料（与 TDS / PAPER / PATENT 的本质差异）

现有的三类外部文献天然存在**“幸存者偏差”与“断层”**：论文和专利几乎只发表“调通后的最优配方”，极少公开失败试次、工艺窗口边界、副反应/加工翻车现场以及连续多轮微调的因果梯度。

| 维度 | `TDS` / `PAPER` / `PATENT`（外部静态知识） | `LAB_EXPERIMENT`（课题全量实验数据） |
| --- | --- | --- |
| **核心价值** | 查标杆牌号物性、看公开机理、找配方起点 | **复盘试错梯度、规避已知坑、生成下一轮实验方案** |
| **数据结构形态** | 单点静态表 / 非结构化机理段落 | **“目标规格 → 配方 + 工艺 → 表征性能 + 失败归因”的时序演进链（Run 1 → Run 2 → Run N）** |
| **负样本（失败记录）** | 几乎缺失 | **最宝贵的护城河**（如：加量超限析出、挤出变黄降解、缺口冲击断崖下降、螺杆打滑） |
| **实体粒度** | 商业牌号（`Zytel 70G33L`）或论文单次样品（`PAPER` 隔离） | **课题级内部配方编号 + 完整组分比例（phr/wt%）+ 加工工艺条件 + 批次谱系** |
| **常见原始文件** | PDF | **Excel/CSV 配方性能总表、Word/Markdown 实验记录/周报、ELN 导出 JSON、表征图谱摘要（DSC/TGA/DMA/SEM）及 PDF 检测报告** |
| **保密与权限** | 多为 `public` | **强课题级隔离（`scope_tag = project:<code_name>`）**，严禁跨课题或向 `public` 泄漏 |

引入 `LAB_EXPERIMENT` 后，`polymer-kb` 的定位将实现跃迁：
> **从“查文献/查物性的只读问答库” $\rightarrow$ “外部公开机理 + 内部课题试错经验双轮驱动的研发决策助手（AI DoE Co-pilot）”**。

---

## 2. 核心业务闭环（提交实验记录 $\rightarrow$ 指导后期方案）

```mermaid
flowchart LR
    A["课题目标规格 (Target Spec)"] --> B["提交本轮实验记录 (配方 + 工艺 + 测试结果 + 现象)"]
    B --> C["结构化校验与入库 (PG 课题表 + material_properties + Milvus 经验块)"]
    C --> D["多轮对比与梯度分析 (Delta: 变量变动 -> 性能变动)"]
    E["外部文献库 (TDS / PAPER / PATENT)"] --> F["双源推理引擎 (Mode D: 实验复盘与方案建议)"]
    D --> F
    F --> G["输出下一轮候选方案 (含: 推荐参数范围 / 历史避坑约束 / 文献机理依据 / 验证测试项)"]
    G --> B
```

典型研发提问场景（当前 Mode A/B/C 无法直接回答，引入本模块后成为核心能力）：
1. **防重蹈覆辙（失败记忆检索）**：“课题 `PRJ-PA66-FR` 之前试过把次磷酸铝提到 15 wt% 吗？为什么没继续往下做？”
2. **变量-性能敏感度复盘（局部梯度分析）**：“在 `PRJ-PA66-FR` 的第 1~8 批实验里，固定阻燃剂 12% 时，换不同增韧剂和调整挤出温度分别对缺口冲击和 UL94 等级产生了什么影响？”
3. **目标差距诊断与下轮实验设计（Next-Experiment Proposal）**：“我们当前最优批次 `Run-08` 拉伸 118 MPa、缺口冲击 9.2 kJ/m²、UL94 V-0，距离课题目标（冲击 >= 14 kJ/m² 且保持 V-0、热变形温度 >= 210 °C）还差冲击韧性。结合本课题前 8 批历史失败记录和库里论文机理，请给出第 9 轮 3 组对照实验方案并说明风险点。”

---

## 3. 数据模型设计（向后兼容 `sql/001` & `sql/002`，增量迁移 `sql/003`）

> **硬约束**：`sql/001_init_schema.sql` 校验和锁定绝不修改；所有新表和约束放宽通过 `sql/003_project_experiment_schema.sql` 实现，且完全不影响冻结 `v1` 基线与现有 `stress100`。

### 3.1 扩展现有 L1/L3 约束
1. **`raw_documents.doc_type` 放宽**：新增 `'LAB_EXPERIMENT'`（实验批次记录/配方表）与 `'PROJECT_REPORT'`（课题阶段复盘/结题报告）。
2. **`raw_documents.scope_tag` 扩展**：从 `VARCHAR(32)` 放宽至 `VARCHAR(64)`，约定课题私有域前缀 `project:<project_code>`（例如 `project:pa66_fr_2026`），继续沿用全链路 `caller_scope_filter` 强制过滤门控。
3. **复用 `material_properties` 门控体系**：每个实验批次的实测物性值**直接落表 `material_properties`**（`trust_level = 'raw_fact'` 或 `'expert_verified'`，`review_status = 'auto_approved' / 'approved'`），天然复用现有的 SI 单位换算、区间比较、测试标准（ISO/ASTM/GB）与干湿态/温湿度条件回显！

### 3.2 新增课题实验专用表（L5 研发实验层）

```mermaid
erDiagram
    research_projects ||--o{ experiment_runs : "owns"
    experiment_runs ||--o{ experiment_runs : "parent_run_id (iteration)"
    experiment_runs ||--o{ formulation_components : "contains"
    experiment_runs ||--o{ process_parameters : "uses"
    experiment_runs ||--o{ experiment_outcomes : "records"
    experiment_runs }o--|| raw_documents : "source doc_id"
    experiment_runs }o--|| material_grades : "scoped sample grade_id"
```

1. **`research_projects`（课题主表）**
   - `project_id` / `project_code`（唯一课题编码，关联 `scope_tag = 'project:' || project_code`）
   - `title`、`polymer_family`（复用 17 类体系枚举）、`status`（`active` / `completed` / `archived`）
   - `target_spec_json`：结构化目标指标清单（如 `[{"property_name_std": "notched_izod_impact", "op": ">=", "value": 14, "unit": "kJ/m2"}, {"property_name_std": "ul94_rating", "op": "==", "enum": "V-0"}]`）及工艺/成本硬约束（如 `max_melt_temp_c`、`max_cost_cny_kg`）
2. **`experiment_runs`（实验批次与谱系表）**
   - `run_id`、`project_id`、`run_code`（如 `Run-01`、`R202603-04`）
   - `parent_run_id`（可空，指向对照基线批次——**记录“本轮是在哪一轮基础上改的”**）
   - `doc_id`（关联原始上传文件）、`grade_id`（关联 `material_grades` 中的课题隔离样品实体 `EXP:<project_code>:<run_code>`，与 `PAPER` 隔离逻辑一脉相承，彻底防跨课题串味）
   - `run_date`、`operator`、`hypothesis_text`（本轮实验假设：“尝试引入 1.5% 硅烷偶联剂改善玻纤界面结合”）
   - `overall_status`（`passed` / `partial` / `failed` / `aborted` / `pending_test`）
   - `changed_variables_json`（相较 `parent_run_id` 明确变动的自变量列表）
3. **`formulation_components`（结构化配方明细表）**
   - `run_id`、`component_role`（`matrix` 基体 / `filler` 增强填料 / `flame_retardant` 阻燃剂 / `toughener` 增韧剂 / `compatibilizer` 相容剂 / `antioxidant` 抗氧剂 / `lubricant` 润滑剂 / `other`）
   - `material_name`、`grade_ref_id`（可选关联商业牌号 `material_grades`，把外部 TDS 物性与内部配方打通！）
   - `amount_value`、`amount_unit`（`wt%` / `phr` / `mol%` / `g`）、`lot_no`（原料批号）
4. **`process_parameters`（加工工艺条件表）**
   - `run_id`、`stage`（`drying` 干燥 / `compounding` 共混挤出 / `injection` 注塑 / `annealing` 退火 / `curing` 固化）
   - `param_name_std`（如 `barrel_temp_profile_c`、`screw_speed_rpm`、`feed_rate_kg_h`、`mold_temp_c`、`cure_temp_c`、`cure_time_min`）
   - `raw_value_str`、`si_value`、`si_unit`、`raw_json`（支持多段温区数组如 `[240, 260, 265, 265, 260]`）
5. **`experiment_outcomes`（实验现象、表征结论与失败归因表）**
   - `run_id`、`outcome_type`（`observation` 加工现象 / `failure_mode` 失败归因 / `characterization_note` 表征解读如 SEM 断面/DSC 结晶峰 / `next_step_note` 实验员小结）
   - `severity`（`info` / `warning` / `blocker`）
   - `failure_category`（标准化枚举：`dispersion_poor` 分散团聚、`thermal_degradation` 热降解变黄、`blooming_migration` 析出迁移、`process_instability` 加工断条/打滑、`brittle_fracture` 脆断、`warpage_shrinkage` 翘曲、`other`）
   - `summary_text`（同时生成 `parsed_blocks` 文本块并同步入 Milvus，附带 `project_id` / `run_id` / `overall_status` 元数据，支持语义检索历史踩坑经验！）

---

## 4. 多格式采集与提交管线设计（适配真实实验室工作流）

实验室数据不可能全靠人工写 PDF，必须提供**三层渐进录入通道**：

1. **标准模板批量导入（MVP 首选，零提取幻觉）**
   - 提供标准化的 **Excel（`.xlsx`）/ CSV 课题实验模板**（含 4 个 Sheet：`Project_Spec`、`Runs_Formulation`、`Process_Params`、`Test_Results_&_Notes`）。
   - 解析器做确定性校验（组分 `wt%` 求和校验是否在 `100 ± 0.5%`、必填字段、测试单位通过现有 `domain/intervals.py` 与 `domain/properties.py` 标准化、去重幂等），直接落 PG + 异步同步 Milvus。
2. **自由格式实验记录半自动抽取（Word / Markdown / 非标 Excel / PDF 检测报告）**
   - 复用现有 `DashScopeClient` 温度 0 + 缓存机制，把实验员随手写的周报或测试报告抽取为候选 `RunDraft` JSON；
   - **强制“人工确认入库（Human-in-the-Loop）”**：未确认前只处于 `review_status = 'pending_review'`，防止模型误读配方比例污染课题实验库。
3. **Web 控制台 / CLI 轻量提交入口（后续与现有 Web 控制台集成）**
   - 在 Web 端新增“实验记录录入 / 课题看板”标签页，支持直接上传 `.xlsx` 或基于某一条历史 `Run` 点**“复制并微调创建新批次”**（自动填好 `parent_run_id` 和变动变量 `diff`），极大降低实验员填表负担。

---

## 5. 查询路由与推理升级：新增 Mode D（实验复盘与方案指导）

在现有 `Mode A`（精确物性查表）、`Mode B`（文献机理解释）、`Mode C`（物性筛选 + 机理）之上，规划新增 **`Mode D`（课题实验分析与下轮方案建议）**：

### 5.1 触发与范围门控（严格不干扰 Mode A/B/C）
- 仅当调用方**显式指定了课题上下文**（如 `project_code` / `caller_scope_filter = "project:..."`）且问题包含复盘/对比/方案设计意图（“复盘”、“对比批次”、“为什么失败”、“下一轮怎么做”、“怎么调配方/工艺”、“满足目标指标”）时触发 `Mode D`。
- 公开查询（`caller_scope_filter = "public"`）**永远看不到任何课题私有实验数据**，零数据串扰风险。

### 5.2 Mode D 混合推理流程（确定性统计 + 文献机理 + 严苛护栏）
1. **Step 1 — 课题全量确定性快照（纯 SQL，零大模型）**：
   - 拉取目标规格 `target_spec_json`、本课题全部 `experiment_runs` 的**配方矩阵 + 工艺参数 + 实测物性表 + 与目标的差距（Gap Table）**、以及所有 `overall_status = 'failed'` 和 `severity = 'blocker'` 的**历史红线清单**。
   - 自动计算相邻谱系（`parent_run_id -> run_id`）的**单变量差分效应（Observed Sensitivity）**（例如：`Run-03 -> Run-04` 仅偶联剂 `+1.0 wt%`，冲击 `+3.1 kJ/m²`，拉伸 `+8 MPa`）。
2. **Step 2 — 定向外部文献检索（复用现有 HybridRetriever）**：
   - 基于当前瓶颈性能（例如“缺口冲击不足” + 当前体系 `PA66 + 玻纤 + 次磷酸铝`）去公开 `PAPER / PATENT / TDS` 库做混合检索，召回可行的改性机理与文献参考窗口。
3. **Step 3 — 约束下生成结构化下轮方案（Next-Experiment Proposal）**：
   - 强制输出 4 个分离区块，**严禁把“外部文献推测”混装成“本课题已验证结论”**：
     1. **当前进度与目标差距表**（确定性渲染，附 `[run_code|prop_id]` 溯源）；
     2. **课题历史规律与避坑约束**（必须逐条引用本课题具体 `Run-XX` 成功/失败证据）；
     3. **下一轮推荐实验方案（建议 2~4 组对照，如 1 组基线复现 + 2~3 组单变量/正交探索）**：每组标明改动变量、建议区间、预期机理（标注 `[外部文献引用]` vs `[课题内推]`）、需关注的副效应；
     4. **待验证测试清单与风险提示**（提醒优先测哪些指标来证伪假设）。
4. **Step 4 — 反幻觉与物理约束核验（Deterministic Guardrails）**：
   - **配方守恒检查**：若建议配方按 `wt%` 给出，代码自动校验总和是否为 `100%`；
   - **安全/红线冲突检查**：若方案落入本课题 `blocker` 失败区间（或超过 `target_spec_json` 的加工温度上限），必须显式标红警告并说明差异点；
   - **严禁编造预测数值**：明确禁止模型杜撰“采用本方案后拉伸强度将精确达到 142.5 MPa”，只允许给出**方向性预期 + 历史实测区间 + 文献参考范围**。

---

## 6. 分期实施路线图（建议放在 Wave 5 之后按 Phase 推进）

| 阶段 | 代号 | 核心交付内容 | 依赖前置 | 预估工作量（Grok 并发） |
| --- | --- | --- | --- | --- |
| **Phase 1：地基与模板入库** | `Wave 6A` | `sql/003_project_experiment_schema.sql` 迁移、`domain/experiments.py` 校验模型、`LAB_EXPERIMENT` 权限隔离、标准 Excel/CSV 模板解析与 CLI 导入命令（`polymer-kb import-exp`）、100% 离线单测 | 无（独立于现有库表） | 2~3 条并行 Track |
| **Phase 2：课题查询与复盘看板** | `Wave 6B` | `GET /api/v1/projects/{code}/runs` 与 Gap/Delta 确定性对比 API、实验失败经验同步进 Milvus（带 `project_id` 过滤）、Web 端只读课题实验对比视图 | Phase 1 | 2 条并行 Track |
| **Phase 3：Mode D 方案推荐引擎** | `Wave 6C` | 路由扩展 Mode D、双源上下文拼装（课题 Delta + 外部论文机理）、配方守恒与红线核验器、CLI/Web Mode D 渲染与离线基准评测集（构造模拟课题的 10~15 轮实验演进数据做对抗验证） | Phase 2 + Wave 5 核验优化 | 3 条并行 Track |
| **Phase 4：闭环交互与高级分析** | `Wave 6D` | Web 端“复制批次微调录入”表单、非标 Word/PDF 实验周报 LLM 抽取 + 人工确认流、结合经典统计 DoE（正交表 / 响应面 / 贝叶斯优化建议，纯 Python/SciPy 确定性推荐与 LLM 机理解读结合） | Phase 3 | 按需立项 |

---

## 7. 待后期开工前与业务方确认的 4 个需求细节

等到正式立项开发 `Wave 6A` 前，建议先用 2 分钟明确以下 4 点（决定模板字段和校验规则）：
1. **你们课题日常记录数据的真实载体是什么？**（Excel 表格为主？Word 实验报告？还是已有 ELN/LIMS 系统导出的表格？）——如果有 1~2 份脱敏后的真实实验记录样本，直接按你们的字段设计模板，省去二次转换。
2. **配方计量习惯**：主要是质量百分比（`wt%`，严格加和 100%）还是橡塑行业常用的质量份数（`phr`，基体树脂定为 100 份，其余助剂按份添加），或者两者混用？
3. **重点关注的加工与表征类型**：以双螺杆挤出 + 注塑热塑性为主，还是包含热固性固化（如环氧/树脂固化曲线、DSC/DMA/流变）？
4. **保密边界**：是否需要多课题并发隔离（例如 A 组看不到 B 组数据），还是当前阶段先按单课题隔离即可？
