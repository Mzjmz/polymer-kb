# Polymer-KB 演进总账与待开工优化清单（Optimization Changelog & Backlog）

> **维护规则（最高治理铁律）**：
> 1. **AWR 全流程闭环强制令**：无论是每一次的**版本优化、性能优化、Bug 修复还是前端建设**，全部必须通过 **AWR**（`.awr/intake/work-ledger.yaml` 建单 → `awr work prepare/claim` 认领 → 实施与实测 → 落盘 `.awr/artifacts/*-report.json` 验收证据 → `awr work prepare-completion` / `awr work complete` 关单）进行全生命周期闭环管理，同时严守 `src/polymer_kb/` 与 `eval/` **零 `import awr`** 的物理隔离红线。
> 2. **三层协作开发模式铁律**：严格执行 **「`Neon (XHigh)` 做大脑 + `Helium (High)` 并发开发 + `Helium (XHigh)` 挑刺复审」**（疑难架构决策交 `Neon (XHigh)` 拍板），每次大改必须全量 `ruff` + `pytest` + 冻结 `v1` 对账 `total_diff=0` 后提交。
> 3. **双账同步**：每次验收提交前，必须同步更新本文档与 `.awr/intake/work-ledger.yaml`（对应工作项 ID：`W7B-01..03`、`W7C-01..04`、`W6D-01`）。
> 4. **当前最新基线**：`main @ 508080a`（`2026-12-22`，全量单测 **`681 passed`**、`ruff` 0 告警、冻结 `v1` 账本 `1055 + 22 / total_diff=0`）。

---

## 一、历次重大改动与验收台账（Wave 1 → Wave 7A）

### 全景进度总览

| 阶段 | Commit | 日期 | 主题摘要 | 全量单测 | 核心验收指标 |
| --- | --- | --- | --- | ---: | --- |
| **Wave 1 & 2** (`OPT-1/2`) | `13cea42` | 2026-12-15 | 噪声过滤、多牌号/干湿态、LaTeX/脚注修复、重试与别名缓存、`answerer.py`、`/api/v1/answer`、`/readyz` | `478 passed` | 冻结 E4b Structured Exact `95.2% → 100.0%`、Faithfulness `57.1% → 71.4%` |
| **Wave 3** (`OPT-3`) | `d0ce8d5` | 2026-12-16 | 104 篇论文隔离压测平台（`stress100`）、修复未见树脂放行、假 Mode-A 误杀（`66.7%→0%`）、大表分块与事务解耦、`answer-v3` | `492 passed` | 104/104 入库、Doc Hit@5 `11/12→12/12`、Faithfulness `4/12→8/12` |
| **Wave 4** (`OPT-4`) | `6a56806` | 2026-12-16 | 自适应单元格预算分块（`max_cells=30`）、17 族 Schema（`sql/002`）与 `PAPER` 级样品隔离、Mode B 二阶段逐句核验 | `529 passed` | Faithfulness **`11/12 (91.7%)`**、跨文档牌号碰撞 `7→0`、提取物性 `729→984`、并发 `16/16` |
| **文档归档** | `66e2f70` / `234face` | 2026-12-16 | 产出 100 篇三轮测试报告（`TEST_AND_OPTIMIZATION_REPORT.md`）与 Mode A/B/C 路由指南（`QUERY_MODES_EXPLAINED.md`） | `529 passed` | — |
| **统一问答入口** | `a4a8a97` | 2026-12-16 | 零依赖单页 Web 问答控制台（`GET /`）+ 统一终端 CLI（`polymer-kb ask/chat/serve`、`--profile`、`--direct`、密钥脱敏） | `544 passed` | `GET /` 零 CDN / 零 `innerHTML`、9 REST 端点不变、FastMCP 4 工具不变 |
| **Wave 5** (`OPT-5`) | `0134b9e` | 2026-12-22 | Mode B 二阶段“先查后判” JSON 差分核验（`answer-v5` + `answer-verify-v5`）、多文档多样性上限（`max_chunks_per_doc=2`）、引用论文短名胶囊 + 纯 DOM 轻 Markdown + 内联 SVG Favicon + 快速模式开关 | `570 passed` | 100 篇 Faithfulness **`11/12`（英文首次 3/3）**、`/api/v1/answer p95` 腰斩（`30.57s→15.98s`）、`pass` 路 `~1s`、8 线程并发 `p95` `3.84s→1.39s` |
| **Wave 6** (`6A/6B/6C`) | `869bb2b` | 2026-12-22 | **第四类数据源：课题全量实验数据 & Mode D 双源实验方案指导**——L5 增量迁移（`sql/003`）、纯标准库 7-Sheet `.xlsx`/CSV/JSON 模板读写与幂等入库、确定性 Gap/Delta/Redline 分析、Mode D 引擎与 4 道护栏、3 个 `/api/v1/projects/*` 端点、CLI `exp-template/import/advise`、Web Mode D 看板页签 | `614 passed` | 强课题作用域隔离（`public` 零泄漏）、9 步真库端到端联调全通、`stress100` 召回 5 篇真实公开文献 |
| **Wave 7A**（对抗修复包） | `508080a` | 2026-12-22 | 挑刺甲方全面审计后首轮止血（经 `Helium XHigh` 独立复审并清零全部 9 项必修缺陷）：修复 `LAB_EXPERIMENT` 同步崩溃与 64 字节 `scope_tag`、入库删旧块 `DELETE` outbox 与目标保护、Mode D 帕累托联合达标与 UL94/干湿态/失败批次门控、结构化红线与护栏重构、前端 4 段式引用 + 表格内引用切分 + 全量纯 DOM Markdown + 计时/取消、服务/Milvus 线程锁 + Windows 缓存重试 + 安全响应头 + 核验回退告警 + 非行首图表噪声精过滤 | **`681 passed`** | `exp-import --sync` 实入 Milvus **6/6 成功（0 失败）**、帕累托精准识破 `2/3`、5/5 证据点击 `200 found=True`、冻结 `v1` `1055+22 / diff=0` |

