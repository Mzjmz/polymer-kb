# polymer-kb — 高分子材料 TDS 与科学文献多模态混合知识库

> **文档导航（六份手册，按需跳转）**
>
> - 📘 **完整技术手册**：[`../README.md`](../README.md)
> - 📗 **零基础大白话完整版（当前文档）**：[`README_PLAIN.md`](README_PLAIN.md)
> - 🚀 **FastAPI & FastMCP 超详细实战使用手册**：[`USAGE_GUIDE.md`](USAGE_GUIDE.md)
> - 🌐 **单端口统一网关交付与接入指南**：[`GATEWAY_GUIDE.md`](GATEWAY_GUIDE.md)
> - 📊 **156 题严格冷启动评估报告（`commercial_v2`）**：[`EVAL_V2_PRODUCTION_REPORT.md`](EVAL_V2_PRODUCTION_REPORT.md)
> - ⚡ **双轨真实 PG+Milvus+2-Worker 压测报告**：[`LOAD_BENCHMARK_REPORT.md`](LOAD_BENCHMARK_REPORT.md)

面向高分子材料物性表（TDS）、中英文科学文献与课题实验数据的本地可验证知识库引擎。基于 **PostgreSQL 16（L1–L5 事实真源，`sql/001..011`）+ Milvus 2.5.4（`v2` 生产基线：`qwen3.7` 2048 维 + 双列中英 BM25 + 精确词元混合索引）+ MinerU v4（多模态版面解析）+ 阿里云百炼 DashScope（确定性缓存与真流式）+ FastAPI / FastMCP** 构建，核心目标是在工程选材、机理检索与实验方案推荐中实现：**跨属性精确筛选、硬门控 0 误放、单元格级原文溯源、以及无答案安全拒答**。

> [!NOTE]
> **Headless 纯粹 RAG 声明（M1 已完成前端彻底离仓 · v1.0 封版）**
> 当前版本基线为 **`Polymer-KB v1.0（Stage A–C 纯粹 RAG 固底封版 · 2026-12-29）`**。本仓现为 **100% Headless 纯粹 RAG 底座**（PostgreSQL 16 + Milvus 2.5.4 + REST OpenAPI + Streamable HTTP/stdio FastMCP + CLI），原仓内前端工程与内联回退控制台已在 M1 彻底移除；交互式 Web 前端工作台请访问独立上层仓库 **`polymer-studio`**（`apps/portal`）。

> 本文档保持零基础大白话风格：既帮助新手 30 秒看懂整个系统、掌握核心数据（**34 族、33 项物性、v2.0 12 条公开 OpenAPI 纯 RAG 接口 + 4 个 MCP 原子工具、`sql/001..011` + opt-in `012`、`qwen3.7` 2048 维**），也保留完整的早期 `sql/001` 逐字段教学字典与 `E0–E4b` 消融图解供原理学习。

---

## 目录

