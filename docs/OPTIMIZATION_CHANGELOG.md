# Polymer-KB 演进总账与待开工优化清单（Optimization Changelog & Backlog）

> **维护规则（最高治理铁律）**：
> 1. **AWR 全流程闭环强制令**：无论是每一次的**版本优化、性能优化、Bug 修复还是前端建设**，全部必须通过 **AWR**（`.awr/intake/work-ledger.yaml` 建单 → `awr work prepare/claim` 认领 → 实施与实测 → 落盘 `.awr/artifacts/*-report.json` 验收证据 → `awr work prepare-completion` / `awr work complete` 关单）进行全生命周期闭环管理，同时严守 `src/polymer_kb/` 与 `eval/` **零 `import awr`** 的物理隔离红线。
> 2. **三层协作开发模式铁律**：严格执行 **「`Neon (XHigh)` 做大脑 + `Helium (High)` 并发开发 + `Helium (XHigh)` 挑刺复审」**（疑难架构决策交 `Neon (XHigh)` 拍板），每次大改必须全量 `ruff` + `pytest` + 冻结 `v1` 对账 `total_diff=0` 后提交。
> 3. **双账同步**：每次验收提交前，必须同步更新本文档与 `.awr/intake/work-ledger.yaml`（对应工作项 ID：`W7B-01..03`、`W7C-01..04`、`W6D-01`、`GW-01..06`、`W7D-01..03`、`W7E-01..03`、`W7F-01`）。
> 4. **当前最新基线**：`main @ b377d44`（`2026-12-23`，全量单测 **`1085 passed, 1 skipped`** + `web 36 passed`、`ruff` 0 告警、冻结 `v1` 账本 `1055 + 22 / total_diff=0`、`stress100` 账本 `19384 + 174 / total_diff=0`）。

---

