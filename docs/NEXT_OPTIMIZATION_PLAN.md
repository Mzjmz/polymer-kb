# Polymer-KB 下一阶段优化方案（Wave 5 / OPT-5 预案）

> [!NOTE]
> **M1 Headless 归档声明**：本文为 Wave 5 历史规划文档。原仓内 Web 控制台 `src/polymer_kb/api/ui.py` 与前端相关实现已迁至独立上层工作台仓库 **`polymer-studio`**（`apps/portal`），并于 M1 从 `polymer-kb` 彻底移除，不再作为本仓交付物；历史验收指标原样保留供溯源。

> **状态**：✅ **已完成并验收提交**（2026-12-22，commit `0134b9e`，`570 passed`，100 篇忠实度 `11/12` / 英文 `3/3`，`/api/v1/answer p95` 腰斩至 `15.98s`）。  
> **最新总账与后续待办（Wave 7B / 7C / 6D）请统一查看**：[OPTIMIZATION_CHANGELOG.md](./OPTIMIZATION_CHANGELOG.md)  
> **原基线 Commit**：`a4a8a97`（全量测试 `544 passed`，冻结 `v1` 账本 `1055 + 22 / total_diff=0`）

---

## 1. 问题现场与实测根因剖分

在 `stress100`（100 篇真实中英文高分子论文 + 4 份 TDS，共 `104` 文档、`19,378` 个有效文本块）的 Web 问答台实测宽泛问题：

> `阻燃剂改性对聚合物力学性能和阻燃性能有什么影响？`

端到端耗时 **`33,353 ms`（33.35 秒）**，且暴露出检索多样性与前端可读性问题。通过逐阶段探针与本地 DashScope 缓存时间戳对账，准确拆解如下：

### 1.1 耗时剖分结论（检索层健康，瓶颈在双轮串行全量生成）

| 环节 | 实测耗时 | 占比 | 现状判断 |
| --- | ---: | ---: | --- |
| Query Embedding (`text-embedding-v3`) | `~604 ms` | 1.8% | 正常（云端 RTT） |
| **PG 全文 + Milvus 向量召回 + RRF 融合** | **`~687 ms`** | **2.0%** | **完全合格**（1.9 万块亚秒级） |
| DashScope 精排 (`gte-rerank-v2`) | `~158 ms` | 0.5% | **优秀** |
| **多路召回 + 融合 + 重排小计** | **`~1.44 s`** | **4.3%** | **健康，不是瓶颈** |
| 一阶段答案生成 (`qwen-plus`, `answer-v3`) | `~15.5 s` | 46.5% | `prompt=2038, completion=703`（914 字，~45 tok/s） |
| 二阶段事实核验 (`qwen-plus`, `answer-verify-v1`) | **`~16.4 s`** | **49.2%** | **核心瓶颈**：`prompt=2720, completion=726`，把 955 字答案全文重新吐了一遍 |
| **端到端总计（无流式）** | **`33.35 s`** | **100%** | **交互体验不合格** |

### 1.2 同步暴露的其他 3 个体验短板

1. **单篇论文霸榜（检索多样性不足）**：宽泛聚合物问题下，4 条已核验引用全部来自同一篇 PC 阻燃综述论文（`doc_63f4226c821e` 的 `p.2/p.3/p.5`），`top_k=5` 缺少单文档上限控制，其他体系（PA/PP/EP/PLA 等）未获得展示位。
2. **前端未解析轻 Markdown**：答案中的 `**对力学性能的影响：**`、`- ` 列表项因纯 `textContent` 渲染而原样露出星号。
3. **引用胶囊可读性与日志噪音**：
   - 引用胶囊仅显示内部 Hash ID（如 `doc_63f4226c821e_p3_text_5cc771a20090 · p.3`），未展示人类可读的论文短名（`file_name`）。
   - 未声明内联图标，浏览器自动请求 `GET /favicon.ico` 产生无害 `404` 日志。

---

## 2. 优化目标（Wave 5 验收标准）

| 指标 | 当前基线（`a4a8a97`） | Wave 5 目标 |
| --- | --- | --- |
| Mode B 冷启动端到端耗时（有核验） | `~33 s` | **`<= 10 ~ 14 s`**（初稿无错时二阶段 `< 1.5 s`） |
| Mode B 快速模式（跳过二阶段核验） | 仅 CLI `--no-verify` | Web + API + CLI 统一可控，`<= 8 ~ 10 s` |
| 100 篇基准 Faithfulness | `11/12 (91.7%)` | **`>= 11/12 (91.7%)`**（严禁为提速掉忠实度） |
| Citation Verified / Doc Hit@5 / Abstention | `100% / 100% / 100%` | **全部保持 `100%`** |
| 宽泛综述题引用去重论文数 | `1 篇`（霸榜） | **`>= 2 ~ 3 篇`**（当库内存在多篇高相关论文时） |
| Web 控制台渲染质量 | 露出 `**`、仅 hash ID、`/favicon.ico` 404 | 安全轻 Markdown + 论文短名胶囊 + 零 404 |
| 冻结 `v1` 账本与 OpenAPI 契约 | `1055 + 22 / diff=0`，9 REST 端点 | **严格不变** |