> 注：Wave 1–4 详尽基准与消融表见 [TEST_AND_OPTIMIZATION_REPORT.md](./TEST_AND_OPTIMIZATION_REPORT.md)；Wave 6 架构设计背景见 [PROJECT_EXPERIMENT_DATA_PLAN.md](./PROJECT_EXPERIMENT_DATA_PLAN.md)。

---

## 二、尚未开工任务清单（下次说“开工”直接按序并发执行）

### 优先级 1：Wave 7B — 学术论文数据召回率大跃迁包（解决 51.9% 数据丢弃）

> **背景证据**：`stress100` 104 篇论文审计显示，984 条抽取物性中 **511 条（51.9%）**因 `±`（均值±标准差，如 `195 ± 5 MPa`）被拒入 `pending_review`，**224/470 张表（47.7%）**因表头判定过严被跳过，脚注挂接率仅 **0.85%**，且 `MD`（28 条）/ `TD`（24 条）测试方向缩写被当成材料牌号。

**建议拆成 3 条文件零冲突 `Helium High` 并发 Track：**

- **Track 7B-1：支持 `mean ± sd`（均值±标准差）解析、存储与门控**
  - **涉及文件**：`sql/004_support_plus_minus_values.sql`（如扩展 `chk_mp_value_relation` 与 `chk_mp_searchable_value_valid` 支持 `plus_minus` 或在 `si_lower`/`si_upper` 存 `[mean-sd, mean+sd]` + `condition_extra_json` 存 `mean`/`sd`，绝不改 `001`！）、`src/polymer_kb/domain/intervals.py`、`src/polymer_kb/ingestion/verifier.py`、`src/polymer_kb/query/sql_builder.py`、`tests/test_wave7b_plus_minus.py`。
  - **验收目标**：`195 ± 5 MPa`、`195±5`、`195 +/- 5` 等学术均值±标准差写法正确解析为安全区间 `[190, 200]`（含显式 `mean` / `sd` 溯源），`stress100` 重抽后 `auto_approved` 可用率从 **22.3%（219/984）跃升至 55%+**，且 TDS 基准 `false_admissions` 严格保持 `0`、`21/21` 精确。
- **Track 7B-2：表格表头放宽 + 脚注模糊挂接 + 非牌号方向词过滤**
  - **涉及文件**：`src/polymer_kb/ingestion/table_grid.py`、`src/polymer_kb/ingestion/grade_resolver.py`、`src/polymer_kb/ingestion/extractor.py`、`tests/test_wave7b_table_and_grades.py`。
  - **验收目标**：
    1. 放宽 `has_valid_header` 规则（支持首行含单位/样本名但缺常规表头词的学术性能对比表），显著降低 `headerless_table_unmerged`（224/470）；
    2. 优化脚注匹配（支持 `a)`、`*`、`†`、`注：`、`Note:` 及跨块邻近匹配），将 `footnote_link_rate` 从 `0.85%` 拉升；
    3. 在 `grade_resolver.py` 过滤明显测试方向/样品占位词（`MD`、`TD`、`LD`、`WD`、`Control`、`Blank` 等），杜绝测试方向被当成材料牌号入库。