## 一、历次重大改动与验收台账（Wave 1 → Wave 7F 全量路线图 100% 完成）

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
| **Wave 7A**（对抗修复包） | `508080a` | 2026-12-22 | 挑刺甲方全面审计后首轮止血（经 `Helium XHigh` 独立复审并清零全部 9 项必修缺陷）：修复 `LAB_EXPERIMENT` 同步崩溃与 64 字节 `scope_tag`、入库删旧块 `DELETE` outbox 与目标保护、Mode D 帕累托联合达标与 UL94/干湿态/失败批次门控、结构化红线与护栏重构、前端 4 段式引用 + 表格内引用切分 + 全量纯 DOM Markdown + 计时/取消、服务/Milvus 线程锁 + Windows 缓存重试 + 安全响应头 + 核验回退告警 + 非行首图表噪声精过滤 | `681 passed` | `exp-import --sync` 实入 Milvus **6/6 成功（0 失败）**、帕累托精准识破 `2/3`、5/5 证据点击 `200 found=True`、冻结 `v1` `1055+22 / diff=0` |
| **Wave 7B**（`W7B-01/02/03`，学术召回率跃迁包） | `c328de6` | 2026-12-22 | **3 路 `Helium High` 并发 + `Helium XHigh` 挑刺复审（拦截并清零 4 项 M1–M4 阻断项）**：(1) 新增幂等迁移 `sql/004_support_plus_minus_values.sql` 与 `PAPER` 专用 `mean ± sd` 安全区间 `[mean-sd, mean+sd]` 解析/核验/冲突门控（默认关闭 100% 兼容 PRD v2.5，严禁 `TDS/PATENT/LAB_EXPERIMENT`）；(2) 放宽学术对比表表头识别 + 多标记/邻近脚注挂接 + `MD/TD/Control/Blank/NR/CD` 非牌号方向占位词过滤；(3) `eval/stress100.py` 补齐 Mode C 4 用例复合压测 + 修复 `router.py` 17 族漏 `MULTI` 与动词误判牌号 + 清理 `stress100` 13 张孤儿物性卡 | `801 passed` | `stress100` 活跃 `auto_approved` **`219→580`（`22.3%→54.7%`，2.45×）**、`PAPER` `auto_approved` **`154→503`（+226.6%）**、**331 条 `plus_minus` 自动通过**、有效表头 `246→302`（`52.3%→64.3%`）、脚注键 `5→9`（+80%）/ 绑定 `132→269`（+104%）、活跃 `MD/TD=0`、`property_cards` `90→174` 且 `total_diff=0`；TDS `false_admissions=0` & `21/21` 精确；Mode B `Doc Hit@5=12/12`、`Faithfulness=11/12`（英文 `3/3`）、`Abstention=6/6`、引用 `57/57 (100%)`；Mode C `4/4` 路由与牌号全中、`/api/v1/answer p95=7.00s`、8 线程并发 `16/16` (`p95=0.74s`)；冻结 `v1` `total_diff=0` |
| **Wave 7C Phase 1**（`W7C-01/02/04`，生产加固 + 连接池 + SSE 流式与多轮记忆） | `fb1181d` | 2026-12-22 | **3 路 `Helium High` 并发 + `Helium XHigh` 两轮挑刺复审终审 `APPROVE`（清零 7 项 P1 必修 MF-1~MF-7 + R-1/R-2 回归 + 6 项顺手加固）**：(1) `W7C-01` 复用并加固 `api/auth.py`（拒绝 NUL 与通配符 `project:*` 走私、跨课题 `/snapshot`&`/advise` `403` 门控），新增 `list_projects_for_scopes` 与 `GET /api/v1/projects`（含 `?discover=true`）按授权自动发现课题；(2) `W7C-02` 零额外依赖实现每 DSN 线程安全 LIFO PostgreSQL 连接池（无锁 IO、归还无条件 `SET search_path TO public`、`>30s` 探活、关闭竞态防泄漏），`api/middleware.py` 新增有界内存 `TokenBucketRateLimiter`（`429 + Retry-After`）与 SSE 断连信号量托管，`clients/dashscope.py` 缓存退避移出 `_CACHE_IO_LOCK` 且 `BaseException` 清理 `.tmp`；(3) `W7C-04` 新增 `POST /api/v1/answer/stream` SSE 阶段进度流（`routing→retrieving→reranking→synthesizing→verifying→done`、脱敏日志 + 泛化错误帧、保活心跳）、零 LLM 确定性多轮指代解析器 `query/multiturn.py`（防未支持族/泛化问句/`其它`/哑 `it` 污染，精确解析 `前者`/`后者`/比较符继承/UL94）、纯 DOM Web 实时进度条 + CRLF 拆块安全解析 + 自动降级同步 + CLI `chat` `/reset` 多轮记忆 | `889 passed` | `stress100` 活库 16 线程 64 次查询 **`132.1ms`**（`created=16, reused=48, active=0, search_path={'public'}`）；活库鉴权发现 `pk-pub→0` / `pk-pa66→['pa66_fr_demo']` / 跨课题与通配符走私均 **`403`**；活库 SSE 首包 **`TTFT=3.6ms`**（目标 `<2000ms`）且多轮准确改写 `'那它在湿态下呢？'→'Zytel 70G33L 的湿态拉伸强度是多少？'`；`/healthz` 零 IO、FastMCP 严格 4 工具、15 路径 OpenAPI 与 `GW-04` 零冲突、冻结 `v1` `total_diff=0` |
| **Wave 7C Phase 2**（`W7C-03`，Web 模板/上传导入 & 人工审核工作台） | `72f1c5b` | 2026-12-22 | **2 路 `Helium High` 并发 + `Helium XHigh` 两轮挑刺复审终审 `APPROVE`（拦截并清零全部 3 项 P0 + 7 项 P1 必修缺陷与 P2 细节）**：(1) 新增零 IO `api/workflows.py` 暴露 4 个工作流接口（`include_in_schema=False` 严守 15 路径 OpenAPI）：`GET /api/v1/projects/template.xlsx`（示例/空白模板下载）、`POST /api/v1/projects/import`（`.xlsx`/`.json` 分块限流 10 MiB、30 MiB Zip-Bomb + 路径穿越 + UTF-8/UTF-16 DTD/ENTITY 拦截 + 迭代 XML 解析 + NUL 检查 + 前置 RBAC + `psycopg.conninfo` 冻结 `v1` 写保护与 admin 覆盖 + `run_in_threadpool` 异步卸载 + 按导入 `doc_ids` 精确 drain outbox）、`GET /api/v1/review/queue`（作用域隔离分页筛选）、`POST /api/v1/review/{review_id}/decision`（复用 `review_cli` 事务与 Defense B、拦截 `supersede_existing` 跨作用域 IDOR 与外域冲突 ID 泄露、`dismiss` 仅限非物性行）；(2) 升级纯 DOM `api/ui.py` 新增内存 API Key 透传、Mode D 授权课题下拉选择器、模板一键下载、拖拽上传两步预检入库与第 3 页签「人工审核工作台」（0 `innerHTML` / 0 CDN / 0 `localStorage` / `node --check` 0 错） | **`915 passed`** | `stress100` 活库实测：模板下载 `9269B`/`5486B`、`.xlsx` 预检 `valid=True`、开放审核队列实时读取 **`total=1090`**、`reader→403`、跨课题 IDOR `→404`、冻结 `v1` 写入 `→409 FROZEN_V1_WRITE_BLOCKED`；15 路径 OpenAPI 与 `GW-04` 零冲突、冻结 `v1` `total_diff=0` |
| **统一公共入口**（`GW-01..GW-05`，Single-Port Gateway & React Portal） | `GW-01 @ 7e2e2fd` / `GW-02 @ 92296ba` / `GW-03 @ b7f05c3` / `GW-04 @ 71dfaa5` / `GW-05 @ a4ed9f2` | 2026-12-23 | **五步演进交付单端口统一公共入口（全程 `Neon XHigh` 大脑 + `Helium High` 并发 + `Helium XHigh` 挑刺复审 + AWR 证据闭环）**：(1) `GW-01` 统一运行时容器 `runtime.py`、网关配置项与全生命周期 `polymer-kb` CLI；(2) `GW-02` 单端口 REST + Streamable HTTP `/mcp`（严格 4 原子工具）、API Key/Role/Scope 鉴权与 Fail-Closed 非回环绑定护栏、纯 ASGI 治理中间件（`X-Request-ID`、统一 `error_envelope`、CORS、并发信号量、审计日志、密钥脱敏）；(3) `GW-03` 3 个只读目录接口 `/api/v1/catalog/{overview,documents,grades}` 与默认关闭的可选 OpenAI 兼容层 `/v1/{models,chat/completions}`（`stream=false/true`）；(4) `GW-04` 独立 `web/` React+TS+Vite V3 聚合物科技门户 SPA（`/`、`/explorer`、`/catalog`、`/integrations`，`钛白/碳纤/偏光` 3 套零蓝可切换色板，API Key 仅存 `sessionStorage`，缺失 `web/dist` 自动回退 `ui.py`，`HEAD`/`GET` 静态安全托管）；(5) `GW-05` 多阶段 `Dockerfile`（非 root UID/GID `10001` + `/healthz`）、`.dockerignore`、`docker-compose.gateway.yml` 叠加编排（保留 `docker-compose.yml` 4 容器基线）、`deploy/Caddyfile` & `deploy/nginx.conf` 流式无缓冲反代模板、`.env.example` 与 `docs/GATEWAY_GUIDE.md` / `USAGE_GUIDE.md` 交付手册 | **`921 passed`**（+ `web 13 passed`） | 冻结 `v1` 对账 `1055+22 / total_diff=0`；全仓 `ruff` 0 告警、零 `import awr`、零 CDN / 零 `innerHTML` / 零科技蓝；单端口 `8019` 活库全协议冒烟全通（Web SPA `GET/HEAD` + 401/403/200 鉴权与 Scope + Catalog 17 族/17 词表 + 真实 `fastmcp.Client` HTTP `/mcp` 4 工具 + OpenAI `/v1` 同步与 SSE）；真实浏览器 4 页交互 0 报错；`docker compose config` 退出码 `0` |
| **Wave 6D**（`W6D-01`，统计 DoE 融合 + Web 复制批次微调 + 非标周报人工确认流） | `fc7ec00` | 2026-12-23 | **3 路 `Helium High` 并发开发 + 3 路 `Helium High` 并发修复 + `Helium XHigh` 独立对抗复审终审 `APPROVE`（清零 1 项 P0 + 8 项 P1 + 1 项 UI 回归与多项 P2）**：(1) 新增确定性统计 DoE 引擎 `experiments/doe.py`（正交表 L4/L8/L9、响应面 RSM CCD、最速上升，纯 stdlib + numpy，支持 `wt%`/`phr` 归一化折算、不兼容单位跳过不补零、`°C/K/°F` 温控上限原生单位钳制、配方守恒与 `wt%`/`phr` 红线避让）并深度融合进 Mode D（`advisor.py`）；(2) 新增 `experiments/clone_and_draft.py` 与零 IO `api/wave6d.py`（4 个 `include_in_schema=False` 端点：`/doe`、`/runs/clone`、`/report-drafts/extract`、`/report-drafts/{review_id}/confirm`），支持基于历史 Run 复制微调自动维护 `parent_run_id` 与 `changed_variables` diff、配方守恒与 `sql/003` `VARCHAR` 长度校验、严防 `NaN`/`Infinity`/`NUL` 注入 PG JSONB、冻结 `v1` 写保护（`409`）与 `DashScopeClient` 上下文管理器防泄漏；(3) 支持 `.docx`（流式防 Zip-Bomb/XXE `ET.iterparse`）/ `.pdf`（`pypdf` 页数与字符双上限）/ `.md`/`.txt` 非标实验周报抽取，严格遵守暂存零写 L5 铁律（仅落 `raw_documents(PROJECT_REPORT)` + `parsed_blocks` + `review_queue(status='open')`），经人工 JSON 复核修改并重新计算 diff 后方可确认入库；(4) 升级纯 DOM `api/ui.py` 新增 DoE 推荐表格与「一键预填至克隆表单」、克隆微调编辑器（实时 `wt%` 守恒与 `si_value` 保留）及周报暂存/人工确认/驳回面板（0 `innerHTML`/CDN/`localStorage`，`node --check` 0 错） | **`956 passed`** | `stress100` 活库 PG16 端到端实测：`pa66_fr_demo` 产出 `orthogonal_l8` 4 候选（`wt_sum=100%` 且避开 `Run-02` `16 wt%` ADP 红线）、克隆预检精准 diff 与 `90%` 守恒拦截、冻结 `v1` 写入返回 `409 FROZEN_V1_WRITE_BLOCKED`、事务回滚实测暂存 `experiment_runs +0`（零写 L5）且人工确认写入 `+1` + `review_queue='resolved'`；15 路径 OpenAPI 与 `GW-04` SPA 零冲突、冻结 `v1` `1055+22 / total_diff=0` |
| **Wave 7D**（`W7D-01/02/03`，优先级 4 技术债清零 + Mode C 100% 机理与引用 + 因果极性防线） | `37d35db` | 2026-12-23 | **3 路 `Helium High` 并发开发 + 3 路 `Helium High` 并发修复 + `Helium XHigh` 两轮挑刺复审终审 `APPROVE`（清零全部 7 项 P1 缺陷与 P2 细节）**：(1) `W7D-01`：`advisor.py` 精修 Markdown 表格跨列/跨句 `wt%` 隔离（防历史对比绕过与 col-0 红线作用域）、拆列 `phr` 表格校验与 `PE wax` 防误报、裸 `C` 牌号 vs 前后文温控关键词精判；`cli.py` `exp-import --sync` 精确按导入课题 `LAB_EXPERIMENT` `doc_ids` drain outbox（保留 `_bind_api_classes` 垫片）；`api/schemas.py` `QueryText` 前后去空白并拦截 `\x00` 与零宽空白（422）；`ingestion/pipeline.py` 放宽 `_DOC_TYPES` 至 `LAB_EXPERIMENT/PROJECT_REPORT` 与 `scope_tag` 64 字节上限（严拒空/全空白降级为 `public`）；(2) `W7D-02`：`query/sql_builder.py` 严格正则 `_is_explicit_project_scope` 仅在合法 `project:<code>` 且 `min_trust_level=None` 时为 Mode A 放行 `raw_fact`（23 组对抗探针全拦截 `public/internal/通配符/注入`）；`eval/stress100.py` 全量 Section 3 审计 SQL 与 `_noise_forensics` 补齐 `is_latest_revision IS TRUE` 并独立展示 `historical_superseded_count`；(3) `W7D-03`：`query/retriever.py` 为 Mode C 新增 `extract_mechanism_subquery` + 三阶机理回退（`[带家族前缀 -> 纯机理子句 -> 原问句]`）+ 强制 `include_property_cards=False` + 统一单次 `reranking` SSE 阶段包装；`query/answerer.py` 升级 `answer-v6` / `answer-verify-v6` 多变量反向极性（中间量+终态量）与禁止虚构括号举例防线 | **`1008 passed`** | `stress100` 活库端到端实测：**Mode C 4/4 路由、4/4 牌号、`mechanism_present` 由 `2/4 → 4/4 (100%)`、`verified_citations` 由 `19/23 (82.6%) → 27/27 (100.0%)`**；`project:pa66_fr_demo` Mode A 实查 `3` 条 `raw_fact`（`public`/`model_extracted` 严格 `0` 条）；活跃统计 `superseded=0`（`auto_approved=580`，历史 `915` 独立归档）；`005` 无缓存实测彻底消除核心 SME 因果反转（正确输出“增大转速或减小加料量可提高 SME”）；全仓突破千测 **`1008 passed`**、冻结 `v1` `1055+22 / total_diff=0` |
| **统一公共入口精修**（`GW-06`，毒舌甲方实机对抗 14 项问题清零） | `98a0142` | 2026-12-23 | **3 路 `Helium High` 并发精修 + `Helium XHigh` 两轮挑刺复审 `NO_P0_P1_FOUND`（清零 6 项 P1）+ `Helium XHigh` 毒舌甲方实机多轮复测打分**：(1) **后端**：`list_catalog_grades` 厂商过滤升级为安全转义 `ILIKE`（`BASF` 命中 `BASF-Bench`）并新增可选 `has_manufacturer` 真后端全局分页筛选（`商业 TDS 牌号` vs `论文试样`）；`answerer.py` 核验差分删句后自动清洗孤立标点与孤立引用行；(2) **问答与溯源**：替换必拒答示例为 `v1` 必命中双轨示例（`Mode C · 环氧物性与阻燃机理` + `Mode B · PC 无卤阻燃机理`）；Mode A 7 列表置顶并折叠原始键值回显；引用清单去重（`×N`）并严格分离绿色 `硬门控放行` 与紫色 `原文出处已核对`；接入 `POST /api/v1/answer/stream` 真实 5 阶段进度条（优雅 EOF 零 `ERR_ABORTED` + 404/405 自动降级同步）；`EvidenceDrawer` 扩宽 `860/1160px`（关闭复位）、自动居中滚动高亮、去重 `1)1`/`2)2` 脚注并清洗 `$g/cm^{3}$`/`kJ/m2` 单位；(3) **工作台与暗黑质感**：画布扩宽至 `1140px`/`1340px`（正文 `78ch`）；`/explorer` 合并统一可排序对比表 + 干湿态快捷过滤 + 5 组 17 物性 `<optgroup>` + 消除静默锁家族；`/catalog` 17 族活跃置顶并折叠 13 项零文档族 + 中文解析/审核态 + URL 带参跳筛选；`/integrations` 均衡双列 + Tab 代码块（动态端口与零截断换行）+ 可展开 4 MCP 原子工具 Schema；`碳纤` 暗黑主题 `color-scheme: dark` 与暗色细滚动条 | **`1011 passed`**（+ `web 21 passed`） | **`Helium XHigh` 毒舌甲方实机逐页复测总分由 `54/100 → 84/100 → 92/100`（+38 分，跨越 90 分交付线）**：0 HTTP 4xx/5xx、0 `ERR_ABORTED`、0 Console Errors；Mode C 双轨绿/紫同屏分离；`/catalog` 真后端全局分页 `9 + 60 = 69` 与 KPI 严丝合缝；全仓 `ruff 0`、`tsc 0`、`vite build 0`、零 CDN / 零 `innerHTML` / 零科技蓝 / 零 `import awr`；冻结 `v1` `1055+22 / total_diff=0` |
| **Wave 7E**（`W7E-01/02/03`，零精度损失极速响应 + 全模式真 Token 流式） | `66e9bf9` / `57d9aa7` / `5f2f7b0` | 2026-12-23 | **三子波段每波 2 路 `Helium High` 并发 + `Helium XHigh` 独立对抗复审终审全 `APPROVE`（累计拦截并清零 13 项 P1：W7E-01 2 项 + W7E-02 4 项 + W7E-03 7 项）**：(1) `W7E-01`：`AnswerRequest` 默认懒加载 Mode A 补充上下文（保留 `RoutedQueryRequest=True` 兼容）；Mode C 解析门控前置 + 有界线程池（`max_workers=4`）PG 硬门控与文献机理检索真并行（拒答非阻塞 detach）+ Tier-1/2 单次 Batch Embedding + 提前 `on_structured` 回调；DashScope 连接池 Keep-Alive + 有界内存 Embedding LRU（2048）；大小写敏感 NFKC+空格规范化严格精确回答缓存（512，绑定 `scope_tag` + 四表 `corpus_gen_id` + 全请求判别因子）；(2) `W7E-02`：`DashScopeClient.stream_chat`（`stream=True` + `temperature=0` + 四重脏缓存门控 + 截断/HTML 200 抛错）；`< 1 ms` 确定性符号预检 Linter（数值/千分位/区间/括号举例/化学式/程度升级词喂给 Stage 2）与零 LLM 原文句窗直摘（自动带尾随转折条件句）；升级 `/api/v1/answer/stream`（兼容 `stage/done/error`，新增 `structured/evidence/token` 与 `verification_status`/`verification_patch_count`）、OpenAI `/v1/chat/completions` 真流式与新增 Mode D 流式 `/api/v1/projects/{code}/advise/stream`（404 作用域一致 + 预检 `public` 权限降级 + 断连安全释放槽位）；(3) `W7E-03`：React V3 门户 `web/` 与纯 DOM `api/ui.py` 全量接入 Mode A/C 物性秒出、可折叠原文直摘、真逐字流式渲染、琥珀「待二阶段事实核验」→「已通过/已自动纠偏 N 处/回退/快速」徽章与 Mode D 流式 + 待护栏警示徽章（含跨 Key/跨课题/取消/RAF/半途断流全套防串写护栏） | **`1074 passed`**（+ `web 24 passed`） | **`stress100` 无缓存实机测速（原 27.02s 截图原题）**：Mode A 冷查 **`86.0 ms`**（复查 **`~15 ms`**）；Mode C 首包 `4.2 ms`、**硬门控物性首屏 `18.8 ms`（`1437×` 提速）**、原文直摘 `2.85 s`、**机理首字 `3.65 s`（检索后 LLM TTFT `807 ms`，90 帧实时增量，`verified_patched` 自动纠偏 1 处）**、精确缓存命中 **`14.7 ms`**；Mode D `/advise/stream` 首屏快照+DoE **`37.1 ms`**、首字 **`2.21 s`**（418 帧）；**严守 `qwen-plus` + `temperature=0` + 完整二阶段事实核验（零精度损失）**；OpenAPI 严守 15 路径、FastMCP 4 工具、`/healthz` 零 IO、零 CDN/零 `innerHTML`/零科技蓝/零 `import awr`；冻结 `v1` `1055+22 / total_diff=0` |
| **Wave 7F**（`W7F-01`，Mode A 同义词谓词去重 + 全表格保守合并 + 多条件桶动态差异高亮） | `b377d44` | 2026-12-23 | **3 路 `Helium High` 并发 + `Helium XHigh` 两轮挑刺复审终审 `APPROVE`（清零全部 7 项 P1 + P2 细节）**：(1) `query/router.py` 新增相邻同属性双语同义词合并（禁止跨换行）、单一用途标准族白名单（`UL 94`/`IEC 62631`/`ISO 294`/`ASTM D955` 等）、跨度边界距离与分句归属约束的 `_nearest_standard` 及 `-0.0` 规范化 `_dedupe_predicates`（确定性与 LLM 解析器双覆盖），严格保留 `pg_gate.py`/`conditions.py` 既定契约不变；(2) React V3 `web/`（新增 `utils/conditions.ts`，升级 `PropertyFactTable`/`QaStudioPage` 含流式预览/`ExplorerPage` 容差与角色分桶/`EvidenceDrawer`）与纯 DOM `api/ui.py` 全量落地按 `prop_id` 保守去重（`possible_overlap` 优先）、8 维 NULL 感知容差多条件动态差异说明（忽略纯角色拆分）、表格差异标签琥珀高亮 + 缺失维度 `未标注` 标签、原型链安全查表，以及严格过滤 `stat_*`（大小写不敏感）/`_*`/嵌套对象的 `condition_extra_json` 安全展示并重建 `web/dist` | **`1085 passed`**（+ `web 36 passed`） | 冻结 `v1` 活库实测：**`列出阻燃等级为 UL94 V-0 的 PC 牌号` 由 2 重复谓词/6 行收敛为 1 谓词/3 条唯一放行行**（动态点明 `Makrolon 2805` 试样厚度 `1.6 mm` vs `3 mm` 差异并仅高亮该牌号厚度标签）；**`筛选热变形温度 HDT 高于 200 °C 的 PA66 牌号` 从解析失败修复为精准命中 8 条**；`Tg + UL94` 零标准串扰；`ruff 0`、`tsc 0`、`vite build 0`、零 CDN/零 `innerHTML`/零科技蓝/零 `import awr`；冻结 `v1` `1055+22 / total_diff=0`；AWR **45/45** 全部闭环 |