---

## 3. 并行实施拆解（4 个子任务，前 3 条可直接并发）

> **文件隔离矩阵（并发无冲突）**：  
> - **OPT-5.1**：`src/polymer_kb/query/answerer.py`、`tests/test_opt5_diff_verifier.py`  
> - **OPT-5.2**：`src/polymer_kb/query/retriever.py`、`tests/test_opt5_doc_diversity.py`  
> - **OPT-5.3**：`src/polymer_kb/api/schemas.py`、`src/polymer_kb/api/service.py`、`src/polymer_kb/api/ui.py`、`tests/test_ui_web_console.py`  
> *(注：若 OPT-5.1 也需暴露 `enable_verification` 请求参数，由主代理或 OPT-5.3 统一写入 `schemas.py` + `service.py`，避免两轨同改一个文件。)*

---

### Track 1（OPT-5.1）：Mode B 二阶段差分审计提速（核心提速刀）

- **改动文件**：`src/polymer_kb/query/answerer.py`、新增 `tests/test_opt5_diff_verifier.py`
- **现状问题**：`dashscope_answer_verifier`（`answer-verify-v1`）每次把完整答案逐字重写一遍（~700+ tokens，`~16s`），即便初稿 100% 忠实。
- **改造设计**：
  1. 新增 `answer-verify-v2` 差分审计协议（`response_format={"type": "json_object"}`）：
     - 输入：带编号的初稿句子（`S1`, `S2`, ...）+ 检索原文段落。
     - 输出极简 JSON：
       - 全量忠实时只返回：`{"verdict": "pass", "edits": []}`（~10 tokens，耗时从 `16.4s` 压到 **`< 1s`**）。
       - 存在缺陷时仅返回需修订/删除的句号：`{"verdict": "patch", "edits": [{"id": "S2", "action": "replace", "text": "..."}, {"id": "S4", "action": "drop"}]}`。
       - 无任何受支持句时返回：`{"verdict": "abstain", "edits": []}`。
  2. **兜底安全网**：若 JSON 解析失败或返回结构非法，安全回退到保守校验（或记录告警不破坏已有引用校验门控），绝对不出现静默放行未核验幻觉。
  3. **一阶段输出精简（`answer-v4` 可选）**：在 `_SYSTEM_PROMPT` 强化“精炼要点式回答（优先 3~5 条核心结论，避免冗长重复）”，把一阶段 `completion_tokens` 从 `~700` 控制在 `~300~450`，可再省 `5~7s`。
  4. **可配核验模型**：允许 `dashscope_answer_verifier(..., model_id=...)` 实测 `qwen-plus` vs `qwen-turbo` / `qwen-flash` 在 100 篇基准上的忠实度与耗时，仅在不掉分的前提下切换默认轻量核验模型。
- **验收**：
  - 单测覆盖 `pass`（零重写）、`patch`（精准替换+删句保留原引用）、`abstain`、非法 JSON 兜底；
  - 在 `stress100` 12 题基准上实测：Faithfulness `>= 11/12`，平均耗时显著下降。

---

### Track 2（OPT-5.2）：多文档检索多样性上限（解决单篇论文霸榜）

- **改动文件**：`src/polymer_kb/query/retriever.py`、新增 `tests/test_opt5_doc_diversity.py`
- **现状问题**：重排（`gte-rerank-v2`）后直接截断前 `top_k` 条，导致单篇综述论文容易占满 4/5 或 5/5 名额。
- **改造设计**：
  1. 在 `HybridRetriever.retrieve()` 重排后选取最终 `top_k` 时，引入轻量的 **Per-Document Diversity Cap**（如默认 `max_chunks_per_doc: int | None = 2`）：
     - 第一轮按重排分数从高到低遍历候选，每个 `doc_id` 最多入选 `max_chunks_per_doc` 块，直到凑满 `top_k`；
     - **优雅回填（Graceful Backfill）**：若去重后不足 `top_k` 块（例如库里确实只有 1~2 篇论文讲该冷门主题，或用户问题定向指定了某个特定牌号/单篇论文），第二轮再按原重排顺序把剩余高分块补齐到 `top_k`，确保**绝不人为丢证据**。
     - **相关性保护阈值**：仅当候补文档的重排分不低于最低相关性门槛（如高于 Top-1 分数的合理比例或绝对分阈值）时才优先跨文档多样性替换，避免把无关文档硬塞进 Top-5。
  2. 保持向后兼容：`max_chunks_per_doc=None` 可关闭；确保 `data/eval` 既有评估实验可复现且不破坏已有单测。
- **验收**：
  - 宽泛问题（如阻燃改性、回收解聚等）实测引用论文数从 `1 篇` 提升至多篇；
  - 100 篇基准 `Doc Hit@5` 保持 `12/12 (100%)`，既有 544 项测试零回退。

---

### Track 3（OPT-5.3）：Web 控制台可读性打磨 + 引用论文名 + 快速模式开关