- **Track 7B-3：Mode C 压测补齐 + Mode B `005` 因果反转攻防 + `stress100` 脏索引清理**
  - **涉及文件**：`eval/stress100.py`、`src/polymer_kb/query/router.py`（修复 `router.py:1475` 提示词漏 `MULTI`、排查 `TPU Shore hardness` 与 `PEEK` 路由）、`tests/test_wave7b_eval_and_router.py`。
  - **验收目标**：
    1. 在 `eval/stress100.py` 补齐 **Mode C（结构化筛选 + 文献机理）** 专项压测用例（解决当前 `Mode C n=0` 盲区）；
    2. 用异构模型或增强因果检查攻克 `005` 因果反转（冲击 `12/12` Faithfulness），并排查 4/12 机理陷阱误拒答问题；
    3. 清理 `polymer_knowledge_chunks_stress100` 现有 13 张孤儿物性卡（`total_diff -> 0`）。

---

### 优先级 2：Wave 7C — 企业级生产加固与全流程 Web 交互包（支持研发团队内网多人真用）

> **背景证据**：对抗审计发现当前无鉴权（客户端可自报 `caller_scope_filter=project:xxx` 越权读私有课题）、无 PostgreSQL 连接池（单次请求新建 2~7 条 TCP 连接）、无 Web `.xlsx` 上传入口、无课题下拉选择器、无 SSE 流式进度、无 `pending_review` 在线审核界面。

**建议拆成 4 条文件零冲突 `Helium High` 并发 Track：**

- **Track 7C-1：服务端 API Key / 课题作用域绑定鉴权 + 课题发现**
  - **涉及文件**：`src/polymer_kb/api/auth.py`（新）、`src/polymer_kb/config.py`、`src/polymer_kb/api/app.py`、`src/polymer_kb/api/service.py`、`tests/test_wave7c_auth.py`。
  - **设计要点**：
    - 支持配置 `API_KEYS_JSON`（或环境变量映射：`token -> allowed_scopes: ["public", "project:pa66_fr_demo", ...]`）；本地单机默认 `dev_open_localhost` 模式向后兼容，一旦启用鉴权或绑定非 `127.0.0.1` 强制校验 `Authorization: Bearer <key>` / `X-API-Key`；
    - 彻底杜绝客户端伪造越权 `caller_scope_filter`；同时让 `GET /api/v1/projects` 自动返回当前 Token 有权访问的全部课题列表，驱动 Web 端课题下拉选择器！
- **Track 7C-2：PostgreSQL 连接池 + HTTP 生产防护（CORS / 限流 / 并发控制）**
  - **涉及文件**：`pyproject.toml`（评估引入 `psycopg_pool` 或轻量线程安全连接池实现）、`src/polymer_kb/db/connection.py`、`src/polymer_kb/api/app.py`、`tests/test_wave7c_pool_and_limits.py`。
  - **设计要点**：单次请求复用池化连接（将 2~7 次 TCP 握手降为 0）；按配置启用 `CORSMiddleware`；对高成本 LLM 端点（`/api/v1/answer`、`/api/v1/projects/{code}/advise`）增加令牌桶限流与并发信号量保护。
- **Track 7C-3：Web 端 `.xlsx` 拖拽上传导入 + 课题下拉列表 + `pending_review` 在线审核工作台**
  - **涉及文件**：`src/polymer_kb/api/app.py`、`src/polymer_kb/api/service.py`、`src/polymer_kb/api/ui.py`、`tests/test_wave7c_web_workflows.py`。
  - **设计要点**：
    1. 新增 `POST /api/v1/projects/import`（接受 `.xlsx`/`.json` 上传，先 `--dry-run` 预检展示校验报告，确认后落库并可选触发同步）；
    2. Mode D 页签增加课题下拉列表 + 一键下载空白/示例 `.xlsx` 模板按钮（`GET /api/v1/projects/template.xlsx`）；
    3. 新增轻量只读/审核端点 `GET /api/v1/review/queue` + `POST /api/v1/review/{review_id}/decision`（把 `review_cli.py` 能力搬上 Web，解决 755 条 `pending_review` 只能命令行审核的痛点）。