> 注：Wave 1–4 详尽基准与消融表见 [TEST_AND_OPTIMIZATION_REPORT.md](./TEST_AND_OPTIMIZATION_REPORT.md)；Wave 6 架构设计背景见 [PROJECT_EXPERIMENT_DATA_PLAN.md](./PROJECT_EXPERIMENT_DATA_PLAN.md)。

---

## 二、尚未开工任务清单（下次说“开工”直接按序并发执行）

### ~~优先级 1：Wave 7B — 学术论文数据召回率大跃迁包~~（✅ 已完成 @ `c328de6`，AWR `W7B-01/02/03` 已全部闭环验收）

> **实测验收摘要**：104 篇 `stress100` 隔离库迁移 `sql/004` 并启用 `--allow-paper-plus-minus` 重抽 + 全量同步后：活跃 `auto_approved` 由 **`219/984 (22.3%)` 跃升至 `580/1061 (54.7%)`**（`PAPER` 由 `154 → 503`，**+226.6%**，331 条 `plus_minus` 自动通过，实测 `PLA tensile strength >= 60 MPa` 从 0 条恢复为 2 条论文真实物性）；有效表头 `246 → 302`（`52.3% → 64.3%`）；脚注键 `5 → 9`、绑定脚注标记 `132 → 269`；活跃 `MD/TD/Control/Blank/NR/CD` 脏牌号清零为 `0`；Milvus 孤儿卡 13 张清零至 `total_diff=0`（`property_cards 90 → 174`）；Mode C 4 用例复合压测路由与目标牌号 `4/4` 命中；8 线程并发 `16/16` (`p95=743.6ms`)。遗留 3 项非阻断长尾（Mode C 4/23 未核验引用与 `mechanism_present=2/4`、`stress100.py` Section 3 历史旧版本计数过滤、`005` 因果反转）已透明转入下方优先级 4 跟踪。