- **改动文件**：`src/polymer_kb/api/schemas.py`、`src/polymer_kb/api/service.py`、`src/polymer_kb/api/ui.py`、`tests/test_ui_web_console.py`
- **改造设计**：
  1. **引用携带 `file_name`**：
     - 在 `AnswerCitationPayload` 增加可选字段 `file_name: str | None = None`（完全向后兼容）。
     - 在 `PolymerKBService.answer_query()` 组装 `AnswerResponse` 时，按涉及的 `doc_id` 集合做一次批量查询（或直接复用检索结果中已有元信息）补齐 `file_name`，零 N+1 查询。
  2. **引用胶囊展示论文短名**：
     - 正文内联胶囊与底部引用区优先展示精简后的论文文件名 + 页码（例如 `PC阻燃改性研究 · p.3`，超长截断至约 22 字符），完整 `file_name` 与 `doc_id|block_id` 放在 `title` tooltip 中，点击依然调用 `GET /api/v1/evidence/{block_id}` 打开证据抽屉。
  3. **纯 DOM 安全轻 Markdown 渲染（零 `innerHTML`）**：
     - 在 `ui.py` 中用纯 DOM API（`document.createElement("strong")`、`<ul>`/`<li>`、`textContent`）解析极简 Markdown 子集：
       - `**加粗文本**` → `<strong>`（同时支持内部嵌套或同行引用胶囊）
       - 以 `- ` 或 `• ` 开头的连续行 → `<ul><li>...</li></ul>`
     - 保持测试断言：`innerHTML` 字符串在 `ui.py` 中出现次数仍为 **0**，严格防 XSS。
  4. **消除 `/favicon.ico` 404 日志**：
     - 在 `ui.py` 的 `<head>` 中加入一行内联 `data:image/svg+xml` `<link rel="icon">`（纯离线，不引入任何 `http://`/`https://` 外部链接）。
  5. **开放单次核验开关（联动 OPT-5.1）**：
     - `AnswerRequest` 新增 `verify_answer: bool | None = None`（`None` 时沿用服务默认设置）；Web 高级选项栏新增“二阶段忠实度核验（关闭更快）”复选框。
- **验收**：
  - `GET /` 无外部 URL、无 `innerHTML`、无 `/favicon.ico` 404；
  - 页面正确将 `**...**` 渲染为粗体、引用胶囊显示论文短名、点击证据抽屉正常。

---

### Track 4（OPT-5.4，可选第二阶段）：Web 阶段进度与 SSE 流式输出

- **适用时机**：完成 OPT-5.1 ~ 5.3 后，若仍希望将**首字体感延迟（TTFT）压到 `< 2 秒`**。
- **设计要点**：
  - 新增 `POST /api/v1/answer/stream`（`text/event-stream`，不影响现有 9 个同步 REST 接口与 OpenAPI 兼容性），依次推送 `stage` 事件（`routing` → `retrieving` → `reranking` → `synthesizing` → `verifying`）及最终 `result`（或 `DashScopeClient` 流式增量 token）。
  - Web 前端优先展示阶段进度条，失败时自动降级回 `POST /api/v1/answer`。

---

## 4. 下次开工速查命令（PowerShell）

### 4.1 必带环境变量与硬不变量

```powershell
# Windows 本机与 Docker 共存时防 OpenBLAS 虚存崩溃（-1073741523）
$env:OPENBLAS_NUM_THREADS='1'
$env:OMP_NUM_THREADS='1'
$env:MKL_NUM_THREADS='1'
```

- **绝对红线**：不修改 `sql/001_init_schema.sql`、不修改 `data/eval/*`、不写默认 `polymer_kb` 库、`GET /healthz` 保持零 IO、`GET /` 保持 `include_in_schema=False`、FastMCP 保持 4 个工具、不新增第三方依赖。
- **Grok 调用要点**：始终用 `--reasoning-effort medium`（避免 `high/xhigh` 读文件死循环），按上文文件隔离矩阵并发拉起 3 条 Track。

### 4.2 改完后的标准回归与真库验收流程

```powershell
# 1. 代码风格与冻结 v1 基线核对
.\.venv\Scripts\python.exe -m ruff check src tests eval
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --check

# 2. 全量单元测试（基线 544 passed）
.\.venv\Scripts\python.exe -m pytest -q

# 3. 100 篇 stress100 忠实度与提速复测（对比基线 Faithfulness 11/12、Citations 100%、Abstention 6/6）
.\.venv\Scripts\python.exe -m eval.stress100 --eval-only

# 4. 启动 Web 问答台手动抽检（阻燃改性宽泛题 + 耗时 + Markdown 渲染 + 论文名胶囊）
.\.venv\Scripts\polymer-kb.exe serve --profile stress100 --direct --port 8010
```

---

## 5. 中长期演进方向索引（Wave 6+）

- **第四类核心数据源——课题全量实验数据接入与实验方案辅助决策（Mode D）**：详见独立规划文档 [PROJECT_EXPERIMENT_DATA_PLAN.md](./PROJECT_EXPERIMENT_DATA_PLAN.md)（解决外部文献“幸存者偏差”问题，沉淀配方/工艺/表征/失败归因谱系，用历史试错记录指导下一轮实验方案）。