- **Track 7C-4：SSE 流式阶段进度（OPT-5.4）+ 多轮对话指代记忆**
  - **涉及文件**：`src/polymer_kb/api/app.py`、`src/polymer_kb/api/ui.py`、`src/polymer_kb/query/router.py`（可选轻量上下文重写）、`tests/test_wave7c_sse_and_multiturn.py`。
  - **设计要点**：
    1. 新增 `POST /api/v1/answer/stream`（`text/event-stream`），依次推送 `routing → retrieving → reranking → synthesizing → verifying → done` 阶段事件，让首字体感降至 `< 2s`；
    2. 为 Web 端与 `cli chat` 增加会话级多轮指代解析（如追问“那它在湿态下呢？”继承上一轮牌号/筛选条件）。

---

### 优先级 3：Wave 6D — 课题实验高级研发闭环（中长期）

- **Web 端“复制历史批次微调”表单**：基于 `Run-03` 一键克隆新批次，自动填入 `parent_run_id` 与变动变量 `diff`，不用每次打开 Excel。
- **非标 Word / PDF 实验周报半自动抽取**：复用 `DashScopeClient`（temperature 0 + 缓存）抽取候选 `RunDraft`，强制人工确认后再落正式课题表。
- **确定性统计 DoE 融合**：在 Mode D 中引入经典正交表 / 响应面 / 贝叶斯优化（纯 Python/SciPy 数值建议）+ LLM 文献机理解读，实现“数值寻优 + 化学机理”双引擎。

---

### 优先级 4：零星技术债与边缘打磨（顺手清零队列）

以下为 Wave 7A `Helium XHigh` 复审记下的非阻断小项，可在对应 Wave 顺手清理：
1. `src/polymer_kb/experiments/advisor.py`：精修多行表格设计逻辑列偶发的跨句 `wt%` 误合并（如 `[16.0, 48.5, 5.0]` 这种引用历史红线对比的段落）；避免 `GF 305C grade`（牌号后缀 `C`）误触温度护栏；支持倒装 `120 phr PA66` 校验。
2. `src/polymer_kb/cli.py`：`exp-import --sync` 支持仅按当前导入课题的 `doc_id` 前缀 drain outbox（避免顺带 drain 全库其他文档）；清理早期并行过渡遗留的 `_bind_api_classes()` / `_load_api_without_ui()` 脚手架。
3. `src/polymer_kb/clients/dashscope.py`：`_atomic_write_text` / `_load` 退避 `time.sleep` 移出 `_CACHE_IO_LOCK` 之外，避免高并发时阻塞无关缓存读写。
4. `src/polymer_kb/api/schemas.py`：对 `query` 增加前后空白裁剪校验（防止纯空格 `"   "` 绕过 `min_length=1`）。
5. `src/polymer_kb/ingestion/pipeline.py`：同步放宽 PDF 管线的 `_DOC_TYPES` 与 `scope_tag` 64 字节上限，支持把课题 PDF 检测报告直接走 PDF 管线归档到 `project:<code>`。
6. `src/polymer_kb/experiments/analytics.py`：`raw_fact` 实验物性如需支持在授权课题域内走 Mode A 精准查表，需在 `query/sql_builder.py` 中为显式 `project:*` 作用域放开 `raw_fact` 白名单（保持 `public` 域不变）。
7. **外部独立窗口改动提醒**：工作区存在未提交的 `src/polymer_kb/runtime.py`、`src/polymer_kb/config.py`、`tests/test_runtime_container.py`、`tests/test_unified_cli_lifecycle.py`、`docs/README_PLAIN.md`、`docs/architecture/`，按约定留待归属窗口自行核对提交。

---

## 三、下次开工速查命令（PowerShell）

```powershell
cd D:\codeSpace\BigModel\polymer-kb
$env:OPENBLAS_NUM_THREADS='1'; $env:OMP_NUM_THREADS='1'; $env:MKL_NUM_THREADS='1'

# 全量静态检查 + 回归 + 冻结基线核对（基线 681 passed）
.\.venv\Scripts\python.exe -m ruff check src tests eval
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --check
```

- **绝对红线**：绝不改 `sql/001_init_schema.sql` / `sql/002_expand_polymer_families.sql`、绝不改冻结 `data/eval/*`、绝不写默认 `polymer_kb` 库、`GET /healthz` 保持零 IO、`GET /` 保持 `include_in_schema=False`、FastMCP 严格保持 4 个工具。
- **推送到 GitHub**：当前本地 `main` 领先远程 `origin/main` 若干提交，确认无误后执行 `git push origin main` 即可同步。