---

### ~~优先级 2：Wave 7C — 企业级生产加固与全流程 Web 交互包~~（✅ 全部 4 项 `W7C-01/02/03/04` 已闭环验收！现已解锁 **`W6D-01`**）

- ~~**Track 7C-1 (`W7C-01`)**~~ ✅ **已完成 @ `fb1181d`**
- ~~**Track 7C-2 (`W7C-02`)**~~ ✅ **已完成 @ `fb1181d`**
- ~~**Track 7C-4 (`W7C-04`)**~~ ✅ **已完成 @ `fb1181d`**
- ~~**Track 7C-3 (`W7C-03`)**~~ ✅ **已完成 @ `72f1c5b`**（落地 `GET /api/v1/projects/template.xlsx`、`POST /api/v1/projects/import`、`GET /api/v1/review/queue`、`POST /api/v1/review/{review_id}/decision` 与纯 DOM Web 课题下拉/拖拽上传/人工审核第 3 页签，经 `Helium XHigh` 两轮复审清零 10/10 P0/P1 并完成 AWR 证据归档）。

---

### ~~优先级 3：Wave 6D — 课题实验高级研发闭环~~（✅ 已完成 @ `fc7ec00`，AWR `W6D-01` 已闭环验收！全部 `evolution-goal` 与 `GW-01..05` 路线图已 100% 达成）