0. [给零基础读者：30 秒看懂本项目 + 术语白话词典 + 外部模型清单](#0-给零基础读者30-秒看懂本项目--术语白话词典--外部模型清单)
1. [项目解决的核心痛点](#1-项目解决的核心痛点)
2. [整体架构与端到端数据流](#2-整体架构与端到端数据流)
3. [材料分类、实体定义与 33 项物性标准体系](#3-材料分类实体定义与-33-项物性标准体系)
4. [双库分工：哪些存关系库，哪些存向量库](#4-双库分工哪些存关系库哪些存向量库)
5. [PostgreSQL 16 全表关系图、字段字典与真实样例数据（`sql/001..011`）](#5-postgresql-16-全表关系图字段字典与真实样例数据sql001011)
6. [Milvus 2.5.4 Schema、索引参数与双轨真实样例（v2 2048 维 vs 冻结 v1 1024 维）](#6-milvus-254-schema索引参数与双轨真实样例v2-2048-维-vs-冻结-v1-1024-维)
7. [切块策略深度拆解：递归？父子？还是结构感知？](#7-切块策略深度拆解递归父子还是结构感知)
8. [从 PDF 到向量库：解析、校验、冲突闭环与 Outbox 同步全流程](#8-从-pdf-到向量库解析校验冲突闭环与-outbox-同步全流程)
9. [检索、召回、RRF 融合、Top-K 与 Rerank 全流程（含完整举例推演）](#9-检索召回rrf-融合top-k-与-rerank-全流程含完整举例推演)
10. [仓库目录结构](#10-仓库目录结构)
11. [安装部署、.env 配置与完整使用手册（CLI / FastAPI / FastMCP）](#11-安装部署env-配置与完整使用手册cli--fastapi--fastmcp)
12. [v1.0 实测账本与历史正式盲测结果（E0–E4b 教学图解）](#12-v10-实测账本与历史正式盲测结果e0e4b-教学图解)
13. [测试验收、合规红线与 AWR 物理隔离](#13-测试验收合规红线与-awr-物理隔离)
14. [新手常见踩坑与排错指南（FAQ）](#14-新手常见踩坑与排错指南faq)

---

## 0. 给零基础读者：30 秒看懂本项目 + 术语白话词典 + 外部模型清单

### 0.1 30 秒大白话：这个项目到底是干嘛的？

想象你是一名高分子材料工程师，手头有几十份厂家发来的 **PDF 物性表（TDS）** 和 **中英文学术论文**。你想问电脑三类问题：
1. **精准查数/选材（Mode A）**：“帮我找干态拉伸强度 ≥ 190 MPa 且拉伸模量 ≥ 10000 MPa 的 PA66 牌号，顺便告诉我数据在第几页哪个表格的哪一行？”
2. **查科研机理（Mode B）**：“在环氧树脂里加 CTAB 和 SDBS 表面活性剂，为什么能改变阻燃剂 ADP 的颗粒形貌？”
3. **又选材又问机理（Mode C）**：“筛选出符合某力学指标的牌号，同时解释相关增韧/阻燃机理。”

如果直接把 PDF 扔给普通聊天机器人或常规 RAG，AI 经常**算错数、张冠李戴（把干态当湿态、把对照牌号当目标牌号）、或者库里明明没有却硬编答案**。

**`polymer-kb` 就是一个专治上述毛病的“零幻觉知识库底座”**：
- **入库时**：用多模态解析器把 PDF 里的正文、表格、公式、脚注原样拆好，再把表格里的物性数值统一换算成标准单位，经过 4 关确定性代码校验（不对或存疑的拦下来让人工审），把**精确数字存进关系数据库（PostgreSQL）**，把**原文段落和干净属性卡存进向量搜索引擎（Milvus）**。
- **查询时**：先判断你在问数字筛选还是科研机理——**查数字/筛牌号走精确 SQL 硬过滤（绝不让 AI 瞎猜）**，**查机理走三路混合检索 + 精排**，库里没有就直接拒答。

| 关卡 | 用大白话问的问题 |
| --- | --- |
| 1A | 你抽的数、角色、干湿态、牌号，是不是真的在那个格子和对应表头里？ |
| 1B | 你填的测试条件，是不是从本行/本列/专属脚注里来的（有没有串抄或瞎编）？ |
| 2 | 这个物性、写法（如 `±`）、单位换算、数值大小，在数学和物理上合不合法？ |
| 3 | 对前提极敏感的 HDT / UL94 / 介电常数，最关键的载荷 / 厚度 / 频率带齐了吗？ |

- **重要提示（新手最常误解）**：两种需求现在都能满足。想拿**纯结构化 JSON 证据**（精确数值、测试条件、页码/行列坐标、原文片段，这是零幻觉底座）时，调 **`POST /api/v1/query`**，或用 4 个 MCP 工具。想直接看一段带 **`[doc_id|block_id|p.N]`** 坐标、并且逐句找过茬的自然语言时，调 **`POST /api/v1/answer`**。Mode A 的回答由代码按门控结果渲染，**不花聊天模型的钱**；Mode B/C 先用 `qwen-plus` 按证据写草稿（每句事实和因果都要挂坐标），再由独立异构模型 `deepseek-v4.1-flash`（`qwen-plus` 兜底）审稿人逐句核对：说反了、私自加了“最显著”，或把甲材料的机理套到乙材料上，这句就删掉或改写。

### 0.2 零基础黑话白话词典（看到不懂的词随时回来查）

| 领域 | 术语 / 缩写 | 一句话大白话解释 |
| :--- | :--- | :--- |
| **高分子材料** | **TDS** | Technical Data Sheet（技术数据表/物性表），塑料/树脂厂家给每个型号发的“体检报告”，里面主要是各种性能参数表格 |
| **高分子材料** | **34 种标准高分子家族** | 早期只有 17 种，**v1.0 通过 `sql/007` 扩充到了 34 种**（含 `PA66/PA6/PA12/PA11/PA46/PA612/PA9T/PA10T/PPA`、`PSU/PES/PPSU`、`PC/ABS/POM/PBT/PPS/LCP/PEI/PMMA/PTFE` 等，外加兜底筐 `MULTI`）。完整清单见 §3.1 |
| **高分子材料** | **33 项标准物性词表** | 早期 17 项，**v1.0 通过 `sql/010` 扩充到 33 项商采 + 科研标准物性**（新增熔指 MFR、LOI、CTI、GWIT/GWFI、维卡、无缺口冲击、邵氏硬度、导热、介电强度、表面电阻率等）以及 **5 种测试方向**（`MD/TD/ISO/IN_PLANE/THROUGH_PLANE`） |
| **高分子材料** | **55 节点助剂小 DAG 本体** | 放在 `src/polymer_kb/contracts/taxonomy.py` 里的一张“阻燃剂/增韧剂/填料/抗氧剂/成核剂亲戚关系小树”，共 55 个节点（10 大类 + 8 小类 + 37 种具体助剂），只在查不到精准答案时给工程师一点“非事实类比提示”，绝不篡改事实数据 |
| **高分子材料** | **牌号（Grade）** | 材料的具体商品型号，比如 `Zytel 70G33L`（类似手机里的“iPhone 16 Pro”，差一个字母就是不同型号） |
| **高分子材料** | **泛称样品按文档隔离** | 论文里大家爱把样品写成 `S1`、`E2`、`Neat EP`（纯环氧）、`PEEK`。两篇论文的 `S1` 不是同一种塑料。`PAPER` 入库时系统自动写成 `S1 [doc_xxxx]`，各管各的；`EP/10TEOPP` 这种独特配方名和 `Zytel 70G33L` 这种商品牌号保持原名。纯数字、单字母、`Experimental` / `Control` / `对照组` / `空白`，以及 `wt.%`、`W/(m·K)` 这类表头和单位，不会被当成牌号 |
| **高分子材料** | **干态（Dry / DAM）vs 调湿态（Conditioned）** | 尼龙（PA66）会吸水，刚注塑完干燥状态测出来的强度高（干态），在 23 °C、50% 湿度吸湿平衡后强度会下降但韧性变好（调湿态），**绝对不能混为一谈** |
| **高分子材料** | **HDT / UL94 / SI 单位** | HDT = 热变形温度（扛热能力，通常标 1.8 MPa 或 0.45 MPa 载荷）；UL94 = 阻燃防火等级（`V-0` 最难燃、`HB` 最低，必须标试样厚度）；SI = 国际标准单位（如统一转成 `MPa`、`degC`） |
| **AI 与检索** | **RAG** | 检索增强生成：先从自己的资料库里“搜出相关片段”，再把片段交给用户或大模型，减少胡说八道 |
| **AI 与检索** | **Embedding（稠密向量）** | 用神经网络把一段文字压缩成一串数字：**`v2` / `commercial_v2` 生产基线升级为 `qwen3.7-text-embedding`（2048 维）**；历史冻结 `v1` 只读基线保留 `text-embedding-v3`（1024 维）。意思越接近的两段话，这两串数字在空间里的夹角越近 |
| **AI 与检索** | **HNSW / COSINE** | Milvus 里用来极速查找“哪 20 串高维数字离提问最接近”的图索引算法与余弦相似度距离 |
| **AI 与检索** | **BM25（稀疏向量）** | 传统搜索引擎的关键词打分算法；`v2` 生产库支持**中英双列 BM25 + 精确词元通道** |
| **AI 与检索** | **RRF 与 DBSF + Max-Dominant** | 早期 `v1` 用 RRF（只看名次）把三路榜合在一起；**v1.0 `v2` 生产库升级为 DBSF + Max-Dominant 融合**，让单语第一名不会被多个弱命中凑数挤掉 |
| **AI 与检索** | **Top-K / `recall_k` / Rerank** | `recall_k=20` 是“海选先挑 20 篇候选”；`Rerank`（精排）是请更聪明的裁判逐字细读重新打分（**`v2` 生产用 `qwen3.7-text-rerank`**，冻结 `v1` 用 `gte-rerank-v2`）；`top_k=5` 是“复赛只留前 5 名” |
| **AI 与检索** | **拒答（Abstention）** | 库里确实没这个资料，数字还没审核通过，或者你在筛一种库里没收录的塑料（如 PVC）时，系统主动返回 `abstained: true` 说“查不到/不能放”，而不是硬凑一个近似答案 |
| **AI 与检索** | **两阶段事实核查** | Mode B/C 写人话时分两步，均温度为 0，并各自永久缓存在本地。第 1 步（`answer-v7`，`qwen-plus`）打草稿，每句事实和因果都要挂 `[doc_id\|block_id\|p.N]`。第 2 步（`answer-verify-v7`，函数 `dashscope_answer_verifier`，异构 `deepseek-v4.1-flash` 优先 / `qwen-plus` 兜底）像严厉审稿人逐句找茬：把“升高”说成“降低”、私自加“最显著/主要”、或把机理套到别的材料上，没依据的句子删掉或改写。删光了就拒答 `insufficient_evidence`；审稿人自己出错，就退回第 1 步已经对过坐标的初稿。Mode A 查数字不走这两步 |
| **架构与工程** | **L1–L5 五层架构** | 本项目把数据从原始到可检分成 5 层：L1 原始文档清单 → L2 版面解析块 → L3 结构化数值表 → L4 牌号/队列/评测辅助表 → L5 向量检索索引 |
| **架构与工程** | **硬门控（Hard Gate）** | 用死板的 SQL 数学条件（如 `>= 190`）直接把不达标的材料踢出局，不给向量模糊相似度任何“蒙混过关”的机会 |
| **架构与工程** | **逻辑视图（VIEW）** | 数据库里的“实时过滤窗口”：查询它就像查一张永远只包含“已审核、无冲突、最新版”干净数据的表，底层数据一改，窗口秒级同步 |
| **架构与工程** | **Outbox（发件箱）** | 一张记账表：先在 PG 里把业务改完顺手记一笔“待同步到 Milvus”，再由后台工人（Worker）按顺序把改动刷进 Milvus，防止两个库数据不一致 |
| **架构与工程** | **安全转复核（Safe Deferral）** | 遇到机器拿不准但高风险的情况（如没表头的怪表、`±` 误差值），主动停下来转给人工审核，不冒险自动放行 |
| **架构与工程** | **FastAPI / FastMCP** | FastAPI 是给网页/程序调用的 HTTP 接口（带 `/docs` 可视化调试界面）；FastMCP 是专门给 AI 编程工具（Cursor/Claude 等）自动调用的工具协议 |
| **架构与工程** | **零依赖契约边界 `contracts/`** | v1.0 新增的“无外部依赖公用规则包”，管 4 件事：租户作用域校验（`scope.py`）、6 级证据权威排序（`authority.py`）、私域数据防外泄三态策略（`egress.py`）、55 节点助剂类比树（`taxonomy.py`） |
| **架构与工程** | **`corpus_generations`（O(1) 代次表）** | `sql/011` 新加的“语料变动小计数器”（24 个 PG16 语句级触发器），想知道数据有没有变，查一下从 **`52.09 ms`** 变快到 **`0.079 ms`（659× 加速）** |
| **架构与工程** | **并发治理与信号量** | 召回和精排分开用独立线程池，防止卡死；调百炼 API 限制流式最多 `32` 路、普通最多 `64` 路非阻塞信号量，MCP HTTP 强制走同一套鉴权中间件 |

### 0.3 全链路外部 API 与模型调用清单（什么时候联网？什么时候花钱？）

新手最关心：“我配的两个 Key 到底用在哪里？查一次接口会不会悄悄烧大模型费用？”下表一目了然：

| 使用阶段 | 调用的外部服务 / 模型 | 用途 | 本地缓存机制（二次命中免费秒回） |
| :--- | :--- | :--- | :--- |
| **1. 导入新 PDF（离线入库）** | **MinerU v4 API**（`MINERU_API_KEY`） | 把 PDF 解析成文字、二维表格、公式、页码与坐标。遇到 `429` / `5xx` 或网络抖动会指数退避自动重试；对方若给了 `Retry-After`，最多等 10 秒 | ✅ 按 PDF SHA-256 永久缓存至 `data/parsed_cache/`，同一文件永不重复解析 |
| **1. 导入新 PDF（表格抽取）** | **阿里云百炼 `qwen-plus`**（`temperature=0`） | 从合法表格中抽取候选物性（随后由本地 Python 确定性代码校验）。列数 ≥ 5 的宽表按单元格预算 `max_cells_per_call=30` 拆批；某一批超时，已经成功的批次照常留下。异常文本里的 API Key 和 `Bearer` 会被换成 `[REDACTED]` | ✅ 按块哈希 + 模型/提示词版本缓存至 `data/llm_cache/` |
| **2. 同步向量库（Worker）** | **阿里云百炼 `qwen3.7-text-embedding`**（v2: 2048 维；冻结 v1 为 `text-embedding-v3` 1024 维） | 把入库的原文块与属性卡转成稠密向量 | ✅ 永久缓存至 `data/llm_cache/embedding/` |
| **3. 在线查询（Mode A 精确查数）** | **仅查本地 PostgreSQL**（可选回捞原文走 Milvus） | 跨属性筛选、牌号查表；若不需向量补全，**0 次外部模型调用** | 全本地毫秒级 |
| **3. 在线查询（Mode A 解析兜底）** | **百炼 `qwen-plus`**（`temperature=0`） | 只有确定性解析失败时，`llm_parser` 才尝试产出带 `predicates` 的严格结构体。仍不合法则 `structured_parse_failed`，不改走 Mode B | ✅ 同一问句命中 `data/llm_cache/` 零费用 |
| **3. 在线查询（Mode B / C 检索）** | **百炼 `qwen3.7-text-embedding` + `qwen3.7-text-rerank`**（冻结 v1 为 `text-embedding-v3` + `gte-rerank-v2`） | 把提问转成向量，并对粗排候选做精排。`POST /api/v1/query` 到此返回 JSON，不合成人话 | ✅ 相同提问命中 `data/llm_cache/` 零费用秒回 |
| **3. 在线回答 `POST /api/v1/answer`（Mode B / C 第 1 步：合成）** | **百炼 `qwen-plus`**（`temperature=0`，`prompt_version="answer-v7"`） | 只根据已检索证据写草稿。每句事实和因果都必须挂 `[doc_id\|block_id\|p.N]`。Mode A 不调用这一步 | ✅ 相同问句与证据命中 `data/llm_cache/` 则零费用，不再发 HTTP |
| **3. 在线回答 `POST /api/v1/answer`（Mode B / C 第 2 步：声明核查）** | **异构 `deepseek-v4.1-flash` 优先 / `qwen-plus` 兜底**（`temperature=0`，`prompt_version="answer-verify-v7"`，`dashscope_answer_verifier`） | 默认再请一个独立审稿人逐句找茬：方向有没有说反、有没有私自加“最显著/主要”、有没有把机理套到别的材料上。没依据的句子删掉或改写；删光了就拒答 `insufficient_evidence`。核查器出错则退回第 1 步已验过引用的初稿。Mode A 不调用 | ✅ 按问句、证据和草稿单独永久缓存；命中则不再发 HTTP |
| **4. 离线盲测评测（可选 `eval/`）** | `qwen-plus` + `deepseek-v4.1-flash` + `glm-5` | 仅跑 `eval/blind_eval.py` 盲测时用于生成评测答案与跨家族异构裁判打分 | ✅ 全部缓存至 `data/llm_cache/` |

> **费用提醒**：阿里云百炼的免费试用额度通常只覆盖部分新模型，**`qwen3.7-text-embedding` / `text-embedding-v3`（冻结 `v1`）、`qwen3.7-text-rerank` / `gte-rerank-v2`（冻结 `v1`）与 `qwen-plus` 都属于按量计费模型**（单次测试通常只是几厘到几分钱，但账户一旦欠费会返回 `Arrearage` 错误）。`llm_parser` 与 `POST /api/v1/answer` 的 Mode B/C **两步**（合成 `answer-v7`、声明核查 `answer-verify-v7`）都只在各自的本地缓存未命中时才发 HTTP，所以同一问句第二次问通常不再扣这两次的钱。Mode A 的筛选和 `/api/v1/answer` 的 Mode A 渲染不调用聊天模型。百炼报错时，异常文本里的 API Key 和 `Bearer` 令牌会被换成 `[REDACTED]`，不会把 Key 打进日志。请确保百炼账户状态正常即可。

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
        Embed["DashScope Embedding<br/>(v2: qwen3.7 2048维 / v1: v3 1024维)"]
        Reconcile["reconcile --check / --repair<br/>(双轨 0 差异对账)"]
    end

    subgraph Milvus["Milvus 2.5.4 — L5 混合索引 (或 pg_local_fallback)"]
        Coll["polymer_knowledge_chunks<br/>Track 1: parsed_chunk (原文语义块)<br/>Track 2: property_card (干净全条件物性卡)<br/>Dense(HNSW) + BM25(chinese) + Exact(whitespace)"]
    end

    subgraph Serve["在线检索与服务层（Stage 3–4）"]
        Router["三模式精准路由<br/>Mode A / Mode B / Mode C"]
        Gate["PG 跨属性 AND 硬门控<br/>(execute_pg_gate)"]
        Hybrid["Milvus 三路召回 (recall_k=20)<br/>+ RRF(k=60) + 保护截断 Rerank (gte-rerank-v2)"]
        API["FastAPI REST (15 公开端点)<br/>+ FastMCP (4 强类型薄封装工具)"]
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

## 3. 材料分类、实体定义与 33 项物性标准体系

### 3.1 文档与材料四维分类体系

所有入库文档与牌号都受 PostgreSQL `CHECK` 约束严格校验，不允许随意塞入脏枚举值：

| 分类维度 | 数据库字段 | 允许枚举值 | 工程定义与用途 |
| :--- | :--- | :--- | :--- |
| **文档类型** | `doc_type` | `TDS`、`PAPER`、`PATENT`、`LAB_EXPERIMENT`、`PROJECT_REPORT` | 区分工程物性表、学术论文、专利、课题实验台账与周报暂存。`PAPER` 模式自动开启 `allow_sample_codes=True` 并给泛称样品加上文档后缀（见 §3.2）；`TDS` 模式执行严格商品牌号校验 |
| **高分子大类** | `polymer_family` | **34** 个标准代码（`sql/007` 从早期 17 族扩充） | `ABS`、`EPOXY`、`LCP`、`MULTI`、`PA10T`、`PA11`、`PA12`、`PA46`、`PA6`、`PA612`、`PA66`、`PA9T`、`PBAT`、`PBT`、`PC`、`PDMS`、`PE`、`PEEK`、`PEI`、`PES`、`PET`、`PI`、`PLA`、`PMMA`、`POM`、`PP`、`PPA`、`PPS`、`PPSU`、`PSU`、`PTFE`、`PU`、`PVDF`、`TPU`。由 [`../sql/007_expand_commercial_ontology.sql`](../sql/007_expand_commercial_ontology.sql) 写入 CHECK |
| **可见域隔离** | `scope_tag` | 默认 `public`；课题为 `project:<code>`（`VARCHAR(64)`） | 调用方显式传入作用域标签，SQL、Milvus、LLM 缓存与审核队列均按等值隔离（`sql/009` 补齐别名租户隔离） |
| **数据可信等级** | `trust_level` | `expert_verified` > `model_extracted` > `raw_fact` | 原文块恒为 `raw_fact`；模型抽取消歧并通过确定性校验为 `model_extracted`；人工专家审核批准为 `expert_verified` |

> **给新手的大白话边界说明**：现在 **34 种**常见工程塑料和通用塑料（包括以前不支持的 `ABS`、`POM`、`PBT`、`PPS`、`PMMA`、`PTFE`、`LCP`、`PEI`、`PA11/12/46/612/9T/10T`、`PPA`、`PES`、`PPSU`）都已经是“正式居民”了！但如果你拿**34 族名单外**的塑料（例如 `PVC`、`PS` 聚苯乙烯、`芳纶/aramid`、`PEKK`、`PBI`、`PETG`、`PHBV`、`PA610`、`PA6T` 等）来做**硬筛选**，路由依然会直接拒答 **`unsupported_polymer_family`**——**0 次向量检索、0 次模型调用**，绝不拿别的塑料硬凑。`infer_polymer_family`（`src/polymer_kb/domain/families.py`）坚持“谁更具体谁先赢”，双树脂合金归入 `MULTI`。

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
- **论文泛称样品按文档隔离**（只在 `doc_type = PAPER` 时，由 `pipeline.py` 把 `allow_sample_codes` 和 `scope_generic_samples_by_doc` 同时打开；见 `grade_resolver.py`）：
  - **为什么要加后缀？** 学术论文很爱把样品叫 `S1`、`E2`、`Neat EP`（也就是“纯环氧”）、或者光写一个树脂名 `PEEK`。如果甲论文的 `S1` 和乙论文的 `S1` 共用一个 `grade_id`，系统会把两篇的拉伸强度当成“同一个材料在打架”：要么误报冲突，要么把不该放在一起的数合成一个答案。
  - **现在怎么存？** 这类泛称收成 **`"{原名} [{doc_id}]"`**，例如 `S1 [doc_xxxx]`、`Neat EP [doc_xxxx]`。同一篇论文里的 `S1` 仍是同一个牌号；换一篇论文就是另一个牌号。
  - **什么保持原名？** 有独特配方记号的样品不改名。中间有 `+`、`/`、`wt.%`、`wt%` 或 `phr` 的，例如 `EP/10TEOPP`、`PA6 + 30 wt.% rAF`，各自保留原字符串。商品牌号也不改名，例如 `Zytel 70G33L`。
  - **什么根本不当牌号？** 纯数字、单个字母、`Experimental`、`Control`、`对照组`、`空白`，以及 `wt.%`、`W/(m·K)` 这种表头和单位，结果是“这列没有牌号”，不会建一个叫 `W/(m·K)` 的材料。
  - **TDS 不走这套后缀。** 厂家物性表里单独出现的短标签 `EP` 仍然算“没认出牌号”，既不会自动变成商品牌号，也不会被挂上 `[doc_id]`。

### 3.3 33 项商采 + 科研标准物性词表（`PROPERTY_VOCABULARY`）

定义在 `src/polymer_kb/domain/properties.py`（v1.0 由 `sql/010_commercial_property_expansion.sql` 配套扩充至 **33 项物性 + 5 种测试方向** `MD`/`TD`/`ISO`/`IN_PLANE`/`THROUGH_PLANE`）。模型抽取出的任何物性只要不在下表、单位不在白名单、或超出物理上下限，确定性校验器直接拒绝自动放行：

> 在早期 **17 项核心物性**基础上，v1.0 新增了 **16 项商采高频物性**：`melt_flow_rate`（熔指 MFR）、`limiting_oxygen_index`（LOI）、`comparative_tracking_index`（CTI）、`glow_wire_ignition_temp`（GWIT）、`glow_wire_flammability_index`（GWFI）、`vicat_softening_temp`（维卡软化点）、`flexural_strain`（弯曲应变）、`compressive_strength`（压缩强度）、`dissipation_factor`（介电损耗）、`unnotched_impact_kj_m2` / `unnotched_impact_j_m`（无缺口冲击）、`shore_hardness_d` / `shore_hardness_a`（邵氏硬度 D/A）、`surface_resistivity`（表面电阻率）、`dielectric_strength`（介电强度）、`thermal_conductivity`（导热系数）。完整 33 项边界见 [`../README.md`](../README.md#33-33-项商采--科研标准物性词表property_vocabulary)。

以下是最初 17 项核心物性教学详表（单位换算逻辑通用）：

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

> **给新手的 3 个大白话例子（一秒看懂上面那些规则）**：
> 1. **什么叫 `strict_guaranteed`（严格保证）vs `overlap_candidate`（可能重叠）？**
>    假设某材料物性表写着拉伸强度是一个范围 `[180, 210] MPa`，而你筛选“`>= 190 MPa`”：
>    - 默认 **`strict_guaranteed`（严格保证）**：因为它的下限 `180 < 190`，不能保证买到的每一批货都 ≥ 190，所以**安全踢除**；
>    - 显式开启 **`overlap_candidate`（重叠候选）**：因为 `190~210` 这段有重叠、有可能达标，会把它作为候选放行，并打标 `match_certainty = "possible_overlap"` 提醒工程师复核。
> 2. **为什么看到 `275 ± 10 MPa` 不能自动当成 `[265, 285]`？**
>    在论文和实验报告里，`± 10` 往往是“实验平均值 ± 标准差”，并不代表所有样本都落在 `[265, 285]` 之内。把它误当保证区间会导致工程选材事故，所以系统宁可拦进 `review_queue` 让人工确认。
> 3. **什么叫“分桶（Bucket）”与“多桶警告”？**
>    同一牌号 `Zytel 70G33L` 在干态下测拉伸强度是 `195 MPa`，在湿态下测是 `135 MPa`。系统会按“测试条件”把它们放进**两个独立的桶**（干态桶 vs 湿态桶）：既不会把 `195` 和 `135` 判成“数据冲突”，也在你没指明干湿态查询时触发 `multi_condition_bucket_warning = true`，把两个桶清清楚楚分开展示。

---

## 4. 双库分工：哪些存关系库，哪些存向量库

用一张总表一眼看清数据的物理归属：

| 数据内容 | 存 PostgreSQL 16（关系库） | 存 Milvus 2.5.4（向量库） | 原因说明 |
| :--- | :---: | :---: | :--- |
| 文档元数据、PDF SHA-256、版次链（`v1`→`v2`）、解析状态机 | ✅ `raw_documents` | 仅存轻量标量 `doc_id`/`doc_type`/`scope_tag` | 版次切换、幂等防重和事务状态机必须靠关系库 ACID 保证 |
| 原始版面解析块（HTML、LaTeX、二维 `table_grid_json`、全部历史/非活跃解析块） | ✅ `parsed_blocks` | 仅存**活跃最新版次**的压缩文本 + 向量（v2 2048 维 / 冻结 v1 1024 维）+ BM25（`parsed_chunk` 轨） | 原文完整保真与单元格坐标校验在 PG；Milvus 只服务线上检索，改版/重解析后旧块即刻删除 |
| 全部抽取物性行（包括 `pending_review`、`conflict`、`rejected`、`superseded`、`±` 拦截行、单元格行列坐标、校验器审计日志） | ✅ `material_properties` | ❌ 严禁原样入向量库；仅将**放行的 `typical`/`nominal` 行**实时聚合成 `property_card` 轨 | 数学区间比较（`>= 190`）、跨属性同文档 AND 交集、冲突审计必须在 PG 精确完成；向量库绝不存脏数据 |
| 标准牌号、已审批别名、颜色变体/对照关系 | ✅ `material_grades` / `entity_aliases` / `entity_relations` | 仅同步 `canonical_grade` 标量与 `exact_tokens` 精确词元 | 实体消歧与唯一约束由 PG 管理 |
| 同步任务发件箱、人工复核队列、评测批次与逐题轨迹 | ✅ `milvus_sync_outbox` / `review_queue` / `eval_runs` / `eval_traces` | ❌ 不存 | 属于工作流队列与审计日志，纯关系型操作 |
| 稠密语义向量、中英 BM25 稀疏向量、whitespace 精确词元稀疏向量 | ❌ 不存（低配 `pg_local_fallback` 时才建临时回退表） | ✅ `polymer_knowledge_chunks*` | 亚秒级混合召回由 Milvus 2.5.4 原生承担（v2: 2048 维；冻结 v1: 1024 维） |

---

## 5. PostgreSQL 16 全表关系图、字段字典与真实样例数据（`sql/001..011`）

> **v1.0 迁移脚本总览（`sql/001`–`sql/011`）**：在早期 `sql/001`（10 张核心表 + 1 视图）与 `sql/002`（17 族）教学基线上，v1.0 已累计扩展到 `sql/011`：新增 **`003`**（L5 课题实验 5 表）、**`004`**（学术论文 `mean ± sd` 安全区间）、**`005`**（`pg_trgm` 检索索引）、**`006`**（问答反馈表）、**`007`**（扩充为 **34 族**）、**`008`**（多 Worker PDF 上传队列）、**`009`**（条件列与别名租户隔离）、**`010`**（**33 项物性** + 5 种测试方向）、**`011`**（`corpus_generations` + **24 个 PG16 语句级触发器**，语料版本探测从 `52.09 ms` 降到 **`0.079 ms`，快了 659 倍**）。`009`–`011` 严禁在冻结的 `polymer_kb (v1)` 库上执行。

以下字段教学字典和样例以 [`../sql/001_init_schema.sql`](../sql/001_init_schema.sql) 为底稿，所有样例数据直接采样自冻结 `polymer_kb` 基线库。

### 5.0 一张图看懂 10 张表 + 1 个视图之间的关联（ER 关系图）

新手看 10 张表容易晕，先记住一句话主线：**1 份 PDF 文档（`raw_documents`）→ 拆出很多版面块（`parsed_blocks`）→ 从表格块抽取出很多条物性事实（`material_properties`），每条事实绑定到一个标准牌号（`material_grades`）→ 审核通过的干净行经实时视图（`v_searchable_properties`）对外放行，未通过的进复核队列（`review_queue`），变动记录写入发件箱（`milvus_sync_outbox`）驱动向量库同步。**

```mermaid
erDiagram
    raw_documents ||--o{ parsed_blocks : "1份PDF拆出多个块 (doc_id)"
    raw_documents ||--o{ material_properties : "来源文档 (doc_id)"
    parsed_blocks ||--o{ material_properties : "来源表块/单元格溯源 (block_id)"
    material_grades ||--o{ material_properties : "所属标准牌号 (grade_id)"
    material_grades ||--o{ entity_aliases : "审批通过的别名 (grade_id)"
    material_grades ||--o{ entity_relations : "起点/终点牌号关系"
    raw_documents ||--o{ milvus_sync_outbox : "触发向量库同步事件 (doc_id)"
    material_grades |o--o{ milvus_sync_outbox : "属性卡所属牌号 (grade_id)"
    raw_documents ||--o{ review_queue : "所属文档复核工单 (doc_id)"
    parsed_blocks |o--o{ review_queue : "块级降级/原表定位 (block_id)"
    material_properties |o--o{ review_queue : "行级拦截/冲突工单 (prop_id)"
    eval_runs ||--o{ eval_traces : "1次评测对应多道题轨迹 (run_id)"

    raw_documents {
        varchar doc_id PK
        char sha256 UK
        varchar parse_status
        boolean is_latest_revision
    }
    parsed_blocks {
        varchar block_id PK
        varchar doc_id FK
        varchar block_type
        jsonb table_grid_json
    }
    material_grades {
        varchar grade_id PK
        varchar canonical_grade UK
        varchar polymer_family
        text exact_tokens
    }
    material_properties {
        varchar prop_id PK
        varchar doc_id FK
        varchar block_id FK
        varchar grade_id FK
        varchar property_name_std
        varchar review_status
    }
    entity_aliases {
        bigserial alias_id PK
        varchar grade_id FK
        boolean approved
    }
    entity_relations {
        bigserial relation_id PK
        varchar source_grade_id FK
        varchar target_grade_id FK
        varchar relation_type
    }
    milvus_sync_outbox {
        bigserial seq_id PK
        varchar chunk_id
        varchar chunk_kind
        varchar op_type
        varchar status
    }
    review_queue {
        bigserial review_id PK
        varchar prop_id FK
        varchar block_id FK
        varchar reason_code
        boolean is_safe_deferral
    }
    eval_runs {
        varchar run_id PK
        varchar experiment_id
    }
    eval_traces {
        bigserial trace_id PK
        varchar run_id FK
        varchar item_id
    }
```

*(注：`v_searchable_properties` 是建立在 `material_properties JOIN raw_documents JOIN material_grades` 之上的实时逻辑视图，不占物理存储。)*

---

### 5.1 L1：`raw_documents`（文档与版次主表，共 16 字段）

- **是干什么的**：记录每一份导入 PDF 文档的内容指纹（SHA-256）、版次归属链（`v1 → v2`）、文档与高分子分类、解析器版本指纹、同步时间戳以及解析状态机。同一份 TDS 升级新版本时，旧版不会被物理删除，而是把 `is_latest_revision` 置为 `FALSE`，保留用于 `/api/v1/documents/{doc_id}/revisions` 历史审计。
- **全字段含义字典**：

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `doc_id` | `VARCHAR(64) PRIMARY KEY` | 文档全局唯一 ID，入库时按 `doc_{sha256[:12]}` 确定性生成 |
| `sha256` | `CHAR(64) NOT NULL UNIQUE` | 原始 PDF 文件的 SHA-256 十六进制哈希，用于全库幂等去重与 MinerU 缓存定位 |
| `revision_group_key` | `VARCHAR(128) NOT NULL` | 文档版次族键；同一份 TDS/文献的不同修订版共享同一 `revision_group_key`（如 `"zytel_70g33l_tds"`），默认等于首个 `doc_id` |
| `doc_revision` | `VARCHAR(32) NOT NULL` | 文档版本号标签（如 `"v1"`、`"v2"`、`"2026-02"`），配合版次族键区分新旧版本 |
| `is_latest_revision` | `BOOLEAN NOT NULL DEFAULT TRUE` | 是否为该版次族当前最新有效版；设为 `FALSE` 后该文档的物性行与检索块会被下架 |
| `doc_type` | `VARCHAR(20) NOT NULL` (`CHECK`) | 文档类型，仅允许 `'TDS'`（材料物性表）、`'PAPER'`（学术论文）、`'PATENT'`（专利） |
| `polymer_family` | `VARCHAR(32) NOT NULL` (`CHECK`) | 高分子大类：**v1.0 `sql/007` 后为 34 族闭集**（`sql/002` 早期为 17 族，`sql/001` 最初为 4 族）。完整清单见 §3.1 |
| `manufacturer` | `VARCHAR(100) NULL` | 生产商/品牌名（如 `"Celanese-Bench"`、`"BASF-Bench"`）；学术论文无生产商时为 `NULL` |
| `scope_tag` | `VARCHAR(64) NOT NULL DEFAULT 'public'` | 可见域隔离标签（`sql/003` 已由 `VARCHAR(32)` 扩至 `VARCHAR(64)`，默认 `'public'`，支持课题私有域 `'project:<code>'`），所有查询与审计强制等值过滤 |
| `parser_fingerprint` | `VARCHAR(64) NULL` | 解析器与版本指纹（如 `"vlm:bef2c7d9"`），记录本次解析使用的 MinerU 后端与模型版本，用于判断是否需要重解析 |
| `parse_status` | `VARCHAR(20) NOT NULL DEFAULT 'pending'` (`CHECK`) | 文档解析与抽取状态机：`'pending'`（待解析）→ `'parsed'`（L2 块已落库）→ `'extracted'`（L3 抽取完成）→ `'ready_for_index'`（校验与 Outbox 入队就绪，允许同步 Milvus）或 `'failed'`（失败） |
| `milvus_synced_at` | `TIMESTAMPTZ NULL` | 最近一次由 `MilvusSyncWorker` 完成 Milvus 同步的 UTC 时间戳；尚未同步时为 `NULL` |
| `source_url` | `TEXT NULL` | 文档原始下载链接或来源 URI（本地 PDF 导入时可为 `NULL`） |
| `file_name` | `TEXT NULL` | 原始 PDF 文件名（仅文件名，不含宿主机敏感路径） |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 记录首次创建时间戳 |
| `updated_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 记录最近更新时间戳（状态机推进、改版切换或同步完成时更新） |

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

- **是干什么的**：存储 MinerU v4 解析出的每一个语义块（正文、表格、公式、脚注、标题）。它是**原文溯源真源**：保留稳定 `block_id`、页面边界框 `bbox`、章节路径 `section_path`、二维表格网格 `table_grid_json`、绑定脚注以及跨页续表合并审计。数据库约束 `chk_pb_table_grid_required` 强制要求 `block_type = 'table'` 时 `table_grid_json` 必不为空。
- **全字段含义字典**：

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `block_id` | `VARCHAR(110) PRIMARY KEY` | 内容稳定块 ID：`{doc_id}_p{page}_{type}_{sha256(norm_text \| quantized_bbox_0.02)[:12]}`；同文档重解析时未变动块的 ID 保持不变 |
| `doc_id` | `VARCHAR(64) NOT NULL FK` | 所属文档 ID（外键关联 `raw_documents.doc_id`，级联删除） |
| `parser_run_id` | `VARCHAR(64) NOT NULL` | 本次解析批次的 UUID，用于区分同一文档不同解析运行（重解析时生成新 `parser_run_id`） |
| `is_active_parse` | `BOOLEAN NOT NULL DEFAULT TRUE` | 是否为当前活跃生效的解析块；文档重解析升级后，被替代的旧批次块置为 `FALSE` 并从 Milvus 清除 |
| `page_no` | `INT NOT NULL` (`CHECK >= 1`) | 块起始页码（从 1 开始，对应 PDF 实际物理页） |
| `page_span` | `JSONB NOT NULL DEFAULT '[]'` | 该块跨越的所有页码数组（如单页 `[1]`，跨页续表合并后为 `[1, 2]`） |
| `reading_order_idx` | `INT NOT NULL` | 文档内阅读顺序索引（整数递增），保证重排与跨页续表检测按视觉阅读顺序进行 |
| `block_type` | `VARCHAR(20) NOT NULL` (`CHECK`) | 语义块类型，仅允许 `'text'`（正文段落）、`'table'`（完整表格）、`'formula'`（数学/化学公式）、`'footnote'`（页脚注释）、`'heading'`（标题） |
| `section_path` | `TEXT NULL` | 当前块所属的章节面包屑路径（如 `"3 结果与讨论 > 3.2 阻燃性能分析"`），由标题栈自动继承 |
| `bbox` | `JSONB NOT NULL DEFAULT '[]'` | 页面边界框坐标数组，格式 `[{"page": 1, "coords": [x0, y0, x1, y1]}]`（MinerU 归一化坐标系），供上层客户端高亮定位 PDF 原文 |
| `content_text` | `TEXT NULL` | 块的可读纯文本内容（表格块会渲染为 `\|` 分隔的行列纯文本） |
| `content_html` | `TEXT NULL` | 原始 HTML 内容（主要供 `table` 块保留 `rowspan`/`colspan` 原始表格结构） |
| `content_latex` | `TEXT NULL` | 原始 LaTeX 内容（主要供 `formula` 公式块保留精确公式语法） |
| `table_grid_json` | `JSONB NULL` (`CHECK` 表块必填) | 解析并展开 `rowspan`/`colspan` 后的二维表格网格结构（内部子键见下方说明），确定性校验器 1A/1B 关直接核验此字段 |
| `linked_footnote_ids` | `JSONB NOT NULL DEFAULT '[]'` | 绑定到该表格块的脚注 `block_id` 列表（按同页垂直距离和编号标记自动关联） |
| `linked_footnote_text` | `TEXT NULL` | 绑定脚注的拼接纯文本（如 `"1) Dry as molded, 23 °C"`），同步进入 Milvus `footnote_text` 保护区 |
| `is_cross_page_merged` | `BOOLEAN NOT NULL DEFAULT FALSE` | 是否为跨页续表合并产物（仅满足“显式续表词 + 无章节隔断 + 列数一致”才合并置 `TRUE`） |
| `merge_audit_json` | `JSONB NULL` | 跨页续表合并的审计轨迹（记录被合并子块的原始 `block_id`、页码、续表判定信号与列数）；未合并时为 `NULL` |
| `content_hash` | `CHAR(64) NOT NULL` | 块内容 SHA-256 哈希，也是 LLM 抽取缓存键（`[content_hash, model_id, prompt_version, schema_version]`）的组成部分 |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 块入库时间戳 |

> **`table_grid_json` 内部子键说明**：
> - `has_valid_header` (`bool`)：是否检测到合法语义表头行（首行本身为数值数据行时强制判 `false`，触发 `headerless_table_unmerged` 安全降级）；
> - `header_row_count` (`int`)：表头占用的行数（支持多级复合表头）；
> - `col_count` (`int`)：展开合并单元格后的总列数；
> - `cells` (`list[list[dict]]`)：二维单元格矩阵，每个单元格含 `row`、`col`、`text`、以及表体单元对应的 `col_headers`（绑定的列头链路）；
> - `footnote_map` (`dict[str, str]`)：脚注编号到注释正文的映射（如 `{"1": "Dry as molded, 23 °C"}`），用于 1B 关防串抄校验。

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
  "merge_audit_json": null,
  "content_hash": "fba971c3d384c769..."
}
```

---

### 5.3 L4：`material_grades`（材料标准牌号主表，共 8 字段）

- **是干什么的**：全局材料牌号实体主目录。每个独立牌号、对照牌号、论文实验配方编号或未审批颜色变体都拥有唯一 `grade_id` 和 `canonical_grade (UNIQUE)`，同时预存同源 `exact_tokens` 用于精确实体消歧，严防串号吞并。
- **全字段含义字典**：

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `grade_id` | `VARCHAR(64) PRIMARY KEY` | 牌号全局唯一 ID，按 `grade_{sha256(canonical_grade)[:12]}` 确定性生成 |
| `canonical_grade` | `VARCHAR(128) NOT NULL UNIQUE` | 全局唯一规范标准牌号名（如 `"Zytel 70G33L"`、`"Zytel 70G30HSL"`、`"Makrolon 2405"`） |
| `polymer_family` | `VARCHAR(32) NOT NULL` (`CHECK`) | 所属高分子大类：**v1.0 `sql/007` 后与 `raw_documents` 同样为 34 族闭集**（`sql/002` 早期为 17 族）。完整清单见 §3.1 |
| `manufacturer` | `VARCHAR(100) NULL` | 牌号所属厂商（如 `"Celanese-Bench"`、`"Covestro-Bench"`）；论文实验体系可为 `NULL` |
| `base_grade_code` | `VARCHAR(64) NULL` | 拆离品牌前缀与颜色后缀后的基础牌号码（如 `"70G30HSL"`、`"2405"`）；若与主牌号未拆分可为 `NULL` |
| `color_variant_code` | `VARCHAR(64) NULL` | 颜色或外观变体后缀码（如 `"NC010"`、`"BK010"`）；无颜色后缀的通用牌号为 `NULL` |
| `exact_tokens` | `TEXT NULL` | 由同源 `extract_exact_tokens` 提取的空格分隔精确大写代号串（如 `"70G33L"`、`"2405"`），用于精确词元消歧与防前缀误命中 |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 牌号建档时间戳 |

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

### 5.4 L4：`entity_aliases`（牌号审批别名表，共 7 字段）

- **是干什么的**：存放牌号的受控别名（如旧厂商商标、带 `®`/`™` 写法、历史料号、内部代号）。**只有 `approved = TRUE` 的别名才允许参与入库收敛、查询实体消歧（`resolve_material_entity`）和精确词元扩展**，防止未审核噪声把两个不同牌号误合并。
- **全字段含义字典**：

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `alias_id` | `BIGSERIAL PRIMARY KEY` | 别名记录自增主键 |
| `grade_id` | `VARCHAR(64) NOT NULL FK` | 指向标准牌号主表 `material_grades.grade_id`（级联删除） |
| `alias_text` | `VARCHAR(160) NOT NULL` | 别名的原始展示写法（如 `"DuPont Zytel® 70G33L"`） |
| `alias_normalized` | `VARCHAR(160) NOT NULL` | 去商标符号、统一空白与小写后的归一化匹配串（如 `"dupont zytel 70g33l"`）；与 `grade_id` 构成联合唯一键 `UNIQUE(alias_normalized, grade_id)` |
| `alias_type` | `VARCHAR(32) NOT NULL DEFAULT 'grade_alias'` | 别名类别（如 `'grade_alias'`、`'legacy_brand'`、`'color_alias'`） |
| `approved` | `BOOLEAN NOT NULL DEFAULT TRUE` | 审批开关；仅 `TRUE` 生效，未审批（`FALSE`）的候选别名绝不触发自动牌号合并 |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 别名创建时间戳 |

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

### 5.5 L4：`entity_relations`（牌号关系表，共 7 字段）

- **是干什么的**：记录牌号之间的结构化语义关系（如颜色变体 `color_variant`、同表对照牌号 `compared_with`、迭代替代 `supersedes`）。未审批颜色后缀不会吞并主牌号，而是各自独立建 `grade_id` 并在此表建边；调用 `/api/v1/entities/resolve` 时会自动带出关联关系。
- **全字段含义字典**：

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `relation_id` | `BIGSERIAL PRIMARY KEY` | 关系边自增主键 |
| `source_grade_id` | `VARCHAR(64) NOT NULL FK` | 关系起点牌号 `material_grades.grade_id`（如基础牌号 `Makrolon 2405`，级联删除） |
| `target_grade_id` | `VARCHAR(64) NOT NULL FK` | 关系终点牌号 `material_grades.grade_id`（如变体牌号 `Makrolon 2405 NC010`，级联删除） |
| `relation_type` | `VARCHAR(48) NOT NULL` | 语义关系类型，常见取值：`'color_variant'`（颜色变体）、`'compared_with'`（同表对照）、`'supersedes'`（替代关系） |
| `doc_id` | `VARCHAR(64) NULL FK` | 该关系被发现的证据文档 ID（外键 `raw_documents.doc_id`，文档删除时 `SET NULL`） |
| `metadata_json` | `JSONB NOT NULL DEFAULT '{}'` | 关系补充元数据（如颜色后缀、说明备注等 JSON 对象） |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 关系建立时间戳 |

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

### 5.6 L3：`material_properties`（结构化高分子物性事实核心表，共 45 字段）

- **是干什么的**：整个知识库最核心的结构化事实表。记录每一条抽取出的高分子物性数值区间、完整测试条件、精确表格行列坐标与原文摘录、可信等级、审核/冲突状态以及四关确定性校验报告。受数据库级 **`chk_mp_si_bounds_order`**（下界 `<=` 上界）、**`chk_mp_state_trust_matrix`**（审核状态 × 可信等级 × 冲突组 × 角色 × 关系合法组合矩阵）和 **`chk_mp_searchable_value_valid`**（放行行的区间端点、包含标志、近似标志与枚举互斥完整性）三重 `CHECK` 铁律硬保护。
- **全字段含义字典（全部 45 字段，按职责分 5 组）**：

#### （1）主外键与物性标识（7 字段）

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `prop_id` | `VARCHAR(64) PRIMARY KEY` | 物性事实全局唯一 ID（格式 `mp-{32位十六进制}`） |
| `doc_id` | `VARCHAR(64) NOT NULL FK` | 来源文档 ID（关联 `raw_documents.doc_id`，级联删除） |
| `block_id` | `VARCHAR(110) NOT NULL FK` | 来源解析块 ID（关联 `parsed_blocks.block_id`，级联删除）；Mode A 通过它精确回捞原表父块 |
| `grade_id` | `VARCHAR(64) NOT NULL FK` | 所属材料牌号 ID（关联 `material_grades.grade_id`，`ON DELETE RESTRICT` 防误删已引用牌号） |
| `property_category` | `VARCHAR(32) NOT NULL` | 物性大类：`Physical`（物理）、`Mechanical`（力学）、`Thermal`（热学）、`Electrical`（电学）、`Flame`（阻燃） |
| `property_name_std` | `VARCHAR(64) NOT NULL` | 标准化物性名（v1.0 对齐 §3.3 的 **33 项商采 + 科研标准物性词表**，如 `tensile_strength`、`hdt`、`ul94_rating`、`melt_flow_rate`、`thermal_conductivity` 等） |
| `property_name_raw` | `VARCHAR(255) NULL` | PDF 原文表格中出现的中英文原始物性名称（如 `"Tensile Modulus"`、`"弯曲强度"`） |

#### （2）数值角色、原文值与 SI 标准化区间（11 字段）

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `value_role` | `VARCHAR(20) NOT NULL` (`CHECK`) | 数值工程角色：`'typical'`（典型值，无标默认）、`'nominal'`（名义值）、`'min'`（最小值，默认拦截待审）、`'max'`（最大值，默认拦截待审）、`'unspecified'`（列头冲突/不明，数据库 `CHECK` 禁止放行） |
| `raw_value_str` | `VARCHAR(255) NULL` | 单元格中的原始数值字符串（如 `"7200"`、`"275 ± 10"`、`"> 220"`、`"V-0"`），完整保留供人工核对 |
| `raw_unit` | `VARCHAR(64) NULL` | 表格中的原始单位字符串（如 `"MPa"`、`"GPa"`、`"psi"`、`"°F"`）；阻燃枚举或无量纲项可为 `NULL` |
| `value_relation` | `VARCHAR(30) NOT NULL` (`CHECK`) | 数学区间关系：可放行 8 种（`'exact'` 精确点、`'range_closed'` 闭区间 `[a,b]`、`'gt'` `>`、`'gte'` `>=`、`'lt'` `<`、`'lte'` `<=`、`'approx'` `~v`、`'enum'` UL94 枚举）+ 显式拒收 2 种（`'plus_minus_unsupported'` `±` 行、`'bounded_open_unsupported'` 有界半开区间） |
| `si_lower` | `DOUBLE PRECISION NULL` | 换算为标准 SI 单位后的区间下界；左无界（`lt`/`lte`）、枚举（`enum`）或拒收行（`±`）时为 `NULL` |
| `si_lower_inclusive` | `BOOLEAN NOT NULL DEFAULT TRUE` | 下界是否闭区间包含（`TRUE` 表示 `[`，`FALSE` 表示 `(`；仅 `gt` 为 `FALSE`） |
| `si_upper` | `DOUBLE PRECISION NULL` | 换算为标准 SI 单位后的区间上界；右无界（`gt`/`gte`）、枚举或拒收行时为 `NULL`；`exact`/`approx` 时恒等于 `si_lower` |
| `si_upper_inclusive` | `BOOLEAN NOT NULL DEFAULT TRUE` | 上界是否闭区间包含（`TRUE` 表示 `]`，`FALSE` 表示 `)`；仅 `lt` 为 `FALSE`） |
| `is_approximate` | `BOOLEAN NOT NULL DEFAULT FALSE` | 是否为约数（如 `~250`、`approx. 190`）；`value_relation='approx'` 时必须为 `TRUE`，默认查询除非开启 `allow_approximate=True` 否则不放行 |
| `si_unit` | `VARCHAR(32) NULL` | 换算后的标准 SI 单位（严格对应 §3.3 词表，如 `MPa`、`degC`、`kJ/m2`、`g/cm3`、`enum`） |
| `enum_value_std` | `VARCHAR(32) NULL` | 标准化枚举值（目前用于 `ul94_rating`：`'V-0'`/`'V-1'`/`'V-2'`/`'HB'`/`'5VA'`/`'5VB'`）；数值型物性恒为 `NULL` |

#### （3）完整测试条件（10 字段）

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `test_standard_raw` | `VARCHAR(128) NULL` | 表格原文记载的测试标准（如 `"ISO 527-2/1A"`、`"ASTM D638"`、`"UL 94"`） |
| `test_standard_family` | `VARCHAR(64) NULL` | 归一化后的标准族名（如 `"ISO 527"`、`"ISO 75"`、`"ISO 179"`、`"UL 94"`），用于同族跨版本比对 |
| `specimen_code` | `VARCHAR(32) NULL` | 试样/方法后缀码（如 `"1A"`、`"1B"`、`"Af"`、`"Bf"`、`"1eA"`），防止 `ISO 527-2/1A` 与 `1B` 混桶 |
| `condition_state` | `VARCHAR(20) NOT NULL DEFAULT 'unspecified'` (`CHECK`) | 调湿/预处理状态：`'dry'`（干态/DAM）、`'conditioned'`（调湿态，如 23 °C / 50% RH）、`'unspecified'`（未指明） |
| `condition_temp_c` | `DOUBLE PRECISION NULL` | 测试温度，统一换算为摄氏度 `°C`（如 `23.0`）；未标明时为 `NULL`（容差 `±2 °C`） |
| `condition_humidity_pct` | `DOUBLE PRECISION NULL` | 测试相对湿度 `%RH`（如 `50.0`）；干态或未标明时为 `NULL`（容差 `±5%`） |
| `condition_frequency_hz` | `DOUBLE PRECISION NULL` | 介电/电学测试频率，统一换算为 `Hz`（如 `1000000.0` 表示 1 MHz；相对容差 `±5%`） |
| `condition_thickness_mm` | `DOUBLE PRECISION NULL` | 试样厚度，统一换算为 `mm`（如 UL94 的 `0.8`、`1.6`、`3.2` mm；容差 `±0.05 mm`） |
| `condition_load_mpa` | `DOUBLE PRECISION NULL` | 热变形/弯曲测试载荷，统一换算为 `MPa`（如 HDT 的 `1.8` 或 `0.45` MPa；容差 `±0.05 MPa`） |
| `condition_extra_json` | `JSONB NOT NULL DEFAULT '{}'` | 其余非通用扩展条件（如测试速率 `5 mm/min`、拉伸方向 `parallel`/`normal` 等键值对） |

#### （4）单元格级溯源与条件来源证据（8 字段）

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `source_row_idx` | `INTEGER NULL` | 该物性数值在 `table_grid_json.cells` 中的精确行号（0-based，表头为第 0 行） |
| `source_col_idx` | `INTEGER NULL` | 该物性数值在 `table_grid_json.cells` 中的精确列号（0-based） |
| `bound_col_header` | `TEXT NULL` | 该单元格绑定的列头文本（如 `"Zytel 70G33L"`），用于校验器 1B/3 关核验牌号与角色归属 |
| `bound_footnote_markers` | `JSONB NOT NULL DEFAULT '[]'` | 该单元格或所在行引用到的脚注编号列表（如 `["1"]`、`["2"]`），校验器 1B 关严禁引用未绑定的无关脚注 |
| `condition_provenance_json` | `JSONB NOT NULL DEFAULT '{}'` | 每个测试条件字段的出处追踪映射（如 `{"condition_state": "row_header", "condition_temp_c": "footnote:1"}`），确保条件非模型幻觉 |
| `evidence_quote` | `TEXT NULL` | 从表格对应单元格截取的原文证据片段（如 `"7200"`），校验器 1A 关将其与 `table_grid_json[row][col]` 原文逐字核对 |
| `evidence_page` | `INTEGER NULL` (`CHECK >= 1`) | 该物性在原 PDF 中出现的物理页码（≥ 1） |
| `evidence_bbox` | `JSONB NULL` | 该物性对应表格块的页面边界框 JSON，供审核员或上层客户端回看原文定位 |

#### （5）可信度、审核状态机、冲突与校验审计（9 字段）

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `trust_level` | `VARCHAR(20) NOT NULL` (`CHECK`) | 数据可信等级：`'expert_verified'`（人工专家批准，最高权威）> `'model_extracted'`（LLM 抽取并通过确定性校验）> `'raw_fact'`（原始导入事实） |
| `review_status` | `VARCHAR(20) NOT NULL` (`CHECK`) | 审核状态机：`'auto_approved'`（自动校验放行）、`'approved'`（专家人工批准，必配 `expert_verified`）、`'pending_review'`（拦截待人工复核）、`'conflict'`（同桶 >10% 冲突锁定）、`'rejected'`（人工驳回作废）、`'superseded'`（已被新版/新专家值替代） |
| `conflict_group_id` | `VARCHAR(64) NULL` | 冲突组 ID；仅当 `review_status = 'conflict'` 时非空，同一冲突组的矛盾行共享同一 ID 并整体屏蔽 |
| `is_latest_revision` | `BOOLEAN NOT NULL DEFAULT TRUE` | 所属文档是否为最新有效版次；文档升级 `v2` 时旧版物性行原子置为 `FALSE`（`superseded`）并退出线上检索 |
| `verifier_report_json` | `JSONB NULL` | 四关确定性校验器输出的完整审计报告，包含 `passed`（布尔总结论）、`reason_codes`（失败原因码列表）、`checks`（`1A`/`1B`/`2`/`3` 四关逐项通过情况与详情） |
| `llm_self_note` | `TEXT NULL` | 抽取 LLM 自行输出的备注或不确定性提示（仅供参考，不作为自动放行依据） |
| `extraction_meta_json` | `JSONB NULL` | 抽取调用元信息 JSON。常规字段有 `model_id`（如 `"qwen-plus"`）、`temperature`（`0`）、`prompt_version`（`"ext-v1"`）、`schema_version`（`"mp-v1"`）、`cache_key`、`from_cache`。宽表被拆批时再加 `effective_rows_per_call`（这一批实际喂了几行数据）、`row_chunks`（一共拆成几批）；其中有的批失败、其余批成功时再加 `failed_chunks`（每项含 `batch_idx`、行号闭区间 `rows`、`error` 异常类名）。整表都失败、转人工时，这里通常只留下 `{"error": "DashScopeError"}` 这类错误名，不会假装抽到了数字 |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 物性行首次写入时间戳 |
| `updated_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 物性行最近更新时间戳（状态变更、冲突检测或人工审核时更新） |

- **真实样例数据对比（第 1 条：放行行 `auto_approved`；第 2 条：`±` 拦截行 `pending_review`）**：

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
    "is_latest_revision": true,
    "extraction_meta_json": {
      "model_id": "qwen-plus",
      "temperature": 0,
      "prompt_version": "ext-v1",
      "schema_version": "mp-v1",
      "from_cache": true
    }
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

### 5.7 逻辑视图：`v_searchable_properties`（可检索放行视图，共 50 列）

- **是干什么的**：普通逻辑 `VIEW`（数据库 `pg_class.relkind = 'v'`，非物化视图，因此审核批准、作废或改版后**毫秒级实时生效，零刷新延迟**）。所有线上 Mode A 硬门控 SQL 和 `property_card` 聚合器**严禁直查 `material_properties` 底表，只能查询此视图**。
- **核心定义 SQL**：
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
- **暴露字段说明**：包含 `material_properties` 的全部 **45 列**（含义见 §5.6），另联表附带 **5 个高频查询列**：

| 联表新增字段 | 来源表 | 详细含义 |
| :--- | :--- | :--- |
| `scope_tag` | `raw_documents.scope_tag` | 文档可见域标签，供 Mode A 强制按 `caller_scope_filter` 隔离 |
| `doc_revision` | `raw_documents.doc_revision` | 来源文档版本号（如 `"v1"`），直接透传到 API 返回结果 |
| `canonical_grade` | `material_grades.canonical_grade` | 材料标准牌号名（如 `"Zytel 70G33L"`），供按牌号筛选与返回展示 |
| `polymer_family` | `material_grades.polymer_family` | 材料高分子大类（如 `"PA66"`），供按大类筛选 |
| `manufacturer` | `material_grades.manufacturer` | 牌号厂商（如 `"Celanese-Bench"`），供按厂商筛选 |

- **放行效果举例**：§5.6 中的第 1 条（`7200 MPa`，`auto_approved`）会立刻出现在视图中供线上筛选和属性卡生成；第 2 条（`275 ± 10 MPa`，`pending_review`）则被视图 `WHERE` 条件硬拦截，彻底隐身。

---

### 5.8 L4：`milvus_sync_outbox`（事务发件箱表，共 11 字段）

- **是干什么的**：保证 PostgreSQL 与 Milvus 最终强一致的事务发件箱。每当文档入库置 `ready_for_index`、人工审核批准/驳回、或文档改版/重解析时，都在**同一 PG 事务内**向此表追加 `UPSERT` / `DELETE` 事件；后台 `MilvusSyncWorker` 通过 `FOR UPDATE SKIP LOCKED` 认领并把同一 `chunk_id` 的多次变更折叠到最大 `seq_id` 后串行落地 Milvus，消除并发乱序写覆盖。
- **全字段含义字典**：

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `seq_id` | `BIGSERIAL PRIMARY KEY` | 单调递增全局事件序列号；同一 `chunk_id` 存在多条事件时，Worker 严格按最大 `seq_id` 决定最终状态 |
| `chunk_id` | `VARCHAR(110) NOT NULL` | 目标 Milvus 主键（`parsed_chunk` 填 `block_id`；`property_card` 填 `card_{grade_id}_{doc_id}`） |
| `chunk_kind` | `VARCHAR(24) NOT NULL` (`CHECK`) | 同步轨道类型：`'parsed_chunk'`（Track 1 原文块）或 `'property_card'`（Track 2 属性卡） |
| `doc_id` | `VARCHAR(64) NOT NULL FK` | 关联文档 ID（外键 `raw_documents.doc_id`，级联删除）；Worker 优先消费 `parse_status='ready_for_index'` 文档的事件 |
| `grade_id` | `VARCHAR(64) NULL FK` | 关联牌号 ID（`property_card` 轨道必填，用于回查 PG 实时重建卡片；`parsed_chunk` 轨道为 `NULL`） |
| `op_type` | `VARCHAR(16) NOT NULL` (`CHECK`) | 同步操作类型：`'UPSERT'`（写入或覆盖更新）或 `'DELETE'`（从 Milvus 删除） |
| `status` | `VARCHAR(16) NOT NULL DEFAULT 'pending'` | 消费状态：`'pending'`（待消费）、`'done'`（已落地 Milvus）、`'failed'`（重试失败留待排查） |
| `retry_count` | `INT NOT NULL DEFAULT 0` (`CHECK >= 0`) | 该事件消费失败后的累计重试次数 |
| `last_error` | `TEXT NULL` | 最近一次消费失败的异常栈/错误信息（单块隔离，不阻断同批其他块）；成功时为 `NULL` |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 事件入队时间戳 |
| `processed_at` | `TIMESTAMPTZ NULL` | Worker 实际处理完成的 UTC 时间戳；未处理时为 `NULL` |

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
    "retry_count": 0,
    "last_error": null
  },
  {
    "seq_id": 3724,
    "chunk_id": "card_grade_e81715b8f1db_doc_ad97454d247b",
    "chunk_kind": "property_card",
    "doc_id": "doc_ad97454d247b",
    "grade_id": "grade_e81715b8f1db",
    "op_type": "UPSERT",
    "status": "done",
    "retry_count": 0,
    "last_error": null
  }
]
```

---

### 5.9 L4：`review_queue`（人工复核与安全转复核队列，共 11 字段）

- **是干什么的**：承接所有未通过确定性自动放行的块级/行级事项（如无表头表格、`±` 容差行、不支持的单位、缺必要条件、同桶 >10% 冲突组、与已有专家行矛盾，以及整张表抽取失败后的安全搁置）。约束 `chk_rq_has_target` 要求至少指向一个 `prop_id` 或 `block_id`。通过 `is_safe_deferral` 将“主动安全降级”与“抽取错误”在评测与运维中清晰解耦。
- **全字段含义字典**：

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `review_id` | `BIGSERIAL PRIMARY KEY` | 复核工单自增主键 |
| `prop_id` | `VARCHAR(64) NULL FK` | 行级复核指向的 `material_properties.prop_id`（块级降级如无表头整表时为 `NULL`） |
| `block_id` | `VARCHAR(110) NULL FK` | 指向来源块 `parsed_blocks.block_id`，便于审核员一步定位原表（与 `prop_id` 至少一个非空） |
| `doc_id` | `VARCHAR(64) NOT NULL FK` | 所属文档 ID（关联 `raw_documents.doc_id`，级联删除） |
| `reason_code` | `VARCHAR(64) NOT NULL` | 标准化拦截/降级原因码（常见取值见下表） |
| `is_safe_deferral` | `BOOLEAN NOT NULL DEFAULT FALSE` | 是否属于系统主动安全降级（`TRUE` 如无表头未合并表、表题条件待人工确认、整表抽取失败后的 `extraction_failed_deferred`）。这类工单先搁给人工，不把整篇 PDF 判死，评测里也不把它算成“模型抽错还自动放行” |
| `status` | `VARCHAR(20) NOT NULL DEFAULT 'open'` (`CHECK`) | 工单状态：`'open'`（待人工处理）、`'resolved'`（已通过 `review_cli approve/reject` 闭环）、`'dismissed'`（忽略关闭） |
| `reviewer_note` | `TEXT NULL` | 人工审核员填写的审核依据备注（通过 CLI `--reviewer-note` 传入） |
| `payload_json` | `JSONB NOT NULL DEFAULT '{}'` | 复核上下文扩展载荷（如冲突的 `expert_prop_ids`、涉及 `prop_id`/`block_id`、原因码明细） |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 工单创建时间戳 |
| `resolved_at` | `TIMESTAMPTZ NULL` | 工单关闭时间戳；仍为 `'open'` 时为 `NULL` |

> **常见 `reason_code` 含义速查**：
> - `headerless_table_unmerged`（`is_safe_deferral=true`）：无合法表头且未满足续表合并条件，整表跳过 LLM 抽取直接安全降级；
> - `extraction_failed_deferred`（`is_safe_deferral=true`）：这一块交给大模型时整批失败（例如超时或 5xx）。流水线只给这一块开复核工单，同一篇 PDF 里别的表照常抽取、照常入库。宽表如果只是其中一批失败、其余批成功，**不会**用这个原因码：成功行照常留下，失败批次写在该行的 `extraction_meta_json.failed_chunks` 里；
> - `table_caption_condition_deferred`（`is_safe_deferral=true`）：条件只出现在表题而非行/列/脚注，保守转人工确认；
> - `plus_minus_unsupported`：数值含 `±`（如 `275 ± 10`），严禁当保证区间自动放行；
> - `unsupported_unit` / `out_of_physical_bounds` / `unsupported_enum`：单位不在白名单（如 `kJ/m²` 与 `J/m` 混用）、超物理边界或非合法 UL94 枚举；
> - `missing_mandatory_condition` / `ungrounded_condition` / `unrelated_footnote_leak`：缺失必填条件（如 HDT 缺载荷、UL94 缺厚度）、条件在表中无原文依据或串抄无关脚注；
> - `cell_value_mismatch` / `invalid_cell_coordinate` / `grade_header_mismatch` / `unresolved_grade`：单元格坐标与原文不符、牌号与列头不一致或无法收敛牌号；
> - `property_value_conflict` / `conflict_with_expert_verified` / `expert_row_superseded`：同桶 >10% 冲突、与已有专家批准值矛盾、或旧专家行被新专家值替代留痕。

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
    "reviewer_note": null,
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
    "reviewer_note": null,
    "payload_json": {
      "prop_id": "mp-6518c9241e9845cca4bef47c68e3b488",
      "reason_code": "plus_minus_unsupported"
    }
  }
]
```

---

### 5.10 L4：`eval_runs`（评测运行主表，共 7 字段）

- **是干什么的**：保存每一次消融评测（`E0` 至 `E4b`）的完整密码学溯源哈希与汇总指标 JSON，保证所有评测数字可回溯、可复现、防篡改。
- **全字段含义字典**：

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `run_id` | `VARCHAR(64) PRIMARY KEY` | 评测运行唯一 ID（如 `"s502o-20261215T131415Z-E4b"`，含批次前缀、UTC 时间戳与实验组号） |
| `experiment_id` | `VARCHAR(8) NOT NULL` (`CHECK`) | 消融实验组编号，仅允许 `'E0'`、`'E1'`、`'E2a'`、`'E2b'`、`'E3'`、`'E4a'`、`'E4b'` |
| `git_commit_sha` | `VARCHAR(64) NOT NULL` | 运行本次评测时的代码仓库完整 Git Commit SHA-1（40 位），锁定代码快照 |
| `corpus_lock_sha256` | `CHAR(64) NOT NULL` | `data/eval/corpus_manifest.lock.json` 的 SHA-256 哈希，锁定 12 份冻结语料快照 |
| `dataset_sha256` | `CHAR(64) NOT NULL` | 本次所用评测集文件（如 `test_dataset_v1.jsonl`）的 SHA-256 哈希，防止评测集静默修改 |
| `metrics_json` | `JSONB NOT NULL DEFAULT '{}'` | 该实验组完整汇总指标 JSON（含 `official` 标志、Doc/Block Recall/MRR/NDCG@5、硬门控误放数、引用合法率、精确率、拒答率、忠实度等） |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 本次评测完成入库时间戳 |

- **真实样例数据**：

```json
{
  "run_id": "s502o-20261215T131415Z-E4b",
  "experiment_id": "E4b",
  "git_commit_sha": "ef1b46771b11018cebe5083f94de91a2930fc465",
  "corpus_lock_sha256": "a205e68f82cedc4a3ec14a58da2ed797e29b21c4f0f2b45c7a82eb9001cab4a6",
  "dataset_sha256": "841140e83c2aa29b313703d130bab899349fef0a63d458cd81a1a53390b25b5e",
  "metrics_json": {
    "official": true,
    "doc_recall_at_5": 1.0,
    "block_recall_at_5": 0.9643,
    "false_admission_items": 0
  }
}
```

---

### 5.11 L4：`eval_traces`（评测逐题明细轨迹表，共 6 字段）

- **是干什么的**：记录每次 `eval_runs` 运行中每一道测试题的完整执行轨迹（40 题 × 7 组 = 280 条），供失败归因、盲审复核和官方报告逐题附录生成。
- **全字段含义字典**：

| 字段名 | SQL 类型 / 约束 / 默认值 | 详细含义与取值说明 |
| :--- | :--- | :--- |
| `trace_id` | `BIGSERIAL PRIMARY KEY` | 逐题轨迹记录自增主键 |
| `run_id` | `VARCHAR(64) NOT NULL FK` | 所属评测运行 ID（外键 `eval_runs.run_id`，级联删除） |
| `item_id` | `VARCHAR(64) NULL` | 评测集题目唯一 ID（如 `"test-lookup-zytel-70g33l-dry-tensile"`） |
| `route_mode` | `VARCHAR(32) NULL` | 实际执行的路由模式（如 `"A"`、`"B"`、`"C"`，或基线实验的 `"B"`） |
| `detail_json` | `JSONB NOT NULL DEFAULT '{}'` | 逐题全量轨迹明细 JSON（含原始 `query`、召回文档/块列表、是否命中 `doc_hit`/`block_hit`、门控命中行、是否拒答及原因、是否误放、引用坐标校验分母/分子、异构裁判打分等） |
| `created_at` | `TIMESTAMPTZ NOT NULL DEFAULT NOW()` | 轨迹落库时间戳 |

- **真实样例数据**：

```json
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

> **附：两张基础设施辅助表**（非 `001_init_schema.sql` 业务表，按需自动创建）：
> - `schema_migrations`：由 `python -m polymer_kb.db.migrate` 自动创建，记录已执行的 SQL 迁移脚本名与时间以保证幂等；
> - `pg_fallback_chunks`：仅在启用低配回退后端 `RETRIEVAL_BACKEND=pg_local_fallback`（或运行回退测试）时创建，用于在无 Milvus 环境下存放简化回退检索块。

---

## 6. Milvus 2.5.4 Schema、索引参数与双轨真实样例（v2 2048 维 vs 冻结 v1 1024 维）

> **重要版本区分（不要混淆！）**：
> - **`v2` / `commercial_v2`（v1.0 生产主线）**：向量模型升级为 **`qwen3.7-text-embedding`（2048 维）** + **`qwen3.7-text-rerank`**，加上中英双列 BM25、`is_noise` 标量过滤与 **DBSF + Max-Dominant** 融合。
> - **冻结 `v1`（`polymer_knowledge_chunks`）**：仍保留早期 `text-embedding-v3`（1024 维）+ `gte-rerank-v2` + 单列中文 BM25 作为只读历史基线。

以下 21 字段表格和样例展示的是冻结 `v1` 的教学基线结构（`v2` 的 `dense_vector` 为 2048 维并多出英文 BM25 与 `is_noise`/`chunk_lang` 标量），均启用 `consistency_level="Strong"`。

> **给新手 10 秒看懂「双轨 + 三路」的设计直觉**：
> - **为什么 Milvus 里要存「双轨」数据？**
>   - **Track 1（`parsed_chunk` 原文块）** 就像**把教材/论文一页一页完整拍下来**：适合回答“为什么阻燃效果变好”这种机理问题，也适合作为原始表格核对依据；
>   - **Track 2（`property_card` 属性卡）** 就像**把某个牌号跨页分散且已审核通过的所有体检指标，抄到一张干干净净的个人简历卡片上**：里面绝不含未审核的 `±` 脏数、绝不混入对照牌号，搜牌号查表时又准又快！
> - **为什么检索要走「三路并行」？**
>   - **通道 1 `dense`（稠密语义向量，v2: 2048 维 / 冻结 v1: 1024 维）**：懂“意思”——你问“耐热性”，它能找到“热变形温度 HDT”；
>   - **通道 2 `sparse_bm25`（中文分词关键词）**：懂“字面词频”——你搜“二乙基次磷酸铝”，能精准命中含该专业词的段落；
>   - **通道 3 `sparse_exact`（空格精确代号）**：死磕完整型号与标准号——`70G33` 和 `70G33L`、`ISO 527-2/1A` 和 `1B` 差一个字符就绝不乱匹配！

### 6.1 全部 21 个字段与索引配置（完整字段含义字典）

| # | 字段名 | Milvus 类型 | 最大字节/维度 | 索引 / 分词器配置 | 详细含义与取值说明 |
| :-: | :--- | :--- | :---: | :--- | :--- |
| 1 | `chunk_id` | `VARCHAR (PK)` | 110 B | 主键（`auto_id=False`） | 全局唯一检索块 ID：Track 1 原文块直接等于 PG `block_id`；Track 2 属性卡按 `card_{grade_id}_{doc_id}` 生成 |
| 2 | `dense_vector` | `FLOAT_VECTOR` | **v2: 2048 维** / 冻结 v1: 1024 维 | `HNSW`（`COSINE`, `M=16`, `efConstruction=200`） | **v2 用 `qwen3.7-text-embedding`（2048 维）**；冻结 v1 保留 `text-embedding-v3`（1024 维），支撑通道 1 语义召回 |
| 3 | `searchable_text` | `VARCHAR` | 8192 B | `analyzer={"type": "chinese"}` | 送入向量化与中文 BM25 的完整可检文本，由 `header_context + body_text + footnote_text` 拼接并按 UTF-8 字节边界安全截断 |
| 4 | `sparse_bm25` | `SPARSE_FLOAT_VECTOR` | 自动生成 | `SPARSE_INVERTED_INDEX (BM25)` | Milvus 服务端内置 `Function(BM25)` 从 `searchable_text` 自动派生的稀疏词频向量（客户端 upsert 无需手填），支撑通道 2 中英文关键词召回 |
| 5 | `exact_tokens` | `VARCHAR` | 2048 B | `analyzer={"tokenizer": "whitespace"}`, `enable_match=True` | 由同源 `extract_exact_tokens` 提取的空格分隔精确大写代号串（牌号、标准号、化学缩写、数值，如 `"70G33L ISO 527-2/1A"`），截断时严守空格边界不劈断牌号 |
| 6 | `sparse_exact` | `SPARSE_FLOAT_VECTOR` | 自动生成 | `SPARSE_INVERTED_INDEX (BM25)` | Milvus 服务端内置 `Function(BM25)` 从 `exact_tokens` 自动派生的精确词元稀疏向量，支撑通道 3 精确代号召回（`70G33` 绝不命中 `70G33L`） |
| 7 | `header_context` | `VARCHAR` | 1024 B | 标量存储 | 标题/章节路径/表头保护区（如文档标题 + 表格首行列头，或卡片的 `牌号 \| 家族 \| 厂商 \| doc_id`）；Rerank 强制前置保留 ≤ 400 字 |
| 8 | `body_text` | `VARCHAR` | 6144 B | 标量存储 | 块主体内容（正文段落、`\|` 分隔的完整表体、或属性卡的全条件物性行列表）；Rerank 保留 ≤ 2300 字 |
| 9 | `footnote_text` | `VARCHAR` | 2048 B | 标量存储 | 表格绑定的脚注正文（如 `"1) Dry as molded, 23 °C"`）；Rerank 强制后置保留 ≤ 500 字，防止长表格截断丢掉测试条件 |
| 10 | `chunk_kind` | `VARCHAR` | 24 B | 标量过滤字段 | 轨道类型标量：`'parsed_chunk'`（Track 1 原文语义块）或 `'property_card'`（Track 2 全条件物性卡），用于控制消融开关与角色判定 |
| 11 | `block_type` | `VARCHAR` | 24 B | 标量过滤字段 | 内容形态标量：`'text'` / `'table'` / `'formula'` / `'footnote'` / `'heading'`（Track 1）或 `'card'`（Track 2） |
| 12 | `doc_id` | `VARCHAR` | 64 B | 标量过滤字段 | 来源文档 ID（对应 PG `raw_documents.doc_id`） |
| 13 | `block_id` | `VARCHAR` | 110 B | 标量过滤字段 | 来源原文块 ID（对应 PG `parsed_blocks.block_id`）；Track 2 属性卡跨多块聚合时置空串 `""` |
| 14 | `doc_type` | `VARCHAR` | 20 B | 标量过滤字段 | 来源文档类型：`'TDS'` / `'PAPER'` / `'PATENT'` |
| 15 | `polymer_family` | `VARCHAR` | 32 B | 标量过滤字段 | 高分子大类，与 PostgreSQL `CHECK` 同一套 **34 族闭集**（`sql/007` 扩充自早期 17 族，见 §3.1） |
| 16 | `canonical_grade` | `VARCHAR` | 128 B | 标量过滤字段 | 标准牌号名；Track 2 属性卡恒填单一牌号（如 `"Zytel 70G33L"`），Track 1 多牌号对比原表或论文段落置空串 `""` |
| 17 | `page_no` | `INT32` | 4 B | 标量存储 | 来源 PDF 物理页码（≥ 1） |
| 18 | `bbox_json` | `VARCHAR` | 2048 B | 标量存储 | 来源块的页面边界框 JSON 字符串（如 `"[{\"coords\":[73.0,145.0,959.0,304.0],\"page\":1}]"`），供定位回看 |
| 19 | `trust_level` | `VARCHAR` | 24 B | 标量过滤字段 | 可信等级：Track 1 原文块恒为 `'raw_fact'`；Track 2 属性卡按其所含放行事实取 `'model_extracted'` 或 `'expert_verified'` |
| 20 | `is_searchable` | `BOOL` | 1 B | 标量过滤字段 | 是否允许被线上检索；MilvusFilterBuilder 每次检索均强制附带 `is_searchable == true` |
| 21 | `scope_tag` | `VARCHAR` | 32 B | 标量过滤字段 | 可见域隔离标签（默认 `'public'`），MilvusFilterBuilder 强制按 `caller_scope_filter` 等值过滤 |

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

1. **Step 1 — MinerU v4 缓存解析**：算 `pdf_sha256` → 命中 `data/parsed_cache/{sha256}/` 直接读本地缓存；未命中则调用 MinerU v4 API 并校验 JSON Schema 契约，落盘缓存。对方回 `429` / `500` / `502` / `503` / `504`，或者网络超时、连接中断时，客户端按指数退避自动再试（默认最多 3 次，退避基数 1 秒）。响应头里如果有数字形式的 `Retry-After`，就按它等，但**最多等 10 秒**，避免一张 PDF 把流水线卡住几分钟。Key 写错这类其他 `4xx` 不重试。
2. **Step 2 — 建表网格、绑脚注、安全合续表**：展开二维 `table_grid_json`，判定 `has_valid_header`（首行是数据行必判 `False`）；按页内垂直位置绑定脚注；仅当有显式续表词（`continued`/`续表`）且无章节隔断且列数一致时才合并跨页表；无表头未合并表整表记 `safe_deferral`（不送 LLM）。
3. **Step 3 — 牌号收敛 & LLM 候选抽取**：对合法表格块调用 `qwen-plus (temperature=0)`（结果按 `[content_hash, model_id, prompt_version, schema_version]` 哈希落盘 `data/llm_cache/`）。论文（`PAPER`）里的泛称样品在这一步收成 `S1 [doc_xxxx]`，独特配方名和商品牌号保持原名，详见 §3.2。
   - **超宽表自动拆批**（`extractor.py`，默认 `max_table_rows_per_call=10`、`max_cells_per_call=30`）：列数 ≤ 4 的窄表仍按每批最多 10 行，数据行不超过 10 就一次抽完。列数 ≥ 5 时，每批格子数往 30 靠，数据行数 = `min(10, max(2, 30 ÷ 列数))`，除法向下取整，再少也不低于 2 行（7 列就是每批 4 行，14 列就是每批 2 行），表头每一批都带上。打个比方：一张 10 列、30 行数据的论文大表，以前一次塞进 300 个格子，模型很容易答到一半被截断；现在每批只喂 3 行（`30 ÷ 10 = 3`），拆成 10 批。
   - **一批失败不连坐**：其中一批超时，其余成功批次抽到的候选照常进入四关校验，并在 `extraction_meta_json` 记下 `row_chunks`（总批数）和 `failed_chunks`（失败批的序号、行号范围、异常类名）。
   - **整表都失败也不弄崩这篇 PDF**：每一批都是 `DashScopeError`（超时、5xx 等）时，只把这一块送进 `review_queue`，`reason_code="extraction_failed_deferred"` 且 `is_safe_deferral=true`。同一篇里别的表继续抽取。没配 Key、或离线模式缓存里根本没有这次调用，仍会停下来报错，避免假装抽成功。
   - **报错不泄密**：百炼客户端对同样的 `429` / `5xx` 和网络抖动也会退避重试（默认最多 3 次；`Retry-After` 用在 `429` 和 `503` 上，同样最多等 10 秒）。抛出的异常文本会把 API Key、URL 里编码过的 Key 和 `Bearer ...` 换成 `[REDACTED]`。
4. **Step 4 — 四关确定性校验（`verifier.py`）**：
   - 关 1A：核验单元格 `(source_row_idx, source_col_idx)` 与 `evidence_quote` 原文真实匹配；
   - 关 1B：核验列头角色（`typical`/`nominal`/`min`/`max`/`unspecified`）与专属脚注条件（禁串抄无关脚注，表题条件标 `safe_deferral`）；
   - 关 2：核验 **33 项物性词表**、单位白名单、SI 换算、物理边界与 `±`/有界半开拒收；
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
   - 调用 Embedding 模型（v2 生产用 `qwen3.7-text-embedding` 2048 维；冻结 v1 用 `text-embedding-v3` 1024 维，均命中 `data/llm_cache/embedding/` 免重算），批次异常自动回退单条重试，写入 Milvus。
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
    Parse -- "点名了 34 族以外的树脂<br/>且没有已收录家族或牌号" --> Unsup["直接拒答 unsupported_polymer_family<br/>(0 次向量检索, 0 次模型调用)"]
    Parse -- "解析不出合法谓词" --> LLM["再问一次 qwen-plus llm_parser<br/>(router-v1, temp=0, 有缓存)"]
    LLM -- "仍不合法" --> Refusal["直接拒答 structured_parse_failed<br/>(0 次向量检索, 禁回落 Mode B)"]
    Parse -- "成功" --> PG["PostgreSQL 硬门控 execute_pg_gate"]
    LLM -- "得到合法谓词" --> PG
    PG -- "交集为空" --> Empty["直接拒答 empty_intersection<br/>(0 次向量检索)"]
    PG -- "有命中行" --> Mech{"同时含机理意图?"}
    Mech -- "否" --> A["Mode A: gated_structured_facts<br/>+ 仅限 allowed_block_ids 原文补全"]
    Mech -- "是" --> C["Mode C: gated_structured_facts<br/>+ 独立轨道 mechanism_context"]
```

硬筛选如果点名了 **34 族以外**的树脂（`PVC`、聚苯乙烯 `PS`、芳纶/`aramid`、`PEKK`、`PBI`、`PETG`、`PHBV`、`ASA`、`SAN`、`PA610`、`PA6T` 等），并且这句话里没有同时点到已收录家族或具体商品牌号，`parse_structured_query` 会在调用 `llm_parser` **之前**抛出 `unsupported_polymer_family`。检索器接到这个原因就直接拒答：**0 次向量检索、0 次模型调用**，不会拿 PE 或别的族硬凑近似答案。`PSU`（聚砜）不会被这条规则误伤，因为 `PS` 后面紧跟 `U` 时不当成聚苯乙烯。

其余确定性解析没有得到合法谓词时，默认检索器会再交给 `qwen-plus` 的 `llm_parser`（`temperature=0`，`prompt_version="router-v1"`；命中本地缓存则不再发 HTTP）。结果仍不是带 `predicates` 的 `MultiPropertyFilterQuery` 时，才 `structured_parse_failed`，模式保持 A，不回落 Mode B，也不做向量检索。

**两个防误判的小例子**：
- 只有**单独出现、而且是严格大写**的 `HB` 才算阻燃等级 `UL94 HB`。化学名 `Hb-Si@MAH` 里的 `Hb` 贴着连字符和 `@`，不会被当成防火等级，也就不会误触发查表模式。`V-0`、`5VA` 仍不区分大小写。
- 机理提问词补全了中文的“如何改善 / 如何提高 / 如何调控 / 如何作用”，以及英文 `how` 后面跟着 `do` / `does` / `can` / `did` / `is` / `are`。像“如何提高 190 °C 下的韧性”这种句子会被认出机理意图：句中只是顺口出现温度或百分数、没有比较符、没有 UL94、也没有在查具体牌号时，留在 Mode B，不会误进查表。一旦同时又有比较符、阻燃等级或牌号筛选，就走 Mode C，数字和机理各走各的轨道。

Mode B 在进入 Top-k 之前用 `is_literature_noise_hit` 丢掉参考文献条目、中文期刊前置信息（DOI、收稿日期、基金项目、作者简介、关键词等）、过短作者行和裸标题。英文论文还会丢掉这些样板：以 `Received ... Accepted ...` 开头的收稿/录用日期；正文里的 `ORCID`、`orcid.org`、`© 年份 by the authors`、`Creative Commons Attribution`；`Author Contributions`、`Conflicts of Interest`、`Acknowledgements`、`Copyright ©` 这类样板标题；以及正文以 `Fig. 1`、`Figure 1` 或 `Scheme 1` 开头的孤立题注。以 `Corresponding` 开头、又写着大学或研究所、且没有机理内容的短通讯作者行，同样不进 Top-k。属性卡与表格块永远不算噪声，表里的数字不会被当成题注删掉。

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
- **通道 1 `dense`（v2: 2048 维 / 冻结 v1: 1024 维 COSINE, `ef=max(64, 20)=64`）**：把整句提问编码为稠密向量，搜语义最相近的 20 块（注：以下 RRF 数字推演沿用早期冻结 `v1` 教学示例；`v2` 生产已升级为 DBSF + Max-Dominant）；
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
>
> **新手必看两个常见疑问**：
> 1. **为什么 `retrieval_score = 0.04918` 这么小？是不是检索失败了？**
>    **不是！** RRF 分数不是百分制。当平滑常数 `k = 60`（信息检索界最经典的经验值，用于防止某一路排第 1 的偶然高分把其他两路一票否决）时，一条数据在全部 3 条通道同时拿第 1 名的**理论最高满分**就是 $\frac{1}{61} + \frac{1}{61} + \frac{1}{61} = \frac{3}{61} \approx \mathbf{0.04918}$！你在接口里看到 `0.049` 左右，代表它已经接近满分天花板了。
> 2. **`recall_k = 20` 和 `top_k = 5` 是什么关系？**
>    先“宽进海选”——Milvus 三路粗排各挑 20 条、融合后留 **20 条候选（`recall_k = 20`）**，避免漏掉好答案；再“严出复赛”——把这 20 条送进更慢但更聪明的百炼 `gte-rerank-v2` 精排模型逐字阅读打分，最后只返回得分最高的 **`top_k = 5`** 条给调用方。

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
├── README.md                              # 半专业完整技术手册
├── docker-compose.yml                     # PG 16 + Milvus 2.5.4 + MinIO + etcd（含内存上限与 ./volumes 挂载）
├── pyproject.toml                         # 依赖与 ruff / pytest 配置
├── .env.example                           # 环境变量模板（真实 .env 已 gitignore）
├── docs/PRD.md                            # 产品与架构设计规格书（v2.5）
├── docs/README_PLAIN.md                   # 本文档（零基础大白话完整版）
├── docs/USAGE_GUIDE.md                    # FastAPI 与 FastMCP 超详细实战使用手册
├── docs/EVAL_V2_PRODUCTION_REPORT.md      # 156 题严格冷启动评估报告（commercial_v2）
├── docs/LOAD_BENCHMARK_REPORT.md          # 双轨真实 PG+Milvus+2-Worker 压测报告
├── docs/GATEWAY_GUIDE.md                  # 单端口统一网关交付与接入指南
├── docs/OPTIMIZATION_CHANGELOG.md         # Wave 1 → v1.0 演进总账
├── sql/001..011_*.sql                     # 幂等迁移（001 核心10表 → 007 34族 → 010 33物性/5方向 → 011 24触发器代次表）
├── src/polymer_kb/contracts/              # v1.0 零依赖契约边界（scope/authority/egress/55节点taxonomy）
├── src/polymer_kb/ingestion/tds_layout_adapters.py # 商采多版式 TDS 适配（双态斜杠/行内条件/纯文本 KV）
├── src/polymer_kb/                        # 主系统源码（物理隔离：0 awr 导入）
│   ├── config.py                          # Pydantic Settings 配置
│   ├── domain/                            # 纯领域规则（零外部 IO）
│   │   ├── identity.py                    # 稳定 block_id、MinerU Schema 断言、同源 extract_exact_tokens
│   │   ├── intervals.py                   # 区间解析、±/半开拒收、统一 ε 与 intervals_intersect
│   │   ├── conditions.py                  # NULL 三分支等价与容差比对
│   │   ├── families.py                    # 34 族代码；PA66/PA612 优先于 PA6 等精确分类
│   │   ├── properties.py                  # 33 项商采+科研物性词表、单位白名单与物理边界
│   │   └── standards.py                   # ISO/ASTM/UL/GB 标准族与试样码归一
│   ├── db/{connection.py,migrate.py}      # psycopg3 连接管理与幂等建表迁移 CLI（按文件名顺序执行 sql/*.sql）
│   ├── clients/{dashscope.py,mineru.py}   # 百炼（temp=0 本地缓存、异常脱敏、429/5xx 退避）与 MinerU v4（缓存 + 429/5xx 退避，Retry-After 上限 10 秒）
│   ├── ingestion/                         # Stage 2 解析、校验、冲突闭环与入库管道
│   │   ├── table_grid.py                  # 二维表格网格、严格 has_valid_header、页内脚注绑定
│   │   ├── table_merge.py                 # 安全跨页续表合并与无表头 safe_deferral
│   │   ├── block_builder.py               # MinerU payload → L2 结构感知语义块
│   │   ├── grade_resolver.py              # 牌号防吞并；论文泛称样品加 [doc_id]
│   │   ├── extractor.py                   # qwen-plus 候选抽取；宽表按 max_cells_per_call=30 自适应分片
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
│   │   ├── router.py                      # 三模式路由；严格大写 HB；名单外树脂硬筛选直接拒答
│   │   ├── reranker.py                    # 表头/脚注保护截断 + 百炼 Reranker
│   │   ├── retriever.py                   # HybridRetriever；英文样板去噪与 unsupported_polymer_family
│   │   └── answerer.py                    # Mode A 模板渲染；Mode B/C 先写草稿（answer-v7）再声明核查（answer-verify-v7）
│   ├── api/{schemas.py,service.py,app.py} # 共享服务层 + FastAPI Headless REST 服务（v2.0 12 条公开路径 / 25 条完整路径 / 27 条显式路由）
│   └── mcp/server.py                      # FastMCP 4 个强类型薄封装工具（stdio 服务）
├── eval/                                  # Stage 5 评测框架（物理隔离：0 awr 导入）
│   ├── tds_generator.py                   # 确定性开放基准 TDS PDF 生成器
│   ├── corpus_freeze.py                   # 12 PDF 冻结、E0 PyPDF 构建与 --verify-only 校验
│   ├── dev_check.py                       # Dev-only 校准（硬编码拒绝读取 test_dataset_v1.jsonl）
│   ├── metrics.py                         # Layer 1–3 纯确定性指标计算器
│   ├── blind_eval.py                      # E0–E4b 单次正式盲测与只读归档器
│   └── stress100.py                       # 百篇论文隔离压测（库 polymer_kb_stress100，集合 polymer_knowledge_chunks_stress100，不碰正式冻结语料）
├── data/eval/                             # 受版本控制的锁文件与盲测归档（PDF/缓存/traces 均 gitignore）
│   ├── corpus_manifest.lock.json          # 12 PDF 冻结语料锁（frozen: true, mineru_locked: true）
│   ├── dataset_hashes.lock.json           # 语料与 Dev/Test 双集 SHA-256 锁定文件
│   ├── dev_dataset.jsonl                  # 18 题独立开发校准集
│   ├── test_dataset_v1.jsonl              # 40 题独立正式盲测集
│   ├── eval_report_v1_official.md         # 只读归档官方盲测报告（含 40 题逐题附录）
│   └── eval_report_exploratory_post_peek.md # 探索性复测（不替代官方盲测基线）
└── tests/                                 # 3,358 passed, 2 skipped 自动化回归测试
```

---

## 11. 安装部署、.env 配置与完整使用手册（CLI / FastAPI / FastMCP）

### 11.1 前置软件、硬件要求与 `.env` 全部参数说明

- **前置软件**：
  - **Python 3.12+**
  - **Docker Desktop**（含 `docker compose`，用于一键拉起 PostgreSQL 16 + Milvus 2.5.4 + MinIO + etcd）
  - **两个外部 API Key**：[MinerU 官网](https://mineru.net) 申请 `MINERU_API_KEY`；[阿里云百炼控制台](https://bailian.console.aliyun.com) 申请 `DASHSCOPE_API_KEY`
- **硬件配置建议**：
  - **完整模式（推荐）**：内存 **≥ 16 GB**（运行 PG 16 + Milvus 2.5.4 全套容器）；
  - **低配降级模式**：内存 **8 GB** 也可流畅运行——仅启动 `docker compose up -d postgres`，在 `.env` 里把 `RETRIEVAL_BACKEND` 改为 `pg_local_fallback` 即可免 Milvus 启动。

#### `.env` 环境变量全表（对照 `.env.example`）

| 参数名 | 是否必填 | 默认值 | 含义与填写说明 |
| :--- | :---: | :--- | :--- |
| `MINERU_API_KEY` | **必填**（入新 PDF 时） | 空 | MinerU v4 多模态版面解析 API Key（若只查已入库/已缓存数据可留空） |
| `MINERU_API_BASE_URL` | 默认即可 | `https://mineru.net/api/v4` | MinerU v4 接口地址 |
| `DASHSCOPE_API_KEY` | **必填** | 空 | 阿里云百炼 API Key（用于抽取、向量化与 Rerank 精排；v2 为 `qwen3.7` 2048 维） |
| `DASHSCOPE_BASE_URL` | 默认即可 | `https://dashscope.aliyuncs.com/compatible-mode/v1` | 百炼 OpenAI 兼容接口地址 |
| `PG_HOST` / `PG_PORT` | 默认即可 | `127.0.0.1` / `5432` | PostgreSQL 16 主机与端口 |
| `PG_DATABASE` / `PG_USER` / `PG_PASSWORD` | 默认即可 | `polymer_kb` / `polymer` / `polymer_local_dev` | 本地容器数据库名、账号与密码 |
| `MILVUS_PORT` / `MILVUS_URI` | 端口冲突时改 | `19530` / `http://127.0.0.1:19530` | Milvus 宿主机映射端口；若本机 `19530` 已被占，需**同时**改这两个值（如 `19531` 与 `http://127.0.0.1:19531`） |
| `MILVUS_METRICS_PORT` | 端口冲突时改 | `9091` | Milvus 监控指标端口（冲突可改 `19091`） |
| `MILVUS_COLLECTION_NAME` | 默认即可 | `polymer_knowledge_chunks` | 线上 Milvus 集合名 |
| `RETRIEVAL_BACKEND` | 默认即可 | `milvus` | 检索引擎切换：`milvus`（生产完整三路）或 `pg_local_fallback`（低配免 Milvus 回退） |
| `ENABLE_HEADERLESS_TABLE_MERGE` | 保持 `false` | `false` | 无表头跨页续表激进合并开关；保持关闭以坚持保守安全降级原则 |
| `PROJECT_ROOT` / `DATA_DIR` / `PARSED_CACHE_DIR` / `LLM_CACHE_DIR` / `EVAL_DIR` | 按本机路径改 | `D:\codeSpace\BigModel\polymer-kb\...` | 项目根目录及各类本地持久化缓存目录 |

#### 4 步初始化命令（Windows PowerShell）

```powershell
cd D:\codeSpace\BigModel\polymer-kb

# 1. 复制模板并编辑 .env（填入 MINERU_API_KEY 和 DASHSCOPE_API_KEY）
Copy-Item .env.example .env

# 2. 启动 Docker 基础设施（PG 16 + Milvus 2.5.4 + MinIO + etcd，数据卷均挂载在 ./volumes/）
docker compose up -d

# 3. 创建 Python 3.12 虚拟环境并安装全部依赖
python -m venv .venv
.\.venv\Scripts\pip.exe install -e ".[dev]"

# 4. 执行幂等 SQL 迁移（按文件名顺序跑 sql/001..011；009..011 严禁跑在冻结 v1 库上）
.\.venv\Scripts\python.exe -m polymer_kb.db.migrate --db-name polymer_kb_commercial_v2
```

### 11.2 文档入库、复核与同步对账 CLI（全部实测可复制）

```powershell
# 1. 入库单份 PDF（走 MinerU 缓存、抽取校验、冲突检测与单事务 Outbox 入队）
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.pipeline ingest `
  "path\to\sample.pdf" `
  --doc-type TDS `
  --polymer-family PA66 `
  --manufacturer "Celanese" `
  --primary-grade "Zytel 70G33L" `
  --json

# 2. 消费 Outbox 同步至 Milvus 2.5.4（入完新 PDF 后必须跑这一步，向量库才能查到！）
.\.venv\Scripts\python.exe -m polymer_kb.sync.worker --drain --json

# 3. 双轨对账检查（期望 total_diff = 0）与一键修复
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --check --json
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --repair --json

# 4. 人工复核队列 CLI（处理被拦在 review_queue 里的 ± 行、冲突行、无表头表）
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli list --status open --json
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli approve <prop_id> --reviewer-note "verified against TDS p.1"
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli edit-approve <prop_id> --raw-value-str "275" --raw-unit "MPa" --reviewer-note "confirmed typical value"
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli approve <new_prop_id> --reviewer-note "new revision" --supersede-existing <old_prop_id>
.\.venv\Scripts\python.exe -m polymer_kb.ingestion.review_cli reject <prop_id> --reviewer-note "ocr outlier"
```

> **提示**：执行完 `review_cli approve / edit-approve / reject` 后，再执行一次 `worker --drain --json`，最新的 `property_card` 就会立刻同步到 Milvus。

### 11.3 启动与使用 FastAPI REST 服务

> **每一个端点的参数、约束、PowerShell / curl 样例和真实 JSON**见 [`USAGE_GUIDE.md`](USAGE_GUIDE.md)。本节保留可直接粘贴进 Swagger 的 5 个例子。

```powershell
.\.venv\Scripts\uvicorn.exe polymer_kb.api.app:app --host 127.0.0.1 --port 8000
```

打开 **`http://127.0.0.1:8000/docs`** 即可可视化调试 **v2.0 12 条公开 OpenAPI 纯 RAG REST 接口**（外加 `polymer-kb serve` 同端口挂载的 **4 个 FastMCP 原子工具**，点 `Try it out` → 填 JSON → `Execute`，注意看 **`Server response → Response body`**，不是下方静态 `Example Value`）。下方表格先保留 9 个最核心问答/查表端点供新手上手，其余 3 个为只读目录接口 `/api/v1/catalog*`（原 `/api/v1/projects*` 与 `/api/v1/feedback` 已迁往 **`polymer-studio`**；完整 12 路径见 [`../README.md`](../README.md#113-fastapi-单端口-rest-端点一览)）：

| 方法与路径 | 功能 | 关键返回契约 |
| :--- | :--- | :--- |
| `GET /healthz` | 存活探测（不触发 DB/Milvus 连接） | `{"status":"ok","service":"polymer-kb"}` |
| `GET /readyz` | 就绪探测：PG 四项计数 + 向量索引。未就绪时 HTTP 503 | `ReadinessResponse`：`status`（`ready` / `degraded`）、`postgres_ok`、`index_ok`、`outbox_pending`、`detail` |
| `GET /api/v1/entities/resolve` | 牌号实体消歧 | `exact_canonical` / `approved_alias` / `exact_token` + `relations` |
| `POST /api/v1/query/properties` | **1:1 `MultiPropertyFilterQuery`**（8 个顶层字段，含 `grades`）PG 硬门控 | 单元格 `citation`、单桶完整 `conditions`、`multi_source_values`、`multi_condition_bucket_warning`、`cross_document_synthesis_warning` |
| `POST /api/v1/query` | **三模式路由**（Mode A / B / C + `experiment_id` 开关）。返回结构化 JSON | `route`、`abstained`、`gated_structured_facts`、`supplementary_context`、`mechanism_context` |
| `POST /api/v1/answer` | 同一路由结果上的接地回答。Mode A 为 0 次聊天模型。Mode B/C 默认两步：`answer-v7`（`qwen-plus`）写草稿，`answer-verify-v7`（异构 `deepseek-v4.1-flash` 优先 / `qwen-plus` 兜底）逐句核查，均 `temperature=0`，各自本地永久缓存 | `AnswerResponse`：`answer_text`、`citations[].verified`、`warnings`、`abstention_reason`、内嵌 `query_response` |
| `POST /api/v1/search/literature` | 显式 Mode B 混合文献/卡片检索 | 显式 `evidence_role`、`can_promote_numbers_as_verified_fact`、`rerank_score`、`channels` |
| `GET /api/v1/evidence/{block_id}` | 原文块与单元格溯源（可选 `prop_id`） | 完整原文、HTML、LaTeX、`table_grid_json`、`linked_footnote_text`；放行行返 `property_fact`，未放行行仅返 `property_audit` |
| `GET /api/v1/documents/{doc_id}/revisions` | 历史版次审计 | 同 `revision_group_key` 下全部同域版次、活跃块数与各审核状态计数 |

#### 11.3.1 手把手实战：5 个可直接复制进 Swagger 测试的真实样例

打开 `http://127.0.0.1:8000/docs` → 展开 **`POST /api/v1/query`** → 点右上角 **`Try it out`** → 清空输入框，粘贴下面任意一段 JSON → 点蓝色 **`Execute`** → **向下滚动看 `Server response` 下的 `Response body`**（不要看最下面写满 `"string"` 的静态文档模板 `Example Value`！）：

1. **样例 1 — Mode A 跨属性硬筛选（查数选材，直接走 PostgreSQL SQL）**：
```json
{
  "query": "筛选干态拉伸强度不低于 190 MPa 且拉伸模量不低于 10000 MPa 的 PA66 牌号",
  "top_k": 5
}
```
> **怎么判断返回对了？** 看 `route.mode == "A"`、`abstained == false`、`gated_structured_facts.rows` 里只放行了 **`Zytel 70G33L`（195 / 10500）** 与 **`Ultramid A3EG6`（190 / 10200）**，而拉伸仅 185 MPa 的 `Ultramid A3WG6` 和 180 MPa 的 `Zytel 70G30HSL` 已被彻底踢除！

2. **样例 2 — Mode B 中文科学机理检索（走 Milvus 三路 + 百炼精排）**：
```json
{
  "query": "二乙基次磷酸铝在环氧树脂中的阻燃增韧机理是什么？",
  "top_k": 5
}
```
> **怎么判断返回对了？** 看 `route.mode == "B"`、`abstained == false`、`mechanism_context` 前几条精准命中《二乙基次磷酸铝形貌调控及其在阻燃增韧环氧树脂中的应用》的正文机理段落，且 `rerank_score` 高于 `0.25`。

3. **样例 3 — Mode C 复合查询（既筛数又查机理，双轨隔离返回）**：
```json
{
  "query": "Zytel 70G33L 干态拉伸强度是多少？同时解释尼龙66阻燃或增韧相关机理",
  "top_k": 5
}
```
> **怎么判断返回对了？** 看 `route.mode == "C"`：`gated_structured_facts` 里有精确的 `195 MPa` 干态数据（带页码行列坐标），同时 `mechanism_context` 里独立返回了论文机理段落，互不污染。

4. **样例 4 — 库外问题安全拒答（验证零幻觉）**：
```json
{
  "query": "PTFE 涂层的低摩擦系数与氟碳链结构有什么关系？",
  "top_k": 5
}
```
> **怎么判断返回对了？** 这是一句**机理问法**，没有比较符，也不是在筛牌号，所以会先去文献里检索。语料库里没有 PTFE 文档，精排 Top-1 低于阈值 `0.25`，系统返回 **`"abstained": true, "abstention_reason": "low_relevance"`**，并且 `mechanism_context` 为空 `[]`，绝不瞎编。
>
> 如果改成硬筛选，例如“筛选 PVC 拉伸强度不低于 20 MPa 的牌号”（`PVC` 不在 **34 族**里；注意早期不收录的 `PTFE` / `ABS` / `POM` / `PPS` / `PMMA` 现已通过 `sql/007` 正式收录！），路由会在解析阶段直接拒答 **`unsupported_polymer_family`**：**0 次向量检索、0 次模型调用**。见 §14 第 8 条。

5. **样例 5 — 调 `POST /api/v1/query/properties` 精确 JSON 契约直查（不经自然语言解析，适合程序/Agent 对接）**：
```json
{
  "polymer_family": "PA66",
  "allow_cross_doc_join": false,
  "caller_scope_filter": "public",
  "predicates": [
    {
      "property_name_std": "tensile_strength",
      "comparator": "gte",
      "value_si": 190.0,
      "condition_state": "dry",
      "value_role": "typical_or_nominal",
      "range_match_policy": "strict_guaranteed"
    },
    {
      "property_name_std": "hdt",
      "comparator": "gt",
      "value_si": 240.0,
      "condition_load_mpa": 1.8
    }
  ]
}
```

#### 11.3.2 核心 API 请求与返回字段含义字典（读懂 Swagger 请求与响应）

**A. 请求参数关键字段（`POST /api/v1/query` 与 `POST /api/v1/query/properties`）**：
- `query`：自然语言提问（中英文皆可）。
- `top_k`：最终返回的证据条数（默认 `5`，范围 `1~50`）。
- `caller_scope_filter`：可见域隔离过滤值（默认 `"public"`）。
- `allow_cross_doc_join`：是否允许跨多份文档拼凑同一牌号的不同物性（默认 `false`，强制同文档交集；设为 `true` 时若跨文档拼凑会自动打 `cross_document_synthesis_warning=true`）。
- `min_trust_level`：最低可信等级门槛（`null` 不过滤，可设 `"model_extracted"` 或 `"expert_verified"` 仅查人工专家审批过的事实）。
- `experiment_id`：消融配置切换（留空默认走线上完整 `E4b`；也可传 `"E1"` / `"E2a"` / `"E2b"` / `"E3"` / `"E4a"` / `"E4b"` 对比各通道效果）。
- `grade` / `grades`：限定一个或多个标准牌号。`grades` 是字符串列表，会去空白、去空串并去重，再与 `grade` 合并。HTTP 的 `/api/v1/query/properties` 有 `grades`；MCP 的 `query_structured_properties` 目前没有这个参数。
- `predicates[]`（`PropertyPredicate` 谓词数组，用于 `/api/v1/query/properties`）：`property_name_std`（**33 项标准物性名**）、`comparator`（`"eq"`/`"gt"`/`"gte"`/`"lt"`/`"lte"`/`"between"`）、`value_si`（单边界 SI 数值）或 `value_si_min` + `value_si_max`（`between` 双边界）、`enum_value_std`（UL94 等级如 `"V-0"`）、`range_match_policy`（`"strict_guaranteed"` 或 `"overlap_candidate"`）、`allow_approximate`（是否允许约数 `~v`，默认 `false`）、`value_role`（默认 `"typical_or_nominal"`）、以及可选的测试条件和容差字段（`condition_state`、`condition_temp_c`、`condition_load_mpa`、`condition_load_kg`、`condition_direction`、`condition_thickness_mm` 等）。

**B. 返回字段关键含义**：

1. **顶层路由响应 `RoutedQueryResponse`（`POST /api/v1/query`）**：
   - `route`（`RouteDecisionPayload`）：`mode`（实际走的 `"A"` / `"B"` / `"C"`）、`triggered_mode_a`（是否命中结构化触发信号）、`trigger_reasons`（触发原因列表，如 `["comparator_or_range", "value_with_unit_or_enum", "grade_filter_or_lookup"]`）、`has_mechanism_intent`（是否含机理问答意图）、`routing_enabled`（强路由总开关是否开启）。
   - `abstained` / `abstention_reason`：是否安全拒答及原因（如 `"unsupported_polymer_family"`、`"structured_parse_failed"`、`"empty_intersection"`、`"low_relevance"`、`"no_evidence"`）。`unsupported_polymer_family` 表示硬筛选点名了 **34 族以外**的树脂，解析阶段就停，没有向量检索，也没有聊天模型。
   - `gated_structured_facts`（`GatedQueryResult`）：**权威结构化数值真源**（仅 Mode A / C 填充，见下条）。
   - `supplementary_context`（`list[EvidenceItemPayload]`）：Mode A 命中事实对应 `allowed_block_ids` 白名单内回捞的原表/原文佐证，**仅供核对上下文**。
   - `mechanism_context`（`list[EvidenceItemPayload]`）：Mode B / C 独立机理轨道检索到的文献/属性卡证据列表。

2. **结构化硬门控结果 `GatedQueryResult` 与单条事实 `GatedPropertyFact`**：
   - `allow_cross_doc_join` / `cross_document_synthesis_warning`：是否允许跨文档拼接不同物性；当确实跨文档拼凑出候选牌号时自动置警告为 `true`。
   - `multi_source_values`：同牌号同条件桶下存在多篇来源且差异 ≤ 10% 合法共存时为 `true`（提醒调用方全部列出，勿静默取均值）。
   - `multi_condition_bucket_warning`：同一物性命中 ≥ 2 个不等价测试条件桶（如干态与湿态同时命中）时为 `true`，要求分桶呈现。
   - `allowed_block_ids`：本次放行事实所对应的精确来源块白名单，严格限制后续原文补全范围。
   - `buckets`（`list[ConditionBucketGroup]`）：按 `(grade_id, property_name_std, value_role_bucket, conditions)` 分桶后的结构化视图，每桶含完整 `conditions`（`ConditionEcho`）与 `facts`。
   - `rows` 中的单条 `GatedPropertyFact`：除 §5.6 / §5.7 的标准物性字段外，额外包含 `match_certainty`（`"strict_guaranteed"` 严格满足区间 或 `"possible_overlap"` 仅重叠候选）、`predicate_idx`（命中的第几条查询谓词，0-based）、`conditions`（完整 10 项测试条件回显，空值字段显式保留 `null`）、`citation`（单元格级坐标：`doc_id`、`block_id`、`evidence_quote`、`evidence_page`、`evidence_bbox`、`source_row_idx`、`source_col_idx`、`bound_col_header`、`bound_footnote_markers`）。

3. **向量/混合证据项 `EvidenceItemPayload`（出现在 `supplementary_context`、`mechanism_context`、`results`）**：
   - `chunk_id` / `chunk_kind` / `block_type`：检索块主键、轨道类型（`parsed_chunk` / `property_card`）及形态（`table` / `text` / `formula` / `card`）。
   - `evidence_role`：证据安全角色——`"verified_property_card"`（干净属性卡）、`"literature_text"`（论文机理正文）、`"raw_table_context"`（未经逐行审核的原始表格块）。
   - `can_promote_numbers_as_verified_fact`：**防幻觉核心安全锁**——仅 `"verified_property_card"` 为 `true`；`"raw_table_context"` 与 `"literature_text"` 恒为 `false`，严禁上层 LLM 把原表里对照牌号或未审核 `±` 数字当作筛选结论输出！
   - `retrieval_score`：Milvus 粗排得分（多路检索时为 RRF 融合分 $\sum \frac{1}{60 + \text{rank}_c}$，三路全第一上限约 `0.04918`）。
   - `rerank_score`：阿里云百炼 `gte-rerank-v2` 精排相关性得分（`0~1`，越高越相关；未启用精排时为 `null`；Mode B 下若 Top-1 `< 0.25` 触发 `low_relevance` 拒答）。
   - `channels`：本次参与召回的通道列表（如 `["dense", "bm25", "exact"]`）。
   - 其余标量与文本字段（`doc_id`、`block_id`、`doc_type`、`polymer_family`、`canonical_grade`、`page_no`、`bbox_json`、`trust_level`、`scope_tag`、`header_context`、`body_text`、`footnote_text`）含义与 §6.1 Milvus 字段字典完全一致。

4. **就绪与接地回答（`GET /readyz`、`POST /api/v1/answer`）**：
   - `ReadinessResponse`：`status` 为 `"ready"`（HTTP 200）或 `"degraded"`（HTTP 503）。`postgres_ok` 与 `index_ok` 分别表示 4 项 PG 计数和向量索引探测是否成功。计数字段是 `documents_ready`、`active_blocks`、`searchable_properties`、`outbox_pending`（`milvus_sync_outbox.status = pending` 的条数，完全同步时期望 `0`）。`detail` 会把 Bearer、URL 密码和配置里的密钥脱敏成 `[REDACTED]`。`/healthz` 的 `ok` 只说明进程还在，不能代替这次检查。
   - `AnswerResponse`：`answer_text` 是可读正文。Mode A 与 `structured_answer_text` 相同，由代码模板渲染，**0 次聊天模型**，也不调用声明核查器。Mode B/C 的机理解释默认走两步，`temperature=0`，并且各自永久缓存在 `data/llm_cache/`：第 1 步合成（`prompt_version="answer-v7"`，`qwen-plus`，`dashscope_answer_synthesizer`）要求每句事实和因果都挂上 `[doc_id|block_id|p.N]`。如果草稿里的坐标一个都对不上已检索证据，整段拒答 `unverified_citations`，不再进入第 2 步；第 2 步声明核查（`prompt_version="answer-verify-v7"`，异构 `deepseek-v4.1-flash` 优先 / `qwen-plus` 兜底，`dashscope_answer_verifier`）像审稿人逐句核对有没有把“升高”说成“降低”、有没有私自加“最显著/主要”、有没有把机理套到别的材料上，没依据的句子删掉或改写。核查器明确表示删完没有还站得住的事实时，`abstention_reason` 为 `"insufficient_evidence"`。核查器自己抛错，或者把原先已经对上的坐标全部删光，就退回第 1 步已经验过引用的初稿，不会空手而归。Mode B 把通过核查的文献说明写入 `answer_text` 与 `mechanism_answer_text`。Mode C 用 `[Verified Structured Properties]` 与 `[Literature Mechanism Context]` 分两段；机理缺失不挡住结构化结果，`warnings` 追加 `"no_grounded_literature_mechanism"`。`query_response` 是同一次路由检索的完整结果。
   - `MultiPropertyFilterQuery` 增加第 8 个顶层字段 `grades: list[str] | None`。列表去空白、去空串并按原文去重，再与 `grade` 按 casefold 合并。默认 `build_default_retriever` 接入 `llm_parser=dashscope_structured_query_parser`（`qwen-plus`，`temperature=0`）。确定性解析失败才调用它；仍不合法则 `structured_parse_failed`，不回落 Mode B。MCP 的 `query_structured_properties` 仍是 7 个参数，不含 `grades`。

### 11.4 启动与接入 FastMCP 服务（4 个强类型薄封装工具）

> **stdio 为什么没有 HTTP 地址、4 个工具怎么逐项调用**见 [`USAGE_GUIDE.md`](USAGE_GUIDE.md) 第 2 章和第 4 章。

FastMCP 通过 stdio 暴露精确 **4 个工具**（共享 `PolymerKBService`，零重复 SQL）：
1. `resolve_material_entity`
2. `query_structured_properties`（7 个参数，不含 `grades`；多牌号对比走 HTTP，或按牌号拆开调用）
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

## 12. v1.0 实测账本与历史正式盲测结果（E0–E4b 教学图解）

### 12.1 v1.0 最新实测一图看懂（`commercial_v2` · 2026-12-29）

| 验收项目 | v1.0 大白话结果 |
| :--- | :--- |
| **156 题严格冷启动评估**（[`EVAL_V2_PRODUCTION_REPORT.md`](EVAL_V2_PRODUCTION_REPORT.md)） | 主档 `full_verified`（独立空缓存，`cache_hit_rate=3.3%` 同档复用）：**`93.0% (145/156)`** 通过！路由 **`98.7%`**、Doc Hit@5 **`100.0%`**、引用核验 **`100.0%`**、注入防御 **`100.0%`**、Near-Miss **`87.5%`**、Mode D **`90.0%`**；P50 `11.8 s` / P95 `30.4 s` / 单题约 `¥0.00775` |
| **双轨真实压测**（[`LOAD_BENCHMARK_REPORT.md`](LOAD_BENCHMARK_REPORT.md)） | 淘汰早期 `544 ms` mock！Track 1（真 PG16 + 真 Milvus + 2-Worker Uvicorn，`c=4/8/16/32`，`redis_mode="disabled_local"`）：**`160/160` HTTP `200`**、峰值 **`46.53 req/s`**、`corpus_generations` 执行 **`0.118 ms`**、`pg_stat_activity` 峰值 `14/4`；Track 2（真 DashScope 分档空缓存真冷启动）：**`12/12` 成功、`0%` 失败、熔断器全 `closed`** |
| **三库 PG↔Milvus 零差异对账** | 冻结 `polymer_kb (v1)` **`1,055 + 22`**、`stress100` **`20,387 + 253`**、`commercial_v2` **`22,737 + 421`**（全部 **`total_diff=0`**） |
| **自动化测试与代码检查** | `pytest` **`3,358 passed, 2 skipped`** · `ruff` **0 告警** |

### 12.2 历史单次正式盲测结果（E0–E4b 七组单变量消融教学图解）

> **给新手 20 秒看懂这张评测表（每个指标代表什么？）**：
> - **单变量消融（`E0 → E4b`）**：就像给汽车逐个装零件测圈速——从最简基线 `E0`（普通 PDF 固定切块 + 单纯向量搜索）出发，每次只多开一个模块，看哪一步带来了真实提升。
> - **`Doc Recall@5` / `Block Recall@5`**：前 5 条结果里有没有找齐正确答案所在的“文档”和“精确原文块”（`1.0000` = 100% 全部找齐）。
> - **`MRR@5` / `NDCG@5`**：不仅看找没找到，还看正确答案排得够不够靠前（排第 1 名得分最高，排第 5 名得分低；`1.0000` = 每次都稳居第一！）。
> - **为什么 `E3`（加了 Rerank）的 `Doc@5` 比 `E2b` 低，但 `Block@5` 和 `MRR` 反而涨了？**：在没有硬门控和属性卡之前，纯 Rerank 模型会把同一份长表格所在文档的多块集中推上前列，提升了精确块排位（`MRR +0.195`），但挤掉了其他候选文档；随后加上 `property_card`（`E4a`）和三模式路由 + SQL 硬门控（`E4b`）后，`Doc@5` 直接跃升至满分 **`1.0000`**、`Block@5` 跃升至 **`0.9643`**，同时把 `E0–E4a` 普遍存在的 **7~13 题硬门控误放** 直接打成 **`0`**！
> - **什么是 `Review-Gated Coverage = 28/30`？**：30 道有答案测试题中，有 2 道故意针对尚未人工审核的 `±` 阻塞行（`BLOCKED_BY_REVIEW`），系统正确拦截拒答了（2/2）；其余 28 道可答题目用于计算检索召回率。
> - **什么是「异构裁判」？**：生成答案用 `qwen-plus`，打分裁判不用同家族模型，而是换完全不同厂商的 `deepseek-v4.1-flash`（外加 `glm-5` 交叉复核），防止“自己给自己打满分”。

完整只读归档报告见 [`../data/eval/eval_report_v1_official.md`](../data/eval/eval_report_v1_official.md)（批次 `s502o-20261215T131415Z`，40 题盲测集 × 7 组 = 280 条轨迹全部落库 PG，冻结后 **0 次** MinerU 重调）。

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

探索性复测见 [`../data/eval/eval_report_exploratory_post_peek.md`](../data/eval/eval_report_exploratory_post_peek.md)。它不替代上面的只读官方盲测基线。

Wave 1/2 优化后，该次复测的 `E4b` 结构化事实精确率提升至 **`21/21 = 100.0%`**，开放机理忠实度提升至 **`5/7 = 71.4%`**。

硬门控正式误放仍为 **`0`**。

---

## 13. 测试验收、合规红线与 AWR 物理隔离

```powershell
# 静态检查（ruff 0 告警）
.\.venv\Scripts\ruff.exe check src tests eval

# 全量自动化测试（v1.0 基线：3,358 passed, 2 skipped）
.\.venv\Scripts\pytest.exe -q

# 校验冻结语料与线上索引 0 差异（0 MinerU 调用）
.\.venv\Scripts\python.exe -m eval.corpus_freeze --verify-only
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --check --json
```

- **版权与密钥红线**：`.gitignore` 严格屏蔽 `.env`、`volumes/`、`data/raw_pdfs/`、`data/parsed_cache/`、`data/llm_cache/`、`data/eval/eval_traces/` 及所有 `*.pdf`，严禁商业/期刊 PDF、原文缓存或 API Key 进仓库。
- **AWR 物理隔离**：`src/polymer_kb/` 与 `eval/` 经 AST 静态扫描与屏蔽导入子进程测试验证 **0 处 `awr` 导入**，即使 AWR 离线或被移除，主系统依然独立稳定运行。
- **盲测防覆写守卫**：`eval/blind_eval.py --official` 检测到只读 `data/eval/eval_report_v1_official.md` 已存在时会拒绝覆写；后续基于本轮盲测结果的改进验证请使用 `--exploratory` 输出至 `data/eval/eval_report_exploratory_post_peek.md` 或启用新评测集 `v2`。
- **百篇论文与商采隔离库**：`eval/stress100.py` 在独立库 `polymer_kb_stress100`（`20,387 + 253 / diff=0`）中运行，`commercial_v2` 在 `polymer_kb_commercial_v2`（`22,737 + 421 / diff=0`）中运行；两者均不碰冻结库 `polymer_kb (v1)`（`1,055 + 22 / diff=0`）。全库自动化测试现为 **`3,358 passed, 2 skipped`**。

---

## 14. 新手常见踩坑与排错指南（FAQ）

| 常见现象 / 报错 | 真正原因 | 一键解决办法 |
| :--- | :--- | :--- |
| **1. `docker compose up -d` 报 `19530` 端口已被占用** | 本机其他服务或旧 Milvus 容器占用了 `19530` / `9091` 端口 | 在 `.env` 中修改 `MILVUS_PORT=19531`、`MILVUS_URI=http://127.0.0.1:19531`、`MILVUS_METRICS_PORT=19091`，再重新 `docker compose up -d` |
| **2. 在 Swagger `/docs` 点了 `Execute`，看到一堆 `"string"` 和 `0`？** | 你看成了下面静态文档区的 **`Example Value`**，那不是接口真实返回 | 点完蓝色 `Execute` 后，看紧挨着上面的 **`Server response → Code 200 → Response body`**，那里才是真实数据 |
| **3. 查中文机理题返回 `DashScope HTTP 400: Arrearage`** | 阿里云百炼账户有小额欠费，或当前免费额度列表未覆盖 `text-embedding-v3` / `gte-rerank-v2` | 在阿里云费用中心结清小额欠费（几毛到几块钱即可）后立即恢复 200 OK；已命中 `data/llm_cache/` 的历史提问不会再扣费 |
| **4. 刚用 `pipeline ingest` 导入了新 PDF，但查机理搜不到？** | 入库管道只把同步事件写进了 PG 的 `milvus_sync_outbox`，还没刷进 Milvus | 运行 `.\.venv\Scripts\python.exe -m polymer_kb.sync.worker --drain --json`，再跑 `reconcile --check --json` 确认 `total_diff = 0` |
| **5. PDF 明明有某个数字（如弯曲强度 `275 ± 10 MPa`），为什么查不到还拒答？** | 该行因为含 `±`、缺条件、单位非法或无表头，被确定性校验器安全拦进了 `review_queue`（处于 `pending_review`），视图 `v_searchable_properties` 禁止放行未审行 | 运行 `review_cli list --status open --json` 查看拦截原因码；确认无误后用 `review_cli approve` 或 `edit-approve` 人工批准，再跑 `worker --drain --json` 立即生效 |
| **6. 电脑只有 8 GB 内存，起 Milvus 容器卡死或 OOM？** | Milvus + etcd + MinIO 组合对内存有一定要求 | 只启动 PG：`docker compose up -d postgres`，在 `.env` 设置 `RETRIEVAL_BACKEND=pg_local_fallback`，无需 Milvus 即可完整运行入库与查询 |
| **7. 为什么有时拿到一堆 JSON，有时又能直接看到一段中文？** | 两条路都开着。`POST /api/v1/query` 和 4 个 MCP 工具返回结构化 JSON，这是零幻觉底座，不让聊天模型自由发挥。`POST /api/v1/answer` 在同一份证据上写人话：Mode A 用确定性模板，不花聊天模型的钱；Mode B/C 先用 `qwen-plus`（`answer-v7`，`temperature=0`）按证据写草稿，每句都要挂 `[doc_id\|block_id\|p.N]`，再用异构审稿器（`answer-verify-v7`，`deepseek-v4.1-flash` 优先 / `qwen-plus` 兜底）逐句找茬，说反了或没依据的句子会被删掉或改写 | 要表格和精确数字时调 `/api/v1/query`。要带坐标、并且找过茬的自然语言时调 `/api/v1/answer`。也可以按 §11.4 把 JSON 工具挂进 Cursor / Claude / AI Agent |
| **8. 为什么问 PVC / PS / 芳纶做筛选，直接拒答 `unsupported_polymer_family`？** | 库里的高分子大类已通过 `sql/007` 扩到 §3.1 那 **34 种**（`ABS`/`POM`/`PBT`/`PPS`/`PMMA`/`PTFE`/`LCP`/`PEI`/`PA11/12/46/612/9T/10T`/`PPA`/`PES`/`PPSU` 现在都已支持！）。但 `PVC`（聚氯乙烯）、聚苯乙烯 `PS`、芳纶（`aramid`/`Kevlar`）、`PEKK`、`PBI`、`PETG`、`PHBV`、`ASA`、`SAN`、`PA610`、`PA6T` 仍不在 34 族里。做硬筛选且没点到已收录家族或具体牌号时，路由器直接拒答 `unsupported_polymer_family`，**0 次向量检索、0 次聊天模型**，绝不硬凑答案 | 换成已收录家族再问（如 `PA66`、`PC`、`ABS`、`PTFE`、`PEEK` 等）。如果只是问机理、句子里没有筛选数字，系统仍按 Mode B 去文献里找，找不到再因相关性太低拒答（`low_relevance`） |
| **9. 网页前端去哪了？以后怎么用界面？** | 交互式 Web 门户已 100% 迁往独立的上层工作台仓库 **`polymer-studio`**（`apps/portal`）。`polymer-kb` 本仓已正式进入 **M1 Headless 纯粹 RAG 模式**，仓内所有前端代码与文档均已清理，以后专注提供 PostgreSQL + Milvus + REST（15 公开端点）+ MCP（4 工具）+ CLI 底座 | 使用界面请打开 `polymer-studio`；只调后端/AI Agent 直接接本仓 REST API 或 `/mcp` |