- ~~**Web 端“复制历史批次微调”表单**~~ ✅ **已完成 @ `fc7ec00`**（`POST /api/v1/projects/{project_code}/runs/clone` + 纯 DOM 克隆微调卡片，自动计算 `parent_run_id` 与 `changed_variables`，实时校验 `wt%` 守恒、`si_value` 与 `VARCHAR` 长度）。
- ~~**非标 Word / PDF 实验周报半自动抽取**~~ ✅ **已完成 @ `fc7ec00`**（`POST /api/v1/projects/{project_code}/report-drafts/extract` + `confirm`，支持 `.docx`/`.pdf`/`.md`/`.txt` 安全抽取，严格零写 L5 暂存 `review_queue` 并在人工确认后落 formal 表）。
- ~~**确定性统计 DoE 融合**~~ ✅ **已完成 @ `fc7ec00`**（`experiments/doe.py` 正交表 L4/L8/L9 + RSM CCD + 最速上升 + 红线/温控/守恒约束，接入 `GET /api/v1/projects/{project_code}/doe` 并与 Mode D 机理解读双引擎融合）。

---

### ~~优先级 4：零星技术债与边缘打磨~~（✅ 已全部清零 @ `37d35db`，AWR `W7D-01/02/03` 已全部闭环验收！项目 40/40 工作项达成 100% 完成）

1. ~~`src/polymer_kb/experiments/advisor.py`：表格跨列/跨句 `wt%` 隔离、防 `GF 305C grade` 误触温控护栏、倒装/拆列 `phr` 校验~~ ✅ 已在 Wave 7D (`W7D-01 @ 37d35db`) 完成。
2. ~~`src/polymer_kb/cli.py`：`exp-import --sync` 精确按当前导入课题 `LAB_EXPERIMENT` `doc_ids` drain outbox（`_load_api_without_ui` 已移除，`_bind_api_classes` 保留为兼容垫片）~~ ✅ 已在 Wave 7D (`W7D-01 @ 37d35db`) 完成。
3. ~~`src/polymer_kb/clients/dashscope.py`：`_atomic_write_text` / `_load` 退避 `time.sleep` 移出 `_CACHE_IO_LOCK` 之外~~ ✅ 已在 Wave 7C (`fb1181d`) 完成。
4. ~~`src/polymer_kb/api/schemas.py`：`QueryText` 前后空白裁剪并拦截纯空白 / `\x00` / 零宽字符~~ ✅ 已在 Wave 7D (`W7D-01 @ 37d35db`) 完成。
5. ~~`src/polymer_kb/ingestion/pipeline.py`：放宽 `_DOC_TYPES` 至 `LAB_EXPERIMENT`/`PROJECT_REPORT` 与 `scope_tag` 64 字节上限，严拒空/全空白降级为 `public`~~ ✅ 已在 Wave 7D (`W7D-01 @ 37d35db`) 完成。
6. ~~`src/polymer_kb/query/sql_builder.py`：显式合法 `project:<code>` 作用域放开 Mode A `raw_fact` 白名单（`public`/`internal`/通配符/`min_trust_level` 保持严锁）~~ ✅ 已在 Wave 7D (`W7D-02 @ 37d35db`) 完成。
7. ~~**Wave 7B 实测透明遗留项（3 项长尾）**~~ ✅ 已在 Wave 7D (`W7D-02/03 @ 37d35db`) 闭环：
   - **Mode C 复合查询**：三阶机理子查询回退 + 强制 `include_property_cards=False`，`stress100` 活库实测 `mechanism_present` **`2/4 → 4/4 (100%)`**、`verified_citations` **`19/23 (82.6%) → 27/27 (100.0%)`**；
   - **`eval/stress100.py` Section 3 审计 SQL**：全量补齐 `is_latest_revision IS TRUE`（含 `_noise_forensics`），活跃 `superseded=0` 且历史 `915` 独立归档至 `historical_superseded_count`；
   - **Mode B `005` 因果反转**：升级 `answer-v6` / `answer-verify-v6` 后无缓存活库实测已彻底消除核心 SME 因果反转（正确表述“增大转速或减小加料量可提高 SME”）；透明记录极微小残余点——LLM 偶将正文中“实验因素水平列表（100/200/300/400 rad/min）”映射为定性过高区间举例，留作后续提示词符号化（用 `N` 替代具体数字占位）微调项。
8. **统一公共入口演进同步说明**：`GW-01..GW-05` 已全部合入 `main`（`7e2e2fd`、`92296ba`、`b7f05c3`、`71dfaa5`、`a4ed9f2`）并完成 AWR 证据归档与闭环验收。

---

### ~~优先级 5：Wave 7E — 零精度损失极速响应与全模式真 Token 级流式体验包~~（✅ 全部 3 项 `W7E-01/02/03` 已闭环验收！全仓 **44/44 AWR 工作项 100% 完成**）

> **详细设计文档**：[WAVE_7E_SPEED_AND_STREAMING_PLAN.md](./WAVE_7E_SPEED_AND_STREAMING_PLAN.md)
> **立项背景与实机验收结论（2026-12-23）**：针对实测 `27.02 s` Mode C 冷查询，经本机探针实测与 `Helium (XHigh)` 独立对抗评审否决高风险非 RAG 捷径后，以**零精度妥协、零新增重依赖、零 Schema 破坏**交付三轨极速与真 Token 级流式方案。实机无缓存基准：**Mode A 冷查 `86.0 ms`（复查 `15 ms`）、原 27.02 s Mode C 物性首屏 `18.8 ms` / 机理首字 `3.65 s`（检索后 TTFT `807 ms`，自动纠偏 1 处）/ 精确缓存 `14.7 ms`、Mode D 首屏快照+DoE `37.1 ms` / 首字 `2.21 s`**。
> **核心铁律**：**坚守 `qwen-plus` 默认模型 + `temperature=0` + 完整 Stage 2 二阶段事实核验**。

- ~~**Track 7E-1 (`W7E-01`)**~~ ✅ **已完成 @ `66e9bf9`**（Mode A 懒加载补充上下文、Mode C 解析前置+有界线程池真并行+非阻塞 detach+Batch Embedding+提前 `on_structured`、DashScope Keep-Alive + Embedding LRU 2048、大小写敏感严格精确回答缓存 512 + 四表 `corpus_gen_id` 自动失效）。
- ~~**Track 7E-2 (`W7E-02`)**~~ ✅ **已完成 @ `57d9aa7`**（`DashScopeClient.stream_chat` + 脏缓存拦截 + 断流报错、`< 1 ms` 确定性符号预检 Linter、零 LLM 原文句窗直摘、`/api/v1/answer/stream` 增量 `structured/evidence/token` 帧与核验状态字段、OpenAI `/v1/chat/completions` 真流式、Mode D `/api/v1/projects/{project_code}/advise/stream`）。
- ~~**Track 7E-3 (`W7E-03`)**~~ ✅ **已完成 @ `5f2f7b0`**（React V3 `web/` 与纯 DOM `api/ui.py` 全量接入物性秒出、可折叠原文直摘、真逐字流式渲染、科学安全核验徽章与 Mode D 流式 + 待护栏警示徽章，重建 `web/dist`，`Helium XHigh` 三轮对抗终审 `APPROVE` 0 P0 / 0 P1）。

---

### ~~优先级 6：Wave 7F — Mode A 同义词谓词去重、全表格保守合并与多条件桶动态差异高亮~~（✅ `W7F-01` 已闭环验收 @ `b377d44`！全仓 **45/45 AWR 工作项 100% 完成**）

- ~~**`W7F-01`**~~ ✅ **已完成 @ `b377d44`**（源自会话 `77582f9a` 实机排查与对抗复核：`router.py` 双语同义词合并 + 单一用途标准族防串扰 + 跨度/分句感知 `_nearest_standard` + 谓词去重；`web/` 含流式预览与 `/explorer` 分桶及 `api/ui.py` 全量落地 `prop_id` 保守去重、8 维 NULL 感知容差多条件动态差异说明与差异标签高亮、过滤 `stat_*` 的 `condition_extra_json` 安全展示；严守不将原始 `condition_extra_json` 纳入 `conditions_equal` 红线；经 `Helium XHigh` 两轮终审 `APPROVE` 清零全部 7 项 P1）。

---

## 三、下次开工速查命令（PowerShell）

```powershell
cd D:\codeSpace\BigModel\polymer-kb
$env:OPENBLAS_NUM_THREADS='1'; $env:OMP_NUM_THREADS='1'; $env:MKL_NUM_THREADS='1'

# 全量静态检查 + 回归 + 冻结基线核对（基线 1085 passed + web 36 passed）
.\.venv\Scripts\python.exe -m ruff check src tests eval
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --check
```

- **绝对红线**：绝不改 `sql/001_init_schema.sql` / `sql/002_expand_polymer_families.sql` / `sql/003_project_experiment_schema.sql`、绝不改冻结 `data/eval/*`、绝不写默认 `polymer_kb` 库、`GET /healthz` 保持零 IO、`GET /` 保持 `include_in_schema=False`、FastMCP 严格保持 4 个工具。
- **推送到 GitHub**：当前本地 `main` 领先远程 `origin/main` 若干提交，确认无误后执行 `git push origin main` 即可同步。
