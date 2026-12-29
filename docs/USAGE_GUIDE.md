# FastAPI 与 FastMCP 超详细实战使用手册

> **文档导航（按需跳转）**
>
> - 📘 **半专业完整技术手册**：[`../README.md`](../README.md)
> - 📗 **零基础大白话完整版**：[`README_PLAIN.md`](README_PLAIN.md)
> - 🚀 **FastAPI & FastMCP 超详细实战使用手册（当前文档）**：[`USAGE_GUIDE.md`](USAGE_GUIDE.md)
> - 🌐 **统一公共入口交付与接入指南（单端口 Web + REST + `/mcp` + 鉴权/部署）**：[`GATEWAY_GUIDE.md`](GATEWAY_GUIDE.md)
> - 🛡️ **企业级运维、灾备与合规交付手册（Runbook）**：[`ENTERPRISE_OPS_AND_COMPLIANCE_RUNBOOK.md`](./ENTERPRISE_OPS_AND_COMPLIANCE_RUNBOOK.md)

## 目录

- [第 1 章：文档定位、FastAPI vs FastMCP 一眼看懂](#第-1-章文档定位fastapi-vs-fastmcp-一眼看懂)
  - [1.1 公开 15 核心路径、完整 37 路由 ↔ 四个 MCP 工具](#11-公开-15-核心路径完整-37-路由--四个-mcp-工具)
  - [1.2 为什么 /api/v1/query 只放在 HTTP 里](#12-为什么-apiv1query-只放在-http-里)
- [第 2 章：服务怎么启动、地址在哪儿、怎么接入](#第-2-章服务怎么启动地址在哪儿怎么接入)
  - [2.1 启动前 3 步检查](#21-启动前-3-步检查)
  - [2.2 FastAPI 启动命令与全部地址](#22-fastapi-启动命令与全部地址)
  - [2.3 Swagger /docs 五步（别看错区域）](#23-swagger-docs-五步别看错区域)
  - [2.4 FastMCP 的两种传输方式（stdio 子进程与 Streamable HTTP `/mcp` URL）](#24-fastmcp-的两种传输方式stdio-子进程与-streamable-http-mcp-url)
  - [2.5 宿主配置（Cursor / Claude Desktop / Windsurf / Cline 通用）](#25-宿主配置cursor--claude-desktop--windsurf--cline-通用)
  - [2.6 不打开 IDE，用 Python 直接验证](#26-不打开-ide用-python-直接验证)
- [第 3 章：FastAPI 核心接口与完整业务路由全览](#第-3-章fastapi-核心接口与完整业务路由全览)
  - [3.1 GET /healthz](#31-get-healthz)
  - [3.2 GET /readyz](#32-get-readyz)
  - [3.3 GET /api/v1/entities/resolve](#33-get-apiv1entitiesresolve)
  - [3.4 POST /api/v1/query/properties](#34-post-apiv1queryproperties)
  - [3.5 POST /api/v1/query](#35-post-apiv1query)
  - [3.6 POST /api/v1/answer](#36-post-apiv1answer)
  - [3.7 POST /api/v1/search/literature](#37-post-apiv1searchliterature)
  - [3.8 GET /api/v1/evidence/{block_id}](#38-get-apiv1evidenceblock_id)
  - [3.9 GET /api/v1/documents/{doc_id}/revisions](#39-get-apiv1documentsdoc_idrevisions)
- [第 4 章：FastMCP 全部 4 个工具](#第-4-章fastmcp-全部-4-个工具)
  - [4.1 resolve_material_entity](#41-resolve_material_entity)
  - [4.2 query_structured_properties](#42-query_structured_properties)
  - [4.3 search_literature_evidence](#43-search_literature_evidence)
  - [4.4 get_evidence_source](#44-get_evidence_source)
  - [4.5 端到端四步剧本](#45-端到端四步剧本)
- [第 5 章：返回结果速读宝典](#第-5-章返回结果速读宝典)
- [第 6 章：HTTP 状态码与联调排错](#第-6-章http-状态码与联调排错)
  - [6.1 真实 422](#61-真实-422)
  - [6.2 真实 404](#62-真实-404)
  - [6.3 500 与环境](#63-500-与环境)

本文只讲怎么把 `polymer-kb` 调起来、每个接口收什么、返回的每一个键是什么意思。架构、138 个字段字典和切块推演在 [`../README.md`](../README.md)。名词白话解释在 [`README_PLAIN.md`](README_PLAIN.md)。

下面的 JSON，除另行标明「源码形状、不是本次 HTTP 抓包」的框以外，均来自本机 `http://127.0.0.1:8000` 的真实响应。纯 PostgreSQL 的接口（健康检查、牌号消歧、硬门控、原文溯源、版次）只读数据库。Mode B、Mode C 与文献检索的示例问句使用冻结测试集 `test-mech-004-adp-surfactant`，指向同一篇环氧论文。PA66 筛选题与 PTFE 库外题按原句收录。

业务拒答（`abstained: true`）的 HTTP 状态码仍是 **200**。只有资源不存在或 `scope_tag` 对不上才是 **404**，请求体本身不合法才是 **422**。`GET /readyz` 在 PG 或向量索引未就绪时返回 **503**，正文仍是 `ReadinessResponse`。

---

## 第 1 章：文档定位、FastAPI vs FastMCP 一眼看懂

> **统一公共入口（Unified Knowledge Gateway）更新说明**：当前推荐通过 `polymer-kb serve --profile v1 --host 127.0.0.1 --port 8000` 启动单端口统一网关，在同一端口同时提供现代 Web 门户（`/`、`/explorer`、`/catalog`、`/integrations`；缺失 `web/dist` 时自动回退内联控制台）、REST API（`/api/v1/*`，含 `/api/v1/catalog/*`）、Streamable HTTP MCP（`/mcp`，严格保留 4 个原子工具）以及可选的 OpenAI 兼容端点（`/v1/*`，默认关闭，需 `--enable-openai-compat` 或 `GATEWAY_ENABLE_OPENAI_COMPAT=true` 开启）。认证、作用域隔离、容器编排与反向代理配置详见 [`GATEWAY_GUIDE.md`](./GATEWAY_GUIDE.md)。

`polymer-kb` 对外只有两套调用方式，底层是同一个 `PolymerKBService`（`src/polymer_kb/api/service.py`）。路由函数和 MCP 工具都不写 SQL。

| | FastAPI REST | FastMCP |
| :--- | :--- | :--- |
| 适合谁 | 浏览器调试、前后端业务系统、脚本批处理 | Cursor、Claude Desktop、Windsurf、Cline 以及任何 MCP 宿主里的 Agent |
| 传输 | HTTP JSON / SSE | **stdio 或 Streamable HTTP (`/mcp`)**：既支持宿主拉起本地子进程，也支持通过统一网关 `polymer-kb serve` 暴露 `http://127.0.0.1:8000/mcp` |
| 有没有 URL | 有，默认 `http://127.0.0.1:8000` | **有**：`polymer-kb serve` 默认挂载 `http://127.0.0.1:8000/mcp`（也可 `polymer-kb mcp --transport http` 独立监听 `:8001/mcp`）；`stdio` 模式无端口 |
| 入口代码 | `polymer_kb.api.app:app` | `polymer-kb mcp` / `python -m polymer_kb.mcp.server`（统一网关复用 `create_mcp_http_app()`） |
| 智能路由 | 有，`POST /api/v1/query` | **不暴露。** Agent 自己决定先消歧、再查数、再打开原文、再查文献 |

> **V2 实测模型基线**（对齐 `docs/EVAL_V2_PRODUCTION_REPORT.md` 与 `src/polymer_kb/config.py`）：
> - **Embedding**：V2 实测基线 `qwen3.7-text-embedding`（`config.py` 默认占位为 `text-embedding-v3`，可通过 `EMBEDDING_MODEL` 切换）
> - **Rerank**：`qwen3.7-text-rerank`
> - **改写 / 异构核验**：`deepseek-v4.1-flash`（`REWRITE_MODEL` 默认；核验可通过 `VERIFIER_MODEL` / `VERIFIER_BASE_URL` / `VERIFIER_API_KEY` 配置异构端点）
> - **答案合成**：`qwen-plus`（`ANSWER_MODEL` 默认）

### 1.1 公开 15 核心路径、完整 37 路由 ↔ 四个 MCP 工具

`polymer-kb` 的 OpenAPI 契约采用**双层披露设计**：
- **公开核心 `/openapi.json`**：**严格锁定 15 条核心路径**（下方 #1–#9 含原有 9 条 + 3 条课题 Mode D + 3 条只读目录发现 `/api/v1/catalog/*`）。
- **完整业务 `/openapi-full.json`（Wave 15-B / Wave 19 完整契约）**：默认 **37 路径（39 操作）**，启用可选 OpenAI 兼容层 `/v1/*` 后再增 2 路径，包含工作台导入/克隆/PATCH/审核（含批量审核 `POST /api/v1/review-queue/batch-decide`）、在线 PDF 上传、PDF 单页渲染、反馈、SSE 流式、指标 `/metrics`、登录态自检 `GET /api/v1/auth/me`、浏览器 OIDC PKCE 非敏感配置发现 `GET /api/v1/auth/oidc-config` 与课题/文档生命周期（`POST/PATCH /api/v1/projects`、`DELETE /api/v1/documents/{doc_id}`）。

| # | FastAPI | 走哪里 | 会不会调百炼 | 对应 MCP 工具 |
| :--- | :--- | :--- | :--- | :--- |
| 1 | `GET /healthz` | 不连 PostgreSQL，也不连 Milvus | 否 | 无。宿主自己看子进程或探针 |
| 2 | `GET /readyz` | 实查 PG 的 4 项计数，并探测向量索引 | 否 | 无。就绪状态留给编排系统 |
| 3 | `GET /api/v1/entities/resolve` | 只读 `material_grades` / `entity_aliases` / `entity_relations` | 否 | `resolve_material_entity` |
| 4 | `POST /api/v1/query/properties` | 只读 PostgreSQL 硬门控。顶层 8 个字段（含 `grades`）；当 `grade`/`grades` 非空时允许 `predicates=[]` 直接查询该牌号全量已收录物性 | 否 | `query_structured_properties`（7 个参数，不含 `grades`） |
| 5 | `POST /api/v1/query` | 先路由。Mode A 走门控，Mode B 走 Milvus，Mode C 两边都走。返回结构化 JSON，不合成自然语言 | 要检索时调 `qwen3.7-text-embedding` 和（默认）`qwen3.7-text-rerank`。Mode A 问句只点到 34 族以外的树脂时，在 `llm_parser` 与向量检索之前返回 `unsupported_polymer_family`（0 次百炼）。其余确定性解析失败才交给 `deepseek-v4.1-flash` 改写 / `llm_parser`；仍不合法则 `structured_parse_failed`，**不**回落 Mode B | **故意不提供。** 见下文 |
| 6 | `POST /api/v1/answer` | 同一次路由之后渲染或合成回答 | Mode A 为 0 次聊天模型（合成与核查都不跑）。Mode B/C 默认先由 `qwen-plus` 合成，再执行核验（可配 `VERIFIER_MODEL=deepseek-v4.1-flash` 做异构二阶段核验），均按内容哈希走本地磁盘缓存 | **故意不提供。** 4 个原子工具仍返回 JSON 证据 |
| 7 | `POST /api/v1/search/literature` | 路由关掉，固定 Mode B 混合检索 | 嵌入 + 默认精排 | `search_literature_evidence`（无 `experiment_id`） |
| 8 | `GET /api/v1/evidence/{block_id}` | 只读 PostgreSQL 原文块 | 否 | `get_evidence_source` |
| 9 | `GET /api/v1/documents/{doc_id}/revisions` | 只读版次与计数 | 否 | 无。版次审计留给业务系统，不塞进 Agent 工具列表 |
| 10–12 | `GET /api/v1/projects`、`GET /api/v1/projects/{project_code}/snapshot`、`POST /api/v1/projects/{project_code}/advise` | 课题 Mode D 列表、快照与双源建议（严格 `project:<code>` 作用域隔离） | `advise` 按需调检索与合成 | 无 |
| 13–15 | `GET /api/v1/catalog/overview`、`GET /api/v1/catalog/documents`、`GET /api/v1/catalog/grades` | 只读目录发现（支持按 34 族、厂商、关键字与作用域分页） | 否 | 无 |

#### 完整业务路由补充清单（`/openapi-full.json` 汇总的 37 路由）

| 分组 | 方法与路径 | 说明 |
| :--- | :--- | :--- |
| **运维与契约** | `GET /metrics`、`GET /openapi-full.json`（Wave 15-B） | Prometheus 0.0.4 指标（admin / `X-Metrics-Token`）与全量路由契约 |
| **身份自检与 SSO 发现（Wave 15-B / Wave 19）** | `GET /api/v1/auth/me`、`GET /api/v1/auth/oidc-config` | 返回当前调用方 `caller_id`、`role`、`allowed_scopes` 与鉴权方式（API Key / OIDC）；`GET /api/v1/auth/oidc-config`（免鉴权只读 GET）仅返回浏览器 OIDC Authorization Code + PKCE（`S256`）公开端点与 `client_id`，不含任何密钥且校验 https/本地回环地址（不合法时 fail-closed 返回 `enabled: false`） |
| **SSE 流式** | `POST /api/v1/answer/stream`、`POST /api/v1/projects/{project_code}/advise/stream` | 实时阶段进度与逐 token 流式推送（反代须禁缓冲） |
| **门户扩展（`portal_extras.py`）** | `GET /api/v1/evidence/{block_id}/page-image`、`POST /api/v1/feedback`、`GET /api/v1/feedback` | PDF 单页渲染溯源图像与用户反馈提交/查询 |
| **在线 PDF 上传（`document_upload.py`）** | `POST /api/v1/documents/upload`（上限 `30 MiB`）、`GET /api/v1/documents/jobs`、`GET /api/v1/documents/jobs/{job_id}` | 异步上传、队列状态与任务追踪 |
| **工作台与审核（`workflows.py` / `wave6d.py`）** | `GET /api/v1/projects/template.xlsx`、`POST /api/v1/projects/import`（上限 `10 MiB`）、`GET /api/v1/review/queue`、`POST /api/v1/review/{review_id}/decision`、`POST /api/v1/review-queue/batch-decide`、`GET /api/v1/projects/{project_code}/doe`、`POST /api/v1/projects/{project_code}/runs/clone`、`PATCH /api/v1/projects/{project_code}/runs/{run_code}`、`POST /api/v1/projects/{project_code}/report-drafts/extract`（上限 `10 MiB`）、`POST /api/v1/projects/{project_code}/report-drafts/{review_id}/confirm` | 课题模板下载、Excel 导入、人工审核队列与单条/批量审批（27 码高风险 `reason_code` 均禁用单条裸 `approve` 与批量 `approve`，含 `notched_impact_mismatch`、`reverse_notched_impact_mismatch` 与 `no_break_qualitative`）、DoE、克隆配方、PATCH 实验结果、周报草稿提取与确认 |
| **生命周期管理（Wave 15-B）** | `POST /api/v1/projects`、`PATCH /api/v1/projects/{project_code}`、`DELETE /api/v1/documents/{doc_id}` | 课题创建/更新与文档软删除下架（受冻结 `v1` 写保护守卫约束） |
| **可选 OpenAI 兼容** | `GET /v1/models`、`POST /v1/chat/completions` | 默认关闭，需 `--enable-openai-compat` 或 `GATEWAY_ENABLE_OPENAI_COMPAT=true` |
| **Streamable HTTP MCP** | `POST/GET /mcp` | 严格 4 个原子工具（与 `stdio` 同源） |

### 1.2 为什么 `/api/v1/query` 只放在 HTTP 里

`POST /api/v1/query` 会自己判断 Mode A / B / C。对人在 Swagger 里试一句话很方便。Agent 如果只拿到这一个「聪明入口」，很容易把文献段落里的数字当成已经审核过的物性。

MCP 因此只暴露 4 个原子工具，类型和 HTTP 的请求体是同一套 Pydantic 模型：

1. `resolve_material_entity`：先确认牌号到底是谁。
2. `query_structured_properties`：只信 PostgreSQL 放行视图里的数字。
3. `get_evidence_source`：打开单元格或段落，核对原文。
4. `search_literature_evidence`：单独拿机理论文，并且每个命中都带着 `evidence_role` 和 `can_promote_numbers_as_verified_fact`。

`POST /api/v1/answer` 也只放在 HTTP 里。它复用同一次路由：Mode A 把已放行数字渲染成确定性文本，不调用聊天模型；Mode B/C 先用 `qwen-plus` 的 `answer-v3` 按证据写自然语言，默认再用 `answer-verify-v1` 逐句核查，两段都核对 `[doc_id|block_id|p.N]`。MCP 不增加第五个工具，避免把合成句当成新的审核事实。

两套入口调用的是 `PolymerKBService` 的同名方法，没有第二份 SQL。

---

## 第 2 章：服务怎么启动、地址在哪儿、怎么接入

### 2.1 启动前 3 步检查

在 `D:\codeSpace\BigModel\polymer-kb` 下：

1. **Docker 容器健康。** 本仓库的四个容器名是固定的。

```powershell
docker compose ps
```

期望四个容器都是 `Up (healthy)`：`polymer-kb-postgres`、`polymer-kb-etcd`、`polymer-kb-minio`、`polymer-kb-milvus`。Milvus 默认把容器端口 `19530` 映射到宿主机 `19530`。若宿主机 `19530` 已被占用，在 `.env` 里把 `MILVUS_PORT` 与 `MILVUS_URI` 改成同一个端口（例如 `19531`），再启动 API。只改其中一个时，进程能起来，文献检索会连不上向量库。

2. **`.env` 已从 `.env.example` 复制并填好密钥。** 模板除基础数据库/向量库/百炼/MinerU 20 个变量外，还包含 `GATEWAY_*` 统一网关治理配置（完整说明见 [`GATEWAY_GUIDE.md`](GATEWAY_GUIDE.md)）。只查已经入库的数据时，MinerU 密钥可以空着；一旦缓存未命中，百炼密钥必须有效。本文不抄任何真实密钥。

3. **必要时对账。** 入库并 `worker --drain` 之后，确认 PostgreSQL 与 Milvus 没有差集：

```powershell
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --check --json
```

期望 `total_diff = 0`。只读 HTTP 查询不要求先跑对账；对账是入库之后的检查。

### 2.2 FastAPI 启动命令与全部地址

默认只绑本机：

```powershell
cd D:\codeSpace\BigModel\polymer-kb
.\.venv\Scripts\uvicorn.exe polymer_kb.api.app:app --host 127.0.0.1 --port 8000
```

改端口（下面所有 URL 里的 `8000` 一起改）：

```powershell
.\.venv\Scripts\uvicorn.exe polymer_kb.api.app:app --host 127.0.0.1 --port 8080
```

给局域网其他机器调用（推荐统一使用 `polymer-kb serve --host 0.0.0.0 --port 8000 --auth-mode api_key` 触发内置 Fail-Closed 安全护栏；直接用 `uvicorn` 暴露 `0.0.0.0` 会跳过 CLI 绑定检查，务必先开启 `GATEWAY_AUTH_MODE=api_key`）：

```powershell
.\.venv\Scripts\uvicorn.exe polymer_kb.api.app:app --host 0.0.0.0 --port 8000
```

改了 Python 代码之后要热重载（文档任务不需要）：

```powershell
.\.venv\Scripts\uvicorn.exe polymer_kb.api.app:app --host 127.0.0.1 --port 8000 --reload
```

`create_app()` 的标题是 `polymer-kb`，版本是 `0.1.0`。导入应用**不会**连接数据库；第一次检索才会建 `HybridRetriever`。自建的 `PolymerKBService` 在 `lifespan` 结束时 `close()`；注入进来的服务不会被关掉。

| 地址 | 作用 |
| :--- | :--- |
| `http://127.0.0.1:8000` | 统一 Web 门户入口（已构建 `web/dist` 时托管 React+TS SPA，未构建时自动回退内置控制台） |
| `http://127.0.0.1:8000/docs` | Swagger UI |
| `http://127.0.0.1:8000/redoc` | ReDoc |
| `http://127.0.0.1:8000/openapi.json` | OpenAPI 3 机器可读契约 |
| `http://127.0.0.1:8000/healthz` | 存活探测。不连数据库 |
| `http://127.0.0.1:8000/readyz` | 就绪探测。实查 PG 与向量索引；降级时 HTTP 503 |

### 2.3 Swagger `/docs` 五步（别看错区域）

1. 打开 `http://127.0.0.1:8000/docs`。
2. 点开要测的端点，例如 `POST /api/v1/query`。
3. 点右侧 **Try it out**。
4. **清空**输入框，粘贴本文给的 JSON，再点蓝色 **Execute**。
5. 向上看 **Server response → Code → Response body**。那才是这次调用的真实 JSON。

页面最下方的 **Example Value / Schema** 会写满 `"string"` 和 `0`。那是静态模板，不是你的查询结果。

### 2.4 FastMCP 的两种传输方式（stdio 子进程与 Streamable HTTP `/mcp` URL）

`polymer-kb` 同时支持 **Streamable HTTP `/mcp` URL** 与本地 **`stdio` 子进程**两种接入方式，均复用同一份 `create_mcp_server()`（严格 4 个原子工具）：
1. **统一网关 Streamable HTTP（推荐远程/多客户端）**：`polymer-kb serve --host 127.0.0.1 --port 8000` 自动挂载 **`http://127.0.0.1:8000/mcp`**（可用 `--no-mcp` 关闭）；
2. **独立 HTTP MCP 服务**：`polymer-kb mcp --transport http --host 127.0.0.1 --port 8001 --path /mcp`；
3. **本地 `stdio` 子进程（单机 IDE，无需监听端口）**：`polymer-kb mcp --profile v1` 或 `python -m polymer_kb.mcp.server`。

鉴权、Cursor/Claude HTTP JSON 配置与 `StreamableHttpTransport` 示例见 [`GATEWAY_GUIDE.md`](./GATEWAY_GUIDE.md)。

本机实测的工具名恰好是这 4 个，顺序与源码注册顺序一致：

1. `resolve_material_entity`
2. `query_structured_properties`
3. `search_literature_evidence`
4. `get_evidence_source`

### 2.5 宿主配置（Cursor / Claude Desktop / Windsurf / Cline 通用）

把下面的对象放进对应配置文件的 `mcpServers`（或该客户端等价的服务器表）里。路径必须是本机绝对路径，反斜杠要写成 `\\`。

| 客户端 | 配置文件（常见位置） |
| :--- | :--- |
| Cursor | 项目 `.cursor/mcp.json`，或 Cursor Settings → MCP |
| Claude Desktop | `%APPDATA%\Claude\claude_desktop_config.json` |
| Windsurf | `~/.codeium/windsurf/mcp_config.json` |
| Cline | VS Code / Cursor 的 Cline MCP 设置，结构同样是 `mcpServers` |

```json
{
  "mcpServers": {"polymer-kb": {"command": "D:\\codeSpace\\BigModel\\polymer-kb\\.venv\\Scripts\\python.exe", "args": ["-m", "polymer_kb.mcp.server"], "cwd": "D:\\codeSpace\\BigModel\\polymer-kb"}}
}
```

改完配置后重载 MCP。宿主的工具列表里应出现上面 4 个名字。不要再填一个 URL。

### 2.6 不打开 IDE，用 Python 直接验证

下面这段在 PowerShell 里整段执行。它会拉起 stdio 子进程，打印 4 个工具名，并各调用一次。文献调用请保持示例中的问句、`top_k=3`、`polymer_family=EPOXY`、`doc_type=PAPER`。改问句或改 `top_k` 会重新计算嵌入和精排。

```powershell
@'
import asyncio, json, tempfile
from pathlib import Path
from fastmcp import Client
from fastmcp.client.transports import StdioTransport

PY = r"D:\codeSpace\BigModel\polymer-kb\.venv\Scripts\python.exe"
ROOT = r"D:\codeSpace\BigModel\polymer-kb"
MECH = "十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？"

def brief(result):
    data = result.structured_content
    text = json.dumps(data, ensure_ascii=False, default=str)
    print(text[:400].replace("\n", " "))
    print("is_error", result.is_error)

async def main():
    transport = StdioTransport(
        command=PY,
        args=["-m", "polymer_kb.mcp.server"],
        cwd=ROOT,
        keep_alive=False,
        log_file=Path(tempfile.gettempdir()) / "pkb_mcp_stderr.log",
    )
    async with Client(transport) as client:
        tools = await client.list_tools()
        print("TOOLS", [tool.name for tool in tools])
        print("--- resolve 70G33 ---")
        brief(await client.call_tool("resolve_material_entity", {"query": "70G33"}))
        print("--- gated tensile >= 190 dry PA66 ---")
        brief(await client.call_tool("query_structured_properties", {
            "polymer_family": "PA66",
            "predicates": [{
                "property_name_std": "tensile_strength",
                "comparator": "gte",
                "value_si": 190,
                "condition_state": "dry",
            }],
        }))
        print("--- evidence missing ---")
        brief(await client.call_tool("get_evidence_source", {"block_id": "does-not-exist"}))
        print("--- literature ---")
        brief(await client.call_tool("search_literature_evidence", {
            "query": MECH,
            "top_k": 3,
            "polymer_family": "EPOXY",
            "doc_type": "PAPER",
        }))

asyncio.run(main())
'@ | Set-Content -Encoding utf8 "$env:TEMP\pkb_mcp_doc_check.py"
.\.venv\Scripts\python.exe "$env:TEMP\pkb_mcp_doc_check.py"
```

期望看到：工具名正好是上面 4 个；`70G33` 的 `matches` 为 `[]`；门控调用 `is_error` 为 `false`；不存在的 `block_id` 返回 `found: false`，没有 HTTP 状态码。

PowerShell 里调用 HTTP 时，中文 JSON 要用 UTF-8 字节，不要把普通字符串直接交给 `-Body`（Windows PowerShell 5.1 会按系统代码页编码）。下文每个示例都写成字节。`curl` 在 PowerShell 里常常是 `Invoke-WebRequest` 的别名，请写 **`curl.exe`**。

---

## 第 3 章：FastAPI 核心接口与完整业务路由全览

> 以下 3.1–3.9 保留原有 9 个高频核心端点的逐字段抓包说明；其余公开目录、课题 Mode D、工作台、上传、反馈、身份自检与生命周期路由清单见 §1.1 汇总表及 [`GATEWAY_GUIDE.md`](./GATEWAY_GUIDE.md)。

### 3.1 `GET /healthz`

**用途。** 进程还在不在。不打开 PostgreSQL，不打开 Milvus，不调百炼。编排系统的存活探针用它；它不能证明数据库健康。

**方法与路径。** `GET /healthz`。无 Path、Query、Body。

**请求样例。**

```powershell
Invoke-RestMethod -Uri http://127.0.0.1:8000/healthz
```

```powershell
curl.exe -s http://127.0.0.1:8000/healthz
```

**真实响应（HTTP 200）。**

```json
{"status": "ok", "service": "polymer-kb"}
```

| 字段 | 类型 | 含义 |
| :--- | :--- | :--- |
| `status` | 字符串，恒为 `"ok"` | 进程能处理请求 |
| `service` | 字符串，恒为 `"polymer-kb"` | 服务名，与 FastAPI `title` 一致 |

**怎么判断是不是我想要的。**

- HTTP 200，且两个键就是 `ok` / `polymer-kb`。
- 这个结果**不能**说明牌号查询或文献检索可用。数据库挂了，`/healthz` 仍然是 200。

### 3.2 `GET /readyz`

**用途。** 就绪探针。`/healthz` 只回答进程还在不在，不打开 PostgreSQL，也不打开 Milvus。`/readyz` 会真正查一次：PG 能否执行 4 条计数，以及当前向量后端是否可用。`create_app()` 自建的服务在进程退出时由 `lifespan` 调用 `close()`；调用方注入的服务不会被关掉。导入应用本身仍然不连库。第一次检索才会创建 `HybridRetriever`。本接口单独开连接、单独探测索引，不会因此把检索器建出来。

**方法与路径。** `GET /readyz`。无 Path、Query、Body。

**请求样例。**

```powershell
Invoke-RestMethod -Uri http://127.0.0.1:8000/readyz
```

```powershell
curl.exe -s -D - http://127.0.0.1:8000/readyz
```

**真实响应（HTTP 200，`status` 为 `"ready"`）。**

```json
{"status": "ready", "postgres_ok": true, "index_ok": true, "retrieval_backend": "milvus", "documents_ready": 12, "active_blocks": 1055, "searchable_properties": 86, "outbox_pending": 1, "detail": null}
```

**源码异常路径（HTTP 503，`status` 为 `"degraded"`，不是本次抓包）。** `readiness()` 最外层捕获到异常时返回下面这个形状，同时 HTTP 状态码改成 503。部分失败（例如 PG 计数成功、索引探测失败）仍使用同一模型：已经数到的计数保留，`detail` 里是脱敏后的原因。

```json
{"status": "degraded", "postgres_ok": false, "index_ok": false, "retrieval_backend": "unknown", "documents_ready": 0, "active_blocks": 0, "searchable_properties": 0, "outbox_pending": 0, "detail": "Bearer [REDACTED]"}
```

上框的 `detail` 只演示脱敏后的样子。真实异常文本会被改写：`Bearer` 令牌、URL 里的 `user:password`，以及配置中的百炼密钥、MinerU 密钥、PG 密码，都换成 `[REDACTED]`。

| 字段 | 类型 | 含义 |
| :--- | :--- | :--- |
| `status` | `"ready"` 或 `"degraded"` | 两者同时成立才是 `ready`：`postgres_ok` 与 `index_ok`。否则 HTTP **503**，正文仍是这个模型 |
| `postgres_ok` | bool | 4 条计数 SQL 是否成功执行 |
| `index_ok` | bool | 向量索引是否可用。已有检索器时调用 `index_store.ensure_ready()`。后端是 `pg_local_fallback` 时不连 Milvus，直接为 `true`。后端是 `milvus` 且尚未建检索器时，只探测集合是否存在并 `load_collection`（超时 3 秒），不创建集合 |
| `retrieval_backend` | string | 配置里的后端名，例如 `milvus` 或 `pg_local_fallback`。最外层异常时为 `"unknown"` |
| `documents_ready` | int | `raw_documents.parse_status = ready_for_index` 的行数 |
| `active_blocks` | int | `parsed_blocks.is_active_parse` 为真的行数 |
| `searchable_properties` | int | 视图 `v_searchable_properties` 的行数 |
| `outbox_pending` | int | `milvus_sync_outbox.status = pending` 的条数，也就是还没同步进向量库的发件箱事件。完全同步时期望为 `0` |
| `detail` | string 或 null | 成功时为 `null`。失败原因经过上面的脱敏 |

**怎么判断是不是我想要的。**

- HTTP 200 且 `status` 为 `"ready"`，`postgres_ok` 与 `index_ok` 都是 `true`。
- `documents_ready`、`active_blocks`、`searchable_properties` 与库里的就绪文档、活跃块、放行物性对得上。上面这次分别是 12、1055、86。
- `outbox_pending` 是待同步条数。上面这次是 `1`。它变成 `0` 表示发件箱里没有 `pending` 行。这个字段不是查询接口的错误码。
- HTTP 503 且 `status` 为 `"degraded"` 时，先看 `postgres_ok` / `index_ok` 哪一个是 `false`。不要用 `/healthz` 的 `ok` 判断数据库。
- `detail` 里不应再出现完整令牌或 URL 密码。

### 3.3 `GET /api/v1/entities/resolve`

**用途。** 把用户打出来的牌号表面变成 `grade_id`。只查 PostgreSQL，不调百炼，不查 Milvus。匹配顺序固定为：

1. `exact_canonical`：清洗并忽略大小写后，与 `canonical_grade` 全等。
2. `approved_alias`：与某条 `entity_aliases.approved = true` 的别名全等。`matched_text` 是别名原文。
3. `exact_token`：两边 `extract_exact_tokens` 得到的词元**集合相等**。纯字母商标（如 `Zytel`）不是精确词元；带数字的型号（如 `70G33L`）才是。所以问 `70G33L` 能命中 `Zytel 70G33L`，问 `70G33` 不能——少一个字母就是另一个词元，禁止前缀误命中。

本机 `entity_aliases` 与 `entity_relations` 当前都是 **0 行**，因此采不到 `approved_alias` 的真实命中，命中的 `relations` 也都是 `[]`。别名一旦被批准，响应形状仍是下面的 `MaterialEntityMatch`，只是 `match_kind` 变成 `approved_alias`。

**方法与路径。** `GET /api/v1/entities/resolve`

| 位置 | 名字 | 类型 | 必填 | 默认 | 约束 | 含义 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Query | `query` | string | 必填 | 无 | 空字符串会 200 且 `matches: []` | 用户输入的牌号表面 |
| Query | `polymer_family` | string 或省略 | 可选 | 不筛选 | 与库存值大小写不敏感比较。库内标准代码见下方 **34 族**清单；别的代码得到空列表，不是 422 | 只在这个材料家族里找 |
| Query | `manufacturer` | string 或省略 | 可选 | 不筛选 | 去掉首尾空白后大小写不敏感 | 只在这个厂商里找 |
| Query | `limit` | integer | 可选 | `10` | `1` 到 `100`，越界 **422** | 返回前 N 条。排序是匹配种类优先，然后 `canonical_grade`、`grade_id` |

`limit` 的上下界由 FastAPI `Query(ge=1, le=100)` 执行。MCP 同名参数在 schema 里没有这道上下界，服务层只拒绝非正整数。

本体 `POLYMER_FAMILIES`（`src/polymer_kb/domain/families.py`）当前共支持 **34 族**：`ABS`、`EPOXY`、`LCP`、`MULTI`、`PA10T`、`PA11`、`PA12`、`PA46`、`PA6`、`PA612`、`PA66`、`PA9T`、`PBAT`、`PBT`、`PC`、`PDMS`、`PE`、`PEEK`、`PEI`、`PES`、`PET`、`PI`、`PLA`、`PMMA`、`POM`、`PP`、`PPA`、`PPS`、`PPSU`、`PSU`、`PTFE`、`PU`、`PVDF`、`TPU`。`MULTI` 收共混、跨家族，以及入库时未能归入具名树脂的文档。这 34 个代码同样用于 §3.4、§3.5、§3.7 和带 `polymer_family` 的 MCP 工具。接口不做枚举校验，比较忽略大小写。

`PAPER` 里的泛称样品编号和裸基体简称（如 `S1`、`E2`、`EP`、`Neat EP`、`PEEK`）以 `{标签} [{doc_id}]` 单独建档，避免跨论文撞号。查某一篇里的这类试样时，把该标准名交给本接口，取回 `canonical_grade` 与 `grade_id`。只传裸标签 `S1` 对不上，因为精确词元还含文档 id 片段。商业牌号（如 `Zytel 70G33L`）和唯一配方（如 `EP/10TEOPP`）不按文档改名，TDS 也不改。

**样例 A：标准名，`exact_canonical`。**

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/entities/resolve?query=Zytel%2070G33L"
```

```powershell
curl.exe -s -G "http://127.0.0.1:8000/api/v1/entities/resolve" --data-urlencode "query=Zytel 70G33L"
```

```json
{
  "query": "Zytel 70G33L", "polymer_family": null, "manufacturer": null,
  "matches": [
    {
      "grade_id": "grade_e81715b8f1db", "canonical_grade": "Zytel 70G33L", "polymer_family": "PA66",
      "manufacturer": "Celanese-Bench", "base_grade_code": null, "color_variant_code": null,
      "match_kind": "exact_canonical", "matched_text": "Zytel 70G33L", "relations": []
    }
  ]
}
```

**样例 B：只有型号词元，`exact_token`。** `Zytel` 没有数字，不进入词元集合，所以 `{70G33L}` 与标准名的词元集合相等。

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/entities/resolve?query=70G33L"
```

```json
{
  "query": "70G33L", "polymer_family": null, "manufacturer": null,
  "matches": [
    {
      "grade_id": "grade_e81715b8f1db", "canonical_grade": "Zytel 70G33L", "polymer_family": "PA66",
      "manufacturer": "Celanese-Bench", "base_grade_code": null, "color_variant_code": null,
      "match_kind": "exact_token", "matched_text": "70G33L", "relations": []
    }
  ]
}
```

词元顺序无关。`70G33L Zytel` 同样是 `exact_token`，`matched_text` 为去掉多余空白后的原文 `70G33L Zytel`：

```json
{
  "query": "70G33L Zytel", "polymer_family": null, "manufacturer": null,
  "matches": [
    {
      "grade_id": "grade_e81715b8f1db", "canonical_grade": "Zytel 70G33L", "polymer_family": "PA66",
      "manufacturer": "Celanese-Bench", "base_grade_code": null, "color_variant_code": null,
      "match_kind": "exact_token", "matched_text": "70G33L Zytel", "relations": []
    }
  ]
}
```

**样例 C：前缀 `70G33` 必须为空。** 这是防吞并的回归样例。

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/entities/resolve?query=70G33"
```

```powershell
curl.exe -s -G "http://127.0.0.1:8000/api/v1/entities/resolve" --data-urlencode "query=70G33"
```

```json
{"query": "70G33", "polymer_family": null, "manufacturer": null, "matches": []}
```

**样例 D：加上家族和厂商。** 键会回显你传入的过滤值。厂商必须与库里的字符串一致，本机是 `Celanese-Bench`，不是文档里入库命令用的 `"Celanese"`。

```json
{
  "query": "Zytel 70G33L", "polymer_family": "PA66", "manufacturer": "Celanese-Bench",
  "matches": [
    {
      "grade_id": "grade_e81715b8f1db", "canonical_grade": "Zytel 70G33L", "polymer_family": "PA66",
      "manufacturer": "Celanese-Bench", "base_grade_code": null, "color_variant_code": null,
      "match_kind": "exact_canonical", "matched_text": "Zytel 70G33L", "relations": []
    }
  ]
}
```

**返回字段。**

| 字段 | 含义 |
| :--- | :--- |
| `query` | 原样回显，不做清洗 |
| `polymer_family` / `manufacturer` | 回显过滤条件；没传就是 `null`，不是 `""` |
| `matches` | 命中列表，强者在前。没有命中就是 `[]`，仍然 HTTP 200 |
| `matches[].grade_id` | 牌号主键，例如 `grade_e81715b8f1db` |
| `matches[].canonical_grade` | 标准牌号 |
| `matches[].polymer_family` | 材料家族。34 个标准代码见本节清单，如 `PA66` |
| `matches[].manufacturer` | 厂商；库里为空则 `null` |
| `matches[].base_grade_code` | 基体牌号代码；本机这条为 `null` |
| `matches[].color_variant_code` | 颜色/后缀变体；未登记则为 `null`。未批准的 `NC010` 不会并进母牌号 |
| `matches[].match_kind` | `exact_canonical`、`approved_alias`、`exact_token` 三者之一 |
| `matches[].matched_text` | 实际对上的表面：标准名、别名原文，或查询词元原文 |
| `matches[].relations` | 牵涉该 `grade_id` 的 `entity_relations`。本机为空数组 |
| `relations[].relation_id` | 关系行整数主键 |
| `relations[].source_grade_id` / `target_grade_id` | 关系两端 |
| `relations[].relation_type` | 关系类型原文 |
| `relations[].doc_id` | 关系来自哪份文档；可空 |
| `relations[].metadata_json` | 附加 JSON 对象，默认 `{}` |
| `relations[].source_canonical_grade` / `target_canonical_grade` | 两端的标准名，方便阅读 |

**怎么判断是不是我想要的。**

- 问完整标准名，`match_kind` 必须是 `exact_canonical`，且只有一条。
- 问 `70G33L` 可以是 `exact_token`；问 `70G33` 必须是 `matches: []`。若 `70G33` 返回了 `70G33L`，就是前缀误命中，不能用。
- `relations: []` 在当前库是正常的，不代表接口坏了。
- 过滤厂商时如果用了 `"Celanese"` 而库里是 `Celanese-Bench`，会得到空列表。先不带厂商查一次，抄 `manufacturer` 的真实值。

### 3.4 `POST /api/v1/query/properties`

**用途。** 把一份 `MultiPropertyFilterQuery` 原样送进 PostgreSQL 硬门控。不走自然语言解析，不走 Milvus，不调百炼。多个谓词是 **AND**。默认只在同一 `(grade_id, doc_id)` 上取交集。数字只来自视图 `v_searchable_properties`（已放行、可检索的行）。`pending_review` 的 `±` 行进不了这个接口。

**方法与路径。** `POST /api/v1/query/properties`。Body 是 JSON。无 Path / Query。

#### `MultiPropertyFilterQuery` 的 8 个顶层字段

| 字段 | 类型 | 必填 | 默认 | 约束 | 含义 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `predicates` | `PropertyPredicate[]` | 条件必填 | `[]` | **当 `grade`/`grades` 非空时允许 `predicates=[]` 直接查询该牌号全量已收录物性**；否则至少 1 条 | 要同时满足的物性条件 |
| `grade` | string 或 null | 可选 | `null` | 无枚举 | 限定一个标准牌号。与 `grades` 合并时排在前面 |
| `grades` | `list[str]` 或 null | 可选 | `null` | 去空白、去空串、列表内按原文字符串去重 | 多牌号并行对比。SQL 再按 casefold 与 `grade` 去重 |
| `polymer_family` | string 或 null | 可选 | `null` | 34 个标准代码，见 §3.3。大小写不敏感；库外代码得到空交集，不是 422 | 限定材料家族 |
| `manufacturer` | string 或 null | 可选 | `null` | 无枚举 | 限定厂商 |
| `allow_cross_doc_join` | bool | 可选 | `false` |  | `false`：不同物性必须来自同一份文档。`true`：允许跨文档拼 |
| `caller_scope_filter` | string | 可选 | `"public"` | 这是过滤值，不是登录鉴权 | 只看这个 `scope_tag` |
| `min_trust_level` | string 或 null | 可选 | `null` | `model_extracted` 或 `expert_verified` | `null` 不过滤。设了就只留不低于该可信等级的行 |

`grades` 与 `grade` 可以一起用。校验器只处理列表本身：去掉两端空白、丢掉空串、按原文字符串去重（先出现的保留），结果为空则写成 `null`。SQL 另做一次合并：先放 `grade`，再放 `grades`，按 casefold 去重，保留第一次出现的表面写法。匹配仍是 `grade_id`、忽略大小写的 `canonical_grade`，或已审批别名。论文泛称试样要写 §3.3 里的 `{标签} [{doc_id}]`，不要写裸的 `S1` 或 `EP`。`Zytel 70G33L` 与 `EP/10TEOPP` 仍用原名。

**多牌号对比（真实 HTTP，只读 PostgreSQL，0 次嵌入）。** 门槛用 `gte 180`，这样 185 MPa 的 `Ultramid A3WG6` 与 195 MPa 的 `Zytel 70G33L` 都会留下。返回顺序不是请求里的书写顺序。完整行的键与本节后面的 `GatedPropertyFact` 相同，下面只留对比需要的列。实测 `abstained` 为 `false`，2 行、2 个桶。

```json
{"polymer_family": "PA66", "grades": ["Zytel 70G33L", "Ultramid A3WG6"], "predicates": [{"property_name_std": "tensile_strength", "comparator": "gte", "value_si": 180, "condition_state": "dry", "value_role": "typical"}]}
```

```json
{"abstained": false, "abstention_reason": null, "rows": [{"prop_id": "mp-9290eeff78894400a49f068d946f9682", "canonical_grade": "Ultramid A3WG6", "manufacturer": "BASF-Bench", "property_name_std": "tensile_strength", "raw_value_str": "185", "raw_unit": "MPa", "value_role": "typical", "predicate_idx": 0, "match_certainty": "strict_guaranteed", "condition_state": "dry", "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d"}, {"prop_id": "mp-4d8571d12bb643fa80884124cd17ce93", "canonical_grade": "Zytel 70G33L", "manufacturer": "Celanese-Bench", "property_name_std": "tensile_strength", "raw_value_str": "195", "raw_unit": "MPa", "value_role": "typical", "predicate_idx": 0, "match_certainty": "strict_guaranteed", "condition_state": "dry", "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b"}]}
```

#### `PropertyPredicate` 的 25 个字段（含 `condition_load_kg` 与 `condition_direction`）

| 字段 | 类型 | 必填 | 默认 | 约束 | 含义 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `property_name_std` | string | 必填 | 无 | 必须是下面 **33 个**标准物性名之一（由 26 项基础词表向前扩容至 33 项商业物性），否则 **422** | 标准物性名 |
| `comparator` | string 或 null | 可选 | `null` | `eq` `gt` `gte` `lt` `lte` `between` | 数值比较。枚举物性可以不填比较符，只填 `enum_value_std` |
| `value_si` | number 或 null | 视比较符 | `null` | `eq/gt/gte/lt/lte` 必填 | 单边界，单位已经是该物性的 SI |
| `value_si_min` | number 或 null | 视比较符 | `null` | `between` 必填，且 `<= value_si_max` | 区间下界 |
| `value_si_max` | number 或 null | 视比较符 | `null` | `between` 必填 | 区间上界 |
| `enum_value_std` | string 或 null | 可选 | `null` | UL94 只能是下面 6 个等级，`V0` 会收成 `V-0` | 枚举标准值 |
| `range_match_policy` | string | 可选 | `strict_guaranteed` | 另有 `overlap_candidate` | 决定 SQL 用严格包含还是区间重叠，并写入返回的 `match_certainty` |
| `allow_approximate` | bool | 可选 | `false` |  | `false` 时丢掉 `is_approximate = true` 的约数行 |
| `value_role` | string | 可选 | `typical_or_nominal` | 见下表 6 种 | `typical_or_nominal` 匹配 `typical` 与 `nominal`；`any` 不加角色条件 |
| `test_standard_family` | string 或 null | 可选 | `null` | 不填 = 不筛。与库存归一化值全等 | 如 `"ISO 527"`、`"ISO 75"`、`"ISO 179"`、`"UL 94"`、`"ASTM D638"`。传 `"ISO"` 匹配不到 `"ISO 527"` |
| `test_standard_raw` | string 或 null | 可选 | `null` | 不填 = 不筛 | 标准原文 |
| `specimen_code` | string 或 null | 可选 | `null` | 不填 = 不筛 | 试样码 |
| `condition_state` | string 或 null | 可选 | `null` | `dry` `conditioned` `unspecified` | 干态 / 湿态。`null` 表示不按干湿过滤 |
| `condition_temp_c` | number 或 null | 可选 | `null` |  | 测试温度 °C。`null` 表示不滤温度 |
| `condition_temp_tol_c` | number | 可选 | **`2.0`** | `>= 0` | 温度绝对容差 |
| `condition_humidity_pct` | number 或 null | 可选 | `null` |  | 湿度 % |
| `condition_humidity_tol_pct` | number | 可选 | **`5.0`** | `>= 0` | 湿度绝对容差 |
| `condition_load_mpa` | number 或 null | 可选 | `null` |  | 载荷 MPa，HDT 常用 `1.8` |
| `condition_load_tol_mpa` | number | 可选 | **`0.05`** | `>= 0` | 载荷绝对容差 |
| `condition_thickness_mm` | number 或 null | 可选 | `null` |  | 试样厚度 mm |
| `condition_thickness_tol_mm` | number | 可选 | **`0.05`** | `>= 0` | 厚度绝对容差 |
| `condition_frequency_hz` | number 或 null | 可选 | `null` |  | 频率 Hz |
| `condition_frequency_rel_tol` | number | 可选 | **`0.05`** | `>= 0` | 频率相对容差 |
| `condition_load_kg` | number 或 null | 可选 | `null` | `> 0` | 载荷 kg（例如 `melt_flow_rate` 常用 `2.16` / `5.0` kg） |
| `condition_direction` | string 或 null | 可选 | `null` | `MD`、`TD`、`ISO`、`IN_PLANE`、`THROUGH_PLANE` | 测试方向（纵向 MD / 横向 TD / 各向同性 ISO / 面内 IN_PLANE / 穿透法向 THROUGH_PLANE；后两项需 Wave 20 `sql/010` 隔离库迁移） |

五项目默认容差就是上表加粗的 `2.0 / 5.0 / 0.05 / 0.05 / 0.05`。只有对应的测量值不是 `null` 时，容差才会进入 SQL。

`value_role` 六种：`typical_or_nominal`（默认）、`typical`、`nominal`、`min`、`max`、`any`。

`comparator` 六种：`eq`、`gt`、`gte`、`lt`、`lte`、`between`。

`range_match_policy` 两种：

| 请求值 | 返回的 `match_certainty` | 含义 |
| :--- | :--- | :--- |
| `strict_guaranteed` | `strict_guaranteed` | 事实区间要保证落在要求的一侧（含统一 ε） |
| `overlap_candidate` | `possible_overlap` | 只要区间有重叠即可。这个字符串是策略名映射，不是“这条记录只是擦边”的逐行诊断 |

实测：干态拉伸 `gt 190` 且 `overlap_candidate` 时，只返回 `Zytel 70G33L = 195`，`match_certainty` 为 `possible_overlap`。`Ultramid A3EG6 = 190` 不满足「大于 190」。

#### 33 个 `property_name_std`（由 26 项基础词表向前扩容至 33 项商业物性，对齐 `PROPERTY_VOCABULARY`）

| 名字 | 类别 | SI 单位 |
| :--- | :--- | :--- |
| `density` | Physical | `g/cm3` |
| `water_absorption_24h` | Physical | `%` |
| `mold_shrinkage` | Physical | `%` |
| `tensile_strength` | Mechanical | `MPa` |
| `tensile_modulus` | Mechanical | `MPa` |
| `elongation_at_break` | Mechanical | `%` |
| `flexural_strength` | Mechanical | `MPa` |
| `flexural_modulus` | Mechanical | `MPa` |
| `flexural_strain` | Mechanical | `%` |
| `compressive_strength` | Mechanical | `MPa` |
| `notched_impact_kj_m2` | Mechanical | `kJ/m2` |
| `notched_impact_j_m` | Mechanical | `J/m` |
| `hdt` | Thermal | `degC` |
| `vicat_softening_temp` | Thermal | `degC` |
| `glass_transition_temp` | Thermal | `degC` |
| `melting_temp` | Thermal | `degC` |
| `cte` | Thermal | `ppm/K` |
| `volume_resistivity` | Electrical | `Ohm*cm` |
| `dielectric_constant` | Electrical | `dimensionless` |
| `dissipation_factor` | Electrical | `1` |
| `comparative_tracking_index` | Electrical | `V` |
| `ul94_rating` | Flame | `enum` |
| `limiting_oxygen_index` | Flame | `%` |
| `glow_wire_ignition_temp` | Flame | `degC` |
| `glow_wire_flammability_index` | Flame | `degC` |
| `melt_flow_rate` | Processing | `g/10min` |
| `unnotched_impact_kj_m2` | Mechanical | `kJ/m2` |
| `unnotched_impact_j_m` | Mechanical | `J/m` |
| `shore_hardness_d` | Mechanical | `Shore D` |
| `shore_hardness_a` | Mechanical | `Shore A` |
| `surface_resistivity` | Electrical | `Ohm/sq` |
| `dielectric_strength` | Electrical | `kV/mm` |
| `thermal_conductivity` | Thermal | `W/(m*K)` |

> Wave 20 增量说明：前 26 项基础词表顺序与语义保持 100% 不变，尾部新增 7 项商业物性（无缺口冲击双单位、邵氏 D/A 硬度分离防混池、表面电阻率、介电强度/击穿强度、导热系数）。反向缺口冲击（`reverse_notched_impact_mismatch`）、无缺口体系混入缺口冲击（`notched_impact_mismatch`）与定性无断裂结果（`no_break_qualitative`）均进入人工复核队列，且与单条/批量 27 码高风险审核守卫对齐。

UL94 六个合法等级：`V-0`、`V-1`、`V-2`、`HB`、`5VA`、`5VB`。

**多属性命中样例（Swagger 直接粘贴）。** 干态拉伸 ≥ 190 MPa 且干态模量 ≥ 10000 MPa 的 PA66。

```json
{
  "polymer_family": "PA66", "allow_cross_doc_join": false, "caller_scope_filter": "public",
  "predicates": [
    {"property_name_std": "tensile_strength", "comparator": "gte", "value_si": 190.0, "condition_state": "dry", "value_role": "typical_or_nominal", "range_match_policy": "strict_guaranteed"},
    {"property_name_std": "tensile_modulus", "comparator": "gte", "value_si": 10000.0, "condition_state": "dry", "value_role": "typical_or_nominal", "range_match_policy": "strict_guaranteed"}
  ]
}
```

```powershell
$body = @'
{"polymer_family":"PA66","allow_cross_doc_join":false,"caller_scope_filter":"public","predicates":[{"property_name_std":"tensile_strength","comparator":"gte","value_si":190.0,"condition_state":"dry","value_role":"typical_or_nominal","range_match_policy":"strict_guaranteed"},{"property_name_std":"tensile_modulus","comparator":"gte","value_si":10000.0,"condition_state":"dry","value_role":"typical_or_nominal","range_match_policy":"strict_guaranteed"}]}
'@
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/query/properties -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body))
```

```powershell
curl.exe -s -X POST http://127.0.0.1:8000/api/v1/query/properties -H "Content-Type: application/json" --data-binary "@body.json"
```

**真实响应节选（HTTP 200）。** 完整返回共 4 行、4 个桶。下面保留 2 条代表性 `rows`：`Ultramid A3EG6` 干态拉伸 190 MPa（`predicate_idx` 为 0）和 `Zytel 70G33L` 干态模量 10500 MPa（`predicate_idx` 为 1），`conditions` 与 `citation` 都在。并保留 1 个完整 `buckets` 对象（Ultramid 拉伸桶）。另外 2 行是这两牌号的另一个物性，另外 3 个桶键结构相同。

```json
{
  "abstained": false, "abstention_reason": null, "allow_cross_doc_join": false,
  "cross_document_synthesis_warning": false, "multi_source_values": false,
  "multi_condition_bucket_warning": false,
  "allowed_block_ids": ["doc_ad97454d247b_p1_table_55caaaa3399b", "doc_f58a43e2c572_p1_table_804dadf5d03d"],
  "rows": [
    {
      "prop_id": "mp-0839c00a44b94a3a8217f10f8c37ebe7", "doc_id": "doc_f58a43e2c572", "doc_revision": "v1",
      "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "grade_id": "grade_7d6c27d15628",
      "canonical_grade": "Ultramid A3EG6", "polymer_family": "PA66", "manufacturer": "BASF-Bench",
      "property_category": "Mechanical", "property_name_std": "tensile_strength",
      "property_name_raw": "Tensile Strength", "value_role": "typical", "raw_value_str": "190",
      "raw_unit": "MPa", "value_relation": "exact", "si_lower": 190.0, "si_lower_inclusive": true,
      "si_upper": 190.0, "si_upper_inclusive": true, "is_approximate": false, "si_unit": "MPa",
      "enum_value_std": null, "trust_level": "model_extracted", "review_status": "auto_approved",
      "scope_tag": "public", "match_certainty": "strict_guaranteed", "predicate_idx": 0,
      "conditions": {"test_standard_raw": "ISO 527", "test_standard_family": "ISO 527", "specimen_code": null, "condition_state": "dry", "condition_temp_c": 23.0, "condition_humidity_pct": null, "condition_load_mpa": null, "condition_thickness_mm": null, "condition_frequency_hz": null, "condition_extra_json": {}},
      "citation": {"doc_id": "doc_f58a43e2c572", "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "evidence_quote": "190", "evidence_page": 1, "evidence_bbox": null, "source_row_idx": 1, "source_col_idx": 4, "bound_col_header": "Ultramid A3EG6", "bound_footnote_markers": []}
    },
    {
      "prop_id": "mp-cba384fd8f474108a6c960e1a51d843d", "doc_id": "doc_ad97454d247b", "doc_revision": "v1",
      "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b", "grade_id": "grade_e81715b8f1db",
      "canonical_grade": "Zytel 70G33L", "polymer_family": "PA66", "manufacturer": "Celanese-Bench",
      "property_category": "Mechanical", "property_name_std": "tensile_modulus",
      "property_name_raw": "Tensile Modulus", "value_role": "typical", "raw_value_str": "10500",
      "raw_unit": "MPa", "value_relation": "exact", "si_lower": 10500.0, "si_lower_inclusive": true,
      "si_upper": 10500.0, "si_upper_inclusive": true, "is_approximate": false, "si_unit": "MPa",
      "enum_value_std": null, "trust_level": "model_extracted", "review_status": "auto_approved",
      "scope_tag": "public", "match_certainty": "strict_guaranteed", "predicate_idx": 1,
      "conditions": {"test_standard_raw": "ISO 527-2/1A", "test_standard_family": "ISO 527", "specimen_code": "1A", "condition_state": "dry", "condition_temp_c": 23.0, "condition_humidity_pct": null, "condition_load_mpa": null, "condition_thickness_mm": null, "condition_frequency_hz": null, "condition_extra_json": {}},
      "citation": {"doc_id": "doc_ad97454d247b", "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b", "evidence_quote": "10500", "evidence_page": 1, "evidence_bbox": null, "source_row_idx": 3, "source_col_idx": 3, "bound_col_header": "Zytel 70G33L", "bound_footnote_markers": []}
    }
  ],
  "buckets": [
    {
      "grade_id": "grade_7d6c27d15628", "canonical_grade": "Ultramid A3EG6",
      "property_name_std": "tensile_strength", "value_role_bucket": "typical_or_nominal",
      "conditions": {"test_standard_raw": "ISO 527", "test_standard_family": "ISO 527", "specimen_code": null, "condition_state": "dry", "condition_temp_c": 23.0, "condition_humidity_pct": null, "condition_load_mpa": null, "condition_thickness_mm": null, "condition_frequency_hz": null, "condition_extra_json": {}},
      "facts": [
        {
          "prop_id": "mp-0839c00a44b94a3a8217f10f8c37ebe7", "doc_id": "doc_f58a43e2c572", "doc_revision": "v1",
          "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "grade_id": "grade_7d6c27d15628",
          "canonical_grade": "Ultramid A3EG6", "polymer_family": "PA66", "manufacturer": "BASF-Bench",
          "property_category": "Mechanical", "property_name_std": "tensile_strength",
          "property_name_raw": "Tensile Strength", "value_role": "typical", "raw_value_str": "190",
          "raw_unit": "MPa", "value_relation": "exact", "si_lower": 190.0, "si_lower_inclusive": true,
          "si_upper": 190.0, "si_upper_inclusive": true, "is_approximate": false, "si_unit": "MPa",
          "enum_value_std": null, "trust_level": "model_extracted", "review_status": "auto_approved",
          "scope_tag": "public", "match_certainty": "strict_guaranteed", "predicate_idx": 0,
          "conditions": {"test_standard_raw": "ISO 527", "test_standard_family": "ISO 527", "specimen_code": null, "condition_state": "dry", "condition_temp_c": 23.0, "condition_humidity_pct": null, "condition_load_mpa": null, "condition_thickness_mm": null, "condition_frequency_hz": null, "condition_extra_json": {}},
          "citation": {"doc_id": "doc_f58a43e2c572", "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "evidence_quote": "190", "evidence_page": 1, "evidence_bbox": null, "source_row_idx": 1, "source_col_idx": 4, "bound_col_header": "Ultramid A3EG6", "bound_footnote_markers": []}
        }
      ],
      "multi_source_values": false
    }
  ]
}
```

完整 4 行里还有 `Ultramid A3EG6` 模量 10200 MPa 和 `Zytel 70G33L` 拉伸 195 MPa。185 MPa 的 `Ultramid A3WG6`、180 MPa 的 `Zytel 70G30HSL` 不在 `rows` 里。`allowed_block_ids` 只有两张表。

**空交集样例。** 干态拉伸 ≥ 400 MPa。库里没有这种 PA66，HTTP 仍是 200。

```json
{
  "polymer_family": "PA66",
  "predicates": [{"property_name_std": "tensile_strength", "comparator": "gte", "value_si": 400.0, "condition_state": "dry"}]
}
```

```json
{
  "abstained": true, "abstention_reason": "empty_intersection", "allow_cross_doc_join": false,
  "cross_document_synthesis_warning": false, "multi_source_values": false,
  "multi_condition_bucket_warning": false, "rows": [], "allowed_block_ids": [], "buckets": []
}
```

#### `GatedQueryResult` 顶层

| 字段 | 含义 |
| :--- | :--- |
| `abstained` | `true` 表示没有可交付的交集。空交集也走这里，不是 404 |
| `abstention_reason` | 成功时 `null`。本接口失败时只有 `empty_intersection` |
| `allow_cross_doc_join` | 回显请求。`true` 才允许跨文档 |
| `cross_document_synthesis_warning` | 有命中且请求允许跨文档时为 `true`；空交集时恒为 `false`。它跟着开关走，不会再单独检测“是不是真的用了两份文档” |
| `multi_source_values` | 某个桶里去掉重复 `prop_id` 后仍有 ≥ 2 条事实，则为 `true`。调用方应把多来源都列出来，不要悄悄平均 |
| `multi_condition_bucket_warning` | 同一牌号、同一物性落到了两个不等价条件桶（干/湿，或 0.8 mm 与 1.6 mm）时为 `true`。只是 `min` 与 `typical` 角色不同，不触发这个警告 |
| `rows` | 未去重的命中事实。两个谓词打到同一行时，该 `prop_id` 会出现两次 |
| `allowed_block_ids` | 这些事实的 `block_id` 去重并排序。后续原文补全只能用这个白名单 |
| `buckets` | 按牌号、物性、角色桶、条件键分好的组 |

#### `ConditionBucketGroup`

| 字段 | 含义 |
| :--- | :--- |
| `grade_id` / `canonical_grade` | 这一桶的牌号 |
| `property_name_std` | 物性名 |
| `value_role_bucket` | `typical` 与 `nominal` 合成 `typical_or_nominal`；`min`、`max` 各自一桶 |
| `conditions` | 这一桶的条件回显，结构同下表 |
| `facts` | 桶内按 `prop_id` 去重后的事实 |
| `multi_source_values` | 该桶独特 `prop_id` ≥ 2 |

#### `GatedPropertyFact`

| 字段 | 含义 |
| :--- | :--- |
| `prop_id` | 物性行主键，如 `mp-4d8571d12bb643fa80884124cd17ce93` |
| `doc_id` / `doc_revision` | 来源文档与版次 |
| `block_id` | 原文块。拿去调第 3.8 节 |
| `grade_id` / `canonical_grade` | 牌号 |
| `polymer_family` / `manufacturer` | 家族与厂商 |
| `property_category` | `Physical` `Mechanical` `Thermal` `Electrical` `Flame` |
| `property_name_std` / `property_name_raw` | 标准名与表上的原文名 |
| `value_role` | 行上的角色：`typical`、`nominal`、`min`、`max` 等 |
| `raw_value_str` / `raw_unit` | 单元格原文和原文单位 |
| `value_relation` | `exact`、区间、`enum` 等关系 |
| `si_lower` / `si_lower_inclusive` | SI 下界及是否闭区间 |
| `si_upper` / `si_upper_inclusive` | SI 上界及是否闭区间。点值通常上下界相同且都闭 |
| `is_approximate` | 是否约数 |
| `si_unit` | SI 单位 |
| `enum_value_std` | 枚举标准值；数值行是 `null` |
| `trust_level` | 本库放行行常见 `model_extracted` |
| `review_status` | 能出现在本接口里的都是已放行状态，实测为 `auto_approved` |
| `scope_tag` | 可见域，实测 `public` |
| `match_certainty` | `strict_guaranteed` 或 `possible_overlap`，由谓词策略决定 |
| `predicate_idx` | 命中第几个谓词，从 0 开始。拉伸是 `0`，模量是 `1` |
| `conditions` | 条件回显。空列保留 `null`，不会被删键 |
| `citation` | 单元格坐标 |

#### `ConditionEcho`（`conditions` 与桶上的 `conditions`）

| 字段 | 含义 |
| :--- | :--- |
| `test_standard_raw` | 标准原文，如 `ISO 527` |
| `test_standard_family` | 归一化后的标准族，如 `ISO 527`，不是 `ISO` |
| `specimen_code` | 试样码 |
| `condition_state` | `dry` / `conditioned` / `unspecified` |
| `condition_temp_c` | 温度 °C |
| `condition_humidity_pct` | 湿度 |
| `condition_load_mpa` | 载荷 |
| `condition_thickness_mm` | 厚度 |
| `condition_frequency_hz` | 频率 |
| `condition_extra_json` | 其余条件对象，没有则为 `{}` |

#### `CellCitation`

| 字段 | 含义 |
| :--- | :--- |
| `doc_id` / `block_id` | 回到哪份文档、哪一块 |
| `evidence_quote` | 单元格原文摘录 |
| `evidence_page` | 页码 |
| `evidence_bbox` | 框。可能是对象或 `null` |
| `source_row_idx` / `source_col_idx` | 表内行号、列号，从 0 计 |
| `bound_col_header` | 绑上的列表头 |
| `bound_footnote_markers` | 绑上的脚注标记，没有则 `[]` |

**怎么判断是不是我想要的。**

- `abstained == false`，且 `rows` 里每个 `canonical_grade` 都同时具备你写的每一个谓词（用 `predicate_idx` 核对）。
- 干态筛选时，每条 `conditions.condition_state` 都是 `dry`。
- 被你点名排除的牌号（例如 185 MPa 的 `Ultramid A3WG6`）不出现。
- `match_certainty` 与你送的 `range_match_policy` 成对。
- 空交集是 `abstained: true` 且 `abstention_reason: "empty_intersection"`，`rows` 为 `[]`。这是正确拒答，不是故障。
- `multi_source_values` 或 `multi_condition_bucket_warning` 为 `true` 时，不要只展示第一行。

### 3.5 `POST /api/v1/query`

**用途。** 三模式主入口。默认配置的开关与生产组 `E4b` 相同（稠密 + BM25 + 精确词元 + 精排 + 属性卡 + 打开 Mode A 路由），但响应里的 `experiment_id` 是 **`null`**，不是字符串 `"E4b"`。只有你显式传入 `experiment_id` 时，这个键才会变成 `E0`…`E4b`。

路由规则（`route_query`）：

- 出现比较符/范围、带单位的数或 UL94 等级、牌号筛选或具体牌号查找，三者任一，就 `triggered_mode_a = true`。
- UL94：`V-0`、`V-1`、`V-2`、`5VA`、`5VB` 忽略大小写。`HB` 必须是严格大写，且前后都不能紧挨 `-`、`@`、`/` 或字母数字。因此独立的 `UL94 HB` 会触发，`Hb-Si@MAH` 不会。
- 再若句子含机理意图，模式为 **C**，否则为 **A**。中文子串包括 `为什么`、`为何`、`如何影响`、`如何改善`、`如何提高`、`如何降低`、`如何调控`、`如何形成`、`如何进行`、`如何改变`、`如何实现`、`如何决定`、`如何提升`、`如何增强`、`如何作用`、`怎样影响`，以及 `影响规律`、`作用机理`、`增韧机理`、`阻燃机理`、`变化规律`、`机理`、`机制`、`原因`、`原理`、`趋势`。英文匹配 `why`、`mechanism`、`explain`、`how do/does/can/did/is/are`、`reason`、`cause`、`effect of`、`role of`。单独的「如何」或「什么关系」不算。
- 三者都没有，模式为 **B**。光有物性名字、没有数，也是 B。纯机理句里顺带出现的工艺温度或百分数，只要没有比较符、UL94 或牌号查找，仍留在 B。
- `enable_mode_a_routing` 被实验组关掉时，一律 B，`trigger_reasons` 为空，但 `has_mechanism_intent` 仍会填。

`trigger_reasons` 的真实代码只有这四类：`comparator_or_range`、`value_with_unit_or_enum`、`grade_filter_or_lookup`、以及调用方自带结构体时补上的 `explicit_structured_query`。没有 `comparator` / `unit_value` / `selection_intent` 这几个旧名字。

Mode A / Mode C 进入门控解析时，问句里的树脂会收成 §3.3 的 **34 个家族代码**（`PA66` 先于 `PA6`，`TPU` 先于 `PU`，`PSU` 不会被 `PS` 吃掉）。`glass-transition-temperature`、`glass transition temperature` 与 `glass-transition` 都对应 `glass_transition_temp`。问句只出现 34 族之外的树脂（如 `PVC`、聚苯乙烯 `PS`、聚氯乙烯、`PBS`、`PHBV`、芳纶、天然橡胶等），并且没有同时点到 34 族之内的家族或具体牌号时，解析直接以 `unsupported_polymer_family` 结束：不调用 `llm_parser`，不做向量检索，`gated_structured_facts` 为 `null`。路由关闭（`E0`–`E4a`）时句子留在 Mode B，不会走这道拒答。请求自带 `structured_query` 时也不走这道自然语言检查。

Mode A 解析失败、家族拒答或交集为空时，**不会**去嵌入，也不会精排。Mode B、Mode C 的机理通道，以及 `POST /api/v1/search/literature`，在进入 Top-K 与精排之前用 `is_literature_noise_hit` 丢掉论文样板噪声。默认配置和除 `E0` 以外的实验组都开着这道过滤；`E0` 关闭。属性卡（`property_card`）和表格块保留。丢掉的包括中文参考文献、基金项目、作者简介、关键词，以及英文 `Received: … Accepted:` 收稿日期、ORCID、通讯作者与版权声明、孤立的 `Figure` / `Fig.` / `Scheme` 题注。过滤后若这一页里已经没有实质段落，则退回过滤前的那一页。Mode B 的精排最高分 `< 0.25`（`min_relevance_score`）则 `low_relevance`，并且 `mechanism_context` 为空。

**方法与路径。** `POST /api/v1/query`

#### `RoutedQueryRequest` 全部字段

| 字段 | 类型 | 必填 | 默认 | 约束 | 含义 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `query` | string | 必填 | 无 |  | 自然语言问题 |
| `structured_query` | `MultiPropertyFilterQuery` 或 null | 可选 | `null` | 谓词规则同 3.4 | 传入后，在路由开着时强制走门控。正文仍有机理意图则为 Mode C，否则 Mode A。请求里的 `caller_scope_filter`、`allow_cross_doc_join`、`min_trust_level` 会覆盖结构体里的同名字段 |
| `caller_scope_filter` | string | 可选 | `"public"` |  | 可见域 |
| `allow_cross_doc_join` | bool | 可选 | `false` |  | 传给门控 |
| `min_trust_level` | `model_extracted` / `expert_verified` / null | 可选 | `null` |  | 传给门控 |
| `experiment_id` | string 或 null | 可选 | `null` | `E0` `E1` `E2a` `E2b` `E3` `E4a` `E4b` | 消融开关。`E0`–`E4a` 关闭 Mode A 路由。见下表 |
| `top_k` | integer | 可选 | `5` | `1`–`50` | 文献或补充块的最终条数 |
| `include_property_cards` | bool 或 null | 可选 | `null` |  | `null` 表示沿用实验组默认。生产默认 `true` |
| `enable_mode_a_routing` | bool 或 null | 可选 | `null` |  | `null` 沿用实验组。显式 `false` 时数字题也走 Mode B |
| `fetch_mode_a_supplementary_context` | bool | 可选 | **`true`** |  | Mode A 命中后，是否在 `allowed_block_ids` 里再检索原文块。场景 1 不传此字段，走默认 `true`。传 `false` 时 `supplementary_context` 为 `[]`，且不做向量和精排 |

| `experiment_id` | 稠密 | BM25 | 精确词元 | 精排 | 属性卡 | Mode A 路由 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `E0` / `E1` | 开 | 关 | 关 | 关 | 关 | 关 |
| `E2a` | 开 | 开 | 关 | 关 | 关 | 关 |
| `E2b` | 开 | 开 | 开 | 关 | 关 | 关 |
| `E3` | 开 | 开 | 开 | 开 | 关 | 关 |
| `E4a` | 开 | 开 | 开 | 开 | 开 | 关 |
| `E4b` | 开 | 开 | 开 | 开 | 开 | 开 |
| 不传 | 与 `E4b` 相同 | 同左 | 同左 | 同左 | 同左 | 同左 |

`E0` 与 `E1` 的开关相同，只有 `experiment_id` 字符串不同（`E0` 在评测里代表 PyPDF 基线索引，在线 API 仍指向当前 Milvus 集合）。

显式字段覆盖实验组：传了 `top_k`、`include_property_cards`、`enable_mode_a_routing` 就改对应开关。

#### 场景 1：Mode A 精确筛选

```json
{"query": "筛选干态拉伸强度不低于 190 MPa 且拉伸模量不低于 10000 MPa 的 PA66 牌号", "top_k": 5}
```

```powershell
$body = @'
{"query":"筛选干态拉伸强度不低于 190 MPa 且拉伸模量不低于 10000 MPa 的 PA66 牌号","top_k":5}
'@
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/query -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body))
```

```powershell
curl.exe -s -X POST http://127.0.0.1:8000/api/v1/query -H "Content-Type: application/json; charset=utf-8" --data-binary "@mode-a.json"
```

```json
{
  "query": "筛选干态拉伸强度不低于 190 MPa 且拉伸模量不低于 10000 MPa 的 PA66 牌号",
  "route": {"mode": "A", "triggered_mode_a": true, "trigger_reasons": ["comparator_or_range", "value_with_unit_or_enum", "grade_filter_or_lookup"], "has_mechanism_intent": false, "routing_enabled": true},
  "abstained": false, "abstention_reason": null, "experiment_id": null,
  "gated_structured_facts": {
    "abstained": false, "abstention_reason": null, "allow_cross_doc_join": false,
    "cross_document_synthesis_warning": false, "multi_source_values": false,
    "multi_condition_bucket_warning": false,
    "allowed_block_ids": ["doc_ad97454d247b_p1_table_55caaaa3399b", "doc_f58a43e2c572_p1_table_804dadf5d03d"],
    "rows": [
      {
        "prop_id": "mp-0839c00a44b94a3a8217f10f8c37ebe7", "doc_id": "doc_f58a43e2c572", "doc_revision": "v1",
        "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "grade_id": "grade_7d6c27d15628",
        "canonical_grade": "Ultramid A3EG6", "polymer_family": "PA66", "manufacturer": "BASF-Bench",
        "property_category": "Mechanical", "property_name_std": "tensile_strength",
        "property_name_raw": "Tensile Strength", "value_role": "typical", "raw_value_str": "190",
        "raw_unit": "MPa", "value_relation": "exact", "si_lower": 190.0, "si_lower_inclusive": true,
        "si_upper": 190.0, "si_upper_inclusive": true, "is_approximate": false, "si_unit": "MPa",
        "enum_value_std": null, "trust_level": "model_extracted", "review_status": "auto_approved",
        "scope_tag": "public", "match_certainty": "strict_guaranteed", "predicate_idx": 0,
        "conditions": {"test_standard_raw": "ISO 527", "test_standard_family": "ISO 527", "specimen_code": null, "condition_state": "dry", "condition_temp_c": 23.0, "condition_humidity_pct": null, "condition_load_mpa": null, "condition_thickness_mm": null, "condition_frequency_hz": null, "condition_extra_json": {}},
        "citation": {"doc_id": "doc_f58a43e2c572", "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "evidence_quote": "190", "evidence_page": 1, "evidence_bbox": null, "source_row_idx": 1, "source_col_idx": 4, "bound_col_header": "Ultramid A3EG6", "bound_footnote_markers": []}
      }
    ]
  },
  "supplementary_context": [
    {
      "chunk_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "chunk_kind": "parsed_chunk", "block_type": "table",
      "evidence_role": "raw_table_context", "can_promote_numbers_as_verified_fact": false,
      "doc_id": "doc_f58a43e2c572", "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "doc_type": "TDS",
      "polymer_family": "PA66", "canonical_grade": "", "page_no": 1,
      "bbox_json": "[{\"coords\":[73.0,131.0,959.0,313.0],\"page\":1}]", "trust_level": "raw_fact",
      "scope_tag": "public",
      "header_context": "Open Benchmark TDS — Ultramid A3WG6\nProperty | Test Standard | Condition | Ultramid A3WG6 | Ultramid A3EG6 | Unit",
      "body_text": "Property | Test Standard | Condition | Ultramid A3WG6 | Ultramid A3EG6 | Unit\nTensile Strength; ISO 527; Dry; 23 °C | ISO 527 | Dry, 23 °C | 185 | 190 | MPa\nTensile Strength; ISO 527; Conditioned; 23 °C; 50% RH | ISO 527 | Conditioned, 23 °C, 50% RH | 125 | 130 | MPa\nTensile Modulus; ISO 527; Dry; 23 °C | ISO 527 | Dry, 23 °C | 10000 | 10200 | MPa\nHDT; ISO 75; Dry; 1.8 MPa | ISO 75 | 1.8 MPa, Dry | 245 | 250 | °C\nHDT; ISO 75; Dry; 0.45 MPa | ISO 75 | 0.45 MPa, Dry | 255 | 257 | °C\nUL94 Flammability; UL 94; 1.6 mm | UL 94 | 1.6 mm | V-2 | HB | -\nDensity; ISO 1183; Dry; 23 °C | ISO 1183 | Dry, 23 °C | 1.36 | 1.36 | g/cm $^{3}$",
      "footnote_text": "", "retrieval_score": 0.049180325120687485, "rerank_score": 0.16775066118769716,
      "channels": ["dense", "bm25", "exact"]
    }
  ],
  "mechanism_context": []
}
```

这句被确定性解析器吃掉，没有调用 `qwen-plus`。`route.mode` 为 `A`，三条触发原因都在。上面只摘了 `gated_structured_facts` 的顶层标志、`allowed_block_ids` 和 1 条 `row`（Ultramid 干态拉伸 190 MPa，`predicate_idx` 为 0）。完整返回仍是 4 行、4 个桶，行结构同 §3.4。

`supplementary_context` 是默认行为：请求没有传 `fetch_mode_a_supplementary_context`（默认 `true`），于是在白名单块里回捞原表。这里保留 1 条，`evidence_role` 为 `raw_table_context`，`can_promote_numbers_as_verified_fact` 为 `false`。完整返回有 2 条，另一条是 Zytel 那张表，键相同。数字真源只看 `gated_structured_facts`。这条原表的 `retrieval_score` 约为 `0.04918`（三路都排第 1 时的 RRF，`3/61`）。`rerank_score` 可以低于 `0.25`：补充轨道不过 `low_relevance` 那道门槛，低精排分也不会把白名单原表丢掉。

若希望 Mode A 纯走 PostgreSQL、不做向量和精排，可显式传 `"fetch_mode_a_supplementary_context": false`。此时 `supplementary_context` 为 `[]`。

#### 场景 2：Mode B 机理检索

冻结测试集 `test-mech-004-adp-surfactant`：

```json
{"query": "十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？", "top_k": 3}
```

```json
{
  "query": "十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？",
  "route": {"mode": "B", "triggered_mode_a": false, "trigger_reasons": [], "has_mechanism_intent": true, "routing_enabled": true},
  "abstained": false, "abstention_reason": null, "experiment_id": null, "gated_structured_facts": null,
  "supplementary_context": [],
  "mechanism_context": [
    {
      "chunk_id": "doc_44f9075302d6_p1_text_6f2418a6b41e", "chunk_kind": "parsed_chunk", "block_type": "text",
      "evidence_role": "literature_text", "can_promote_numbers_as_verified_fact": false,
      "doc_id": "doc_44f9075302d6", "block_id": "doc_44f9075302d6_p1_text_6f2418a6b41e", "doc_type": "PAPER",
      "polymer_family": "EPOXY", "canonical_grade": "", "page_no": 1,
      "bbox_json": "[{\"coords\":[112.0,240.0,864.0,333.0],\"page\":1}]", "trust_level": "raw_fact",
      "scope_tag": "public", "header_context": "二乙基次磷酸铝形貌调控及其在阻燃增韧环氧树脂中的应用",
      "body_text": "摘 要: 探讨了不同表面活性剂对二乙基次磷酸铝纳米颗粒形貌、热稳定性及其在环氧树脂(EP)中的应用性能的影响。通过扫描电子显微镜、X射线衍射仪、红外光谱表征和热重分析测试,发现十二烷基苯磺酸钠(SDBS)的加入可以明显改善颗粒的团聚现象,而十六烷基三甲基溴化铵(CTAB)的引入使二乙基次磷酸铝由颗粒状转变为棒状,并提高了其结晶化程度和热稳定性,同时改善了其在EP中的分散性和相容性,这些改变显著提升了EP的力学性能和阻燃性能。结果表明,通过选择合适的表面活性剂,可以调控二乙基次磷酸铝纳米颗粒的形貌和性能,从而优化其在EP中的应用效果。",
      "footnote_text": "", "retrieval_score": 0.032786883413791656, "rerank_score": 0.737208048844694,
      "channels": ["dense", "bm25"]
    }
  ]
}
```

`mode` 为 `B`，`has_mechanism_intent` 为 `true`，`gated_structured_facts` 为 `null`。三条都是 `literature_text`，`can_promote_numbers_as_verified_fact` 全是 `false`。第一条 `retrieval_score` 约 **0.03279**，`rerank_score` 约 **0.737**。`channels` 是 `dense` + `bm25`（这条没有走进 exact）。0.03279 是两路都排第 1 的 RRF：`1/61 + 1/61`。三路都第 1 的上限才是约 **0.04918**（`3/61`）。粗排分这么小是正常的，能不能用要看精排分是否 `≥ 0.25`。

更短的问句「二乙基次磷酸铝在环氧树脂中的阻燃增韧机理是什么？」与上面这条冻结测试题不是同一个请求。本文机理样例固定用 `test-mech-004-adp-surfactant`。进入 Top-K 之前，`is_literature_noise_hit` 已去掉参考文献、基金、作者简介、关键词，以及英文收稿日期、ORCID、版权声明和孤立图表题注；属性卡与表格块保留。

#### 场景 3：Mode C 复合查询

机理问句加上 §3.4 的结构体。路由因此是 Mode C，原因码只有 `explicit_structured_query`。请求显式把 `fetch_mode_a_supplementary_context` 设为 `false`，所以 `supplementary_context` 为 `[]`。默认不传该字段时的原表佐证见场景 1。

```json
{
  "query": "十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？", "top_k": 3,
  "fetch_mode_a_supplementary_context": false,
  "structured_query": {
    "polymer_family": "PA66", "allow_cross_doc_join": false, "caller_scope_filter": "public",
    "predicates": [{"property_name_std": "tensile_strength", "comparator": "gte", "value_si": 190.0, "condition_state": "dry"}, {"property_name_std": "tensile_modulus", "comparator": "gte", "value_si": 10000.0, "condition_state": "dry"}]
  }
}
```

```json
{
  "query": "十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？",
  "route": {"mode": "C", "triggered_mode_a": true, "trigger_reasons": ["explicit_structured_query"], "has_mechanism_intent": true, "routing_enabled": true},
  "abstained": false, "abstention_reason": null, "experiment_id": null,
  "gated_structured_facts": {
    "abstained": false, "abstention_reason": null, "allow_cross_doc_join": false,
    "cross_document_synthesis_warning": false, "multi_source_values": false,
    "multi_condition_bucket_warning": false,
    "allowed_block_ids": ["doc_ad97454d247b_p1_table_55caaaa3399b", "doc_f58a43e2c572_p1_table_804dadf5d03d"],
    "rows": [
      {
        "prop_id": "mp-0839c00a44b94a3a8217f10f8c37ebe7", "doc_id": "doc_f58a43e2c572", "doc_revision": "v1",
        "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "grade_id": "grade_7d6c27d15628",
        "canonical_grade": "Ultramid A3EG6", "polymer_family": "PA66", "manufacturer": "BASF-Bench",
        "property_category": "Mechanical", "property_name_std": "tensile_strength",
        "property_name_raw": "Tensile Strength", "value_role": "typical", "raw_value_str": "190",
        "raw_unit": "MPa", "value_relation": "exact", "si_lower": 190.0, "si_lower_inclusive": true,
        "si_upper": 190.0, "si_upper_inclusive": true, "is_approximate": false, "si_unit": "MPa",
        "enum_value_std": null, "trust_level": "model_extracted", "review_status": "auto_approved",
        "scope_tag": "public", "match_certainty": "strict_guaranteed", "predicate_idx": 0,
        "conditions": {"test_standard_raw": "ISO 527", "test_standard_family": "ISO 527", "specimen_code": null, "condition_state": "dry", "condition_temp_c": 23.0, "condition_humidity_pct": null, "condition_load_mpa": null, "condition_thickness_mm": null, "condition_frequency_hz": null, "condition_extra_json": {}},
        "citation": {"doc_id": "doc_f58a43e2c572", "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "evidence_quote": "190", "evidence_page": 1, "evidence_bbox": null, "source_row_idx": 1, "source_col_idx": 4, "bound_col_header": "Ultramid A3EG6", "bound_footnote_markers": []}
      }
    ]
  },
  "supplementary_context": [],
  "mechanism_context": [
    {
      "chunk_id": "doc_44f9075302d6_p1_text_6f2418a6b41e", "chunk_kind": "parsed_chunk", "block_type": "text",
      "evidence_role": "literature_text", "can_promote_numbers_as_verified_fact": false,
      "doc_id": "doc_44f9075302d6", "block_id": "doc_44f9075302d6_p1_text_6f2418a6b41e", "doc_type": "PAPER",
      "polymer_family": "EPOXY", "canonical_grade": "", "page_no": 1,
      "bbox_json": "[{\"coords\":[112.0,240.0,864.0,333.0],\"page\":1}]", "trust_level": "raw_fact",
      "scope_tag": "public", "header_context": "二乙基次磷酸铝形貌调控及其在阻燃增韧环氧树脂中的应用",
      "body_text": "摘 要: 探讨了不同表面活性剂对二乙基次磷酸铝纳米颗粒形貌、热稳定性及其在环氧树脂(EP)中的应用性能的影响。通过扫描电子显微镜、X射线衍射仪、红外光谱表征和热重分析测试,发现十二烷基苯磺酸钠(SDBS)的加入可以明显改善颗粒的团聚现象,而十六烷基三甲基溴化铵(CTAB)的引入使二乙基次磷酸铝由颗粒状转变为棒状,并提高了其结晶化程度和热稳定性,同时改善了其在EP中的分散性和相容性,这些改变显著提升了EP的力学性能和阻燃性能。结果表明,通过选择合适的表面活性剂,可以调控二乙基次磷酸铝纳米颗粒的形貌和性能,从而优化其在EP中的应用效果。",
      "footnote_text": "", "retrieval_score": 0.032786883413791656, "rerank_score": 0.737208048844694,
      "channels": ["dense", "bm25"]
    }
  ]
}
```

核对点：`mode` 为 `C`；`trigger_reasons` 为 `["explicit_structured_query"]`（这句机理问句本身没有比较符，所以不会再带上那三个自然语言原因）。上面只留了 1 条门控 `row` 和 1 条 `mechanism_context`。完整门控仍是 §3.4 的 4 行 4 桶；文献共 3 条，与场景 2 相同，角色都是 `literature_text`。数字和机理分属两个数组。

#### 场景 4：库外拒答，以及解析失败

**34 族之外的树脂（真实 HTTP，0 次向量检索，0 次百炼）。** 比较符、`50 MPa` 和「筛选…牌号」把路由定成 Mode A。`PVC` 不在 §3.3 的 34 族里，解析在 `llm_parser` 之前结束。HTTP 200，`gated_structured_facts` 为 `null`。

```json
{"query": "筛选干态拉伸强度不低于 50 MPa 的 PVC 牌号", "top_k": 5}
```

```json
{
  "query": "筛选干态拉伸强度不低于 50 MPa 的 PVC 牌号",
  "route": {"mode": "A", "triggered_mode_a": true, "trigger_reasons": ["comparator_or_range", "value_with_unit_or_enum", "grade_filter_or_lookup"], "has_mechanism_intent": false, "routing_enabled": true},
  "abstained": true, "abstention_reason": "unsupported_polymer_family", "experiment_id": null,
  "gated_structured_facts": null, "supplementary_context": [], "mechanism_context": []
}
```

同一句交给 `POST /api/v1/answer` 时，检索原因原样抬上去，`answer_text` 仍是 `ABSTAIN: insufficient evidence in provided context`，合成器与核查器都不调用。下面这句 PTFE 没有比较符、牌号或 UL94，所以仍是 Mode B 的 `low_relevance`，不是 `unsupported_polymer_family`。

**库外低相关（真实 HTTP）。** 问句没有比较符、没有牌号、也没有「机理」这两个字，所以 `has_mechanism_intent` 是 `false`，但因为没有 Mode A 触发，路由仍是 B。精排最高分低于 0.25，于是拒答。

```json
{"query": "PTFE 涂层的低摩擦系数与氟碳链结构有什么关系？", "top_k": 5}
```

```json
{
  "query": "PTFE 涂层的低摩擦系数与氟碳链结构有什么关系？",
  "route": {"mode": "B", "triggered_mode_a": false, "trigger_reasons": [], "has_mechanism_intent": false, "routing_enabled": true},
  "abstained": true, "abstention_reason": "low_relevance", "experiment_id": null, "gated_structured_facts": null,
  "supplementary_context": [], "mechanism_context": []
}
```

**自然语言空交集（真实 HTTP，不检索）。**

```json
{"query": "筛选干态拉伸强度不低于 400 MPa 的 PA66 牌号", "top_k": 5}
```

```json
{
  "query": "筛选干态拉伸强度不低于 400 MPa 的 PA66 牌号",
  "route": {"mode": "A", "triggered_mode_a": true, "trigger_reasons": ["comparator_or_range", "value_with_unit_or_enum", "grade_filter_or_lookup"], "has_mechanism_intent": false, "routing_enabled": true},
  "abstained": true, "abstention_reason": "empty_intersection", "experiment_id": null,
  "gated_structured_facts": {"abstained": true, "abstention_reason": "empty_intersection", "allow_cross_doc_join": false, "cross_document_synthesis_warning": false, "multi_source_values": false, "multi_condition_bucket_warning": false, "rows": [], "allowed_block_ids": [], "buckets": []},
  "supplementary_context": [], "mechanism_context": []
}
```

这里有两层 `empty_intersection`：路由响应一层，`gated_structured_facts` 里面又一层。

**`structured_parse_failed`（历史 V1 抓包说明）。** 早期 V1 盲测（当时词表为 17 项、未收录 `limiting_oxygen_index`）中，题目 `test-lookup-araldite-loi-blocked` 曾触发 `structured_parse_failed`；当前 Wave 13+ 词表已扩展至 **26 项**（已包含 `limiting_oxygen_index`、`melt_flow_rate`、`comparative_tracking_index`、`glow_wire_*`、`vicat_softening_temp`、`flexural_strain`、`compressive_strength`、`dissipation_factor`）。若请求包含词表外未知物性或无法合法结构化，仍保持 `mode=A`、`abstention_reason="structured_parse_failed"`、`gated_structured_facts=null`，不调用 Milvus，也不回落 Mode B。按 `retriever._run_gate` 的失败分支，HTTP 200 的正文形状是：

```json
{
  "query": "What is the limiting oxygen index of Araldite LY 556?",
  "route": {"mode": "A", "triggered_mode_a": true, "trigger_reasons": ["grade_filter_or_lookup"], "has_mechanism_intent": false, "routing_enabled": true},
  "abstained": true, "abstention_reason": "structured_parse_failed", "experiment_id": null,
  "gated_structured_facts": null, "supplementary_context": [], "mechanism_context": []
}
```

上框是源码失败形状，不是这次的 HTTP 抓包。`route` 来自本地纯函数，其余键来自失败返回值。失败时 `gated_structured_facts` 是 `null`，不像空交集那样带一个空的门控对象。并且不会调用 Milvus。

#### 场景 5：`experiment_id` 与 `structured_query` 透传

**`E1`：关掉路由和精排。** 同一句机理论文。嵌入走缓存，不调用精排。`retrieval_score` 变成稠密相似度（约 0.67），`rerank_score` 为 `null`，`channels` 只有 `dense`。

```json
{"query": "十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？", "experiment_id": "E1", "top_k": 3}
```

```json
{
  "query": "十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？",
  "route": {"mode": "B", "triggered_mode_a": false, "trigger_reasons": [], "has_mechanism_intent": true, "routing_enabled": false},
  "abstained": false, "abstention_reason": null, "experiment_id": "E1", "gated_structured_facts": null,
  "supplementary_context": [],
  "mechanism_context": [
    {
      "chunk_id": "doc_44f9075302d6_p1_text_6f2418a6b41e", "chunk_kind": "parsed_chunk", "block_type": "text",
      "evidence_role": "literature_text", "can_promote_numbers_as_verified_fact": false,
      "doc_id": "doc_44f9075302d6", "block_id": "doc_44f9075302d6_p1_text_6f2418a6b41e", "doc_type": "PAPER",
      "polymer_family": "EPOXY", "canonical_grade": "", "page_no": 1,
      "bbox_json": "[{\"coords\":[112.0,240.0,864.0,333.0],\"page\":1}]", "trust_level": "raw_fact",
      "scope_tag": "public", "header_context": "二乙基次磷酸铝形貌调控及其在阻燃增韧环氧树脂中的应用",
      "body_text": "摘 要: 探讨了不同表面活性剂对二乙基次磷酸铝纳米颗粒形貌、热稳定性及其在环氧树脂(EP)中的应用性能的影响。通过扫描电子显微镜、X射线衍射仪、红外光谱表征和热重分析测试,发现十二烷基苯磺酸钠(SDBS)的加入可以明显改善颗粒的团聚现象,而十六烷基三甲基溴化铵(CTAB)的引入使二乙基次磷酸铝由颗粒状转变为棒状,并提高了其结晶化程度和热稳定性,同时改善了其在EP中的分散性和相容性,这些改变显著提升了EP的力学性能和阻燃性能。结果表明,通过选择合适的表面活性剂,可以调控二乙基次磷酸铝纳米颗粒的形貌和性能,从而优化其在EP中的应用效果。",
      "footnote_text": "", "retrieval_score": 0.6721230745315552, "rerank_score": null, "channels": ["dense"]
    }
  ]
}
```

即使句子里有「机理」，`routing_enabled` 仍是 `false`，`mode` 仍是 `B`，`trigger_reasons` 仍是 `[]`。上面只留了 1 条命中：`rerank_score` 为 `null`，`channels` 只有 `dense`，`retrieval_score` 是稠密相似度。这就是消融开关：`E0`–`E4a` 不会把数字题送进硬门控，因此也不会以 `structured_parse_failed` 拒答。

**结构体透传，句子本身不是筛选句。** `按结构化条件筛选 PA66` 没有比较符，单靠这句话会是 Mode B；因为带了 `structured_query` 且路由开着，实际是 Mode A，原因码只有 `explicit_structured_query`。

```json
{
  "query": "按结构化条件筛选 PA66", "fetch_mode_a_supplementary_context": false, "top_k": 5,
  "structured_query": {
    "polymer_family": "PA66",
    "predicates": [
      {"property_name_std": "tensile_strength", "comparator": "gte", "value_si": 190.0, "condition_state": "dry", "value_role": "typical_or_nominal", "range_match_policy": "strict_guaranteed"},
      {"property_name_std": "tensile_modulus", "comparator": "gte", "value_si": 10000.0, "condition_state": "dry", "value_role": "typical_or_nominal", "range_match_policy": "strict_guaranteed"}
    ]
  }
}
```

```json
{
  "query": "按结构化条件筛选 PA66",
  "route": {"mode": "A", "triggered_mode_a": true, "trigger_reasons": ["explicit_structured_query"], "has_mechanism_intent": false, "routing_enabled": true},
  "abstained": false, "abstention_reason": null, "experiment_id": null,
  "gated_structured_facts": {
    "abstained": false, "abstention_reason": null, "allow_cross_doc_join": false,
    "cross_document_synthesis_warning": false, "multi_source_values": false,
    "multi_condition_bucket_warning": false,
    "allowed_block_ids": ["doc_ad97454d247b_p1_table_55caaaa3399b", "doc_f58a43e2c572_p1_table_804dadf5d03d"],
    "rows": [
      {
        "prop_id": "mp-0839c00a44b94a3a8217f10f8c37ebe7", "doc_id": "doc_f58a43e2c572", "doc_revision": "v1",
        "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "grade_id": "grade_7d6c27d15628",
        "canonical_grade": "Ultramid A3EG6", "polymer_family": "PA66", "manufacturer": "BASF-Bench",
        "property_category": "Mechanical", "property_name_std": "tensile_strength",
        "property_name_raw": "Tensile Strength", "value_role": "typical", "raw_value_str": "190",
        "raw_unit": "MPa", "value_relation": "exact", "si_lower": 190.0, "si_lower_inclusive": true,
        "si_upper": 190.0, "si_upper_inclusive": true, "is_approximate": false, "si_unit": "MPa",
        "enum_value_std": null, "trust_level": "model_extracted", "review_status": "auto_approved",
        "scope_tag": "public", "match_certainty": "strict_guaranteed", "predicate_idx": 0,
        "conditions": {"test_standard_raw": "ISO 527", "test_standard_family": "ISO 527", "specimen_code": null, "condition_state": "dry", "condition_temp_c": 23.0, "condition_humidity_pct": null, "condition_load_mpa": null, "condition_thickness_mm": null, "condition_frequency_hz": null, "condition_extra_json": {}},
        "citation": {"doc_id": "doc_f58a43e2c572", "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "evidence_quote": "190", "evidence_page": 1, "evidence_bbox": null, "source_row_idx": 1, "source_col_idx": 4, "bound_col_header": "Ultramid A3EG6", "bound_footnote_markers": []}
      }
    ]
  },
  "supplementary_context": [], "mechanism_context": []
}
```

透传响应上面只留了 1 条 `row`。完整结果与 §3.4 一样是 4 行、4 个桶。该请求显式关闭了补充检索，所以 `supplementary_context` 为 `[]`。

#### `RoutedQueryResponse` 与 `RouteDecisionPayload`

| 字段 | 含义 |
| :--- | :--- |
| `query` | 回显问题 |
| `route.mode` | `"A"`、`"B"` 或 `"C"` |
| `route.triggered_mode_a` | 是否命中结构化触发，或被 `structured_query` 强制 |
| `route.trigger_reasons` | 上表四个代码的列表。路由关闭时为 `[]` |
| `route.has_mechanism_intent` | 句子里有没有机理词。PTFE 那句是 `false` |
| `route.routing_enabled` | 总开关。实验组 `E0`–`E4a` 为 `false` |
| `abstained` | 整次回答是否拒答 |
| `abstention_reason` | `null`、`unsupported_polymer_family`、`structured_parse_failed`、`empty_intersection`、`low_relevance`、`no_evidence` |
| `experiment_id` | 不传就是 `null` |
| `gated_structured_facts` | Mode A/C 的门控对象，结构同 3.4。Mode B 或不解析成功时为 `null` |
| `supplementary_context` | Mode A 白名单内的原文块，只供核对，不是第二套数字 |
| `mechanism_context` | Mode B/C 的文献与属性卡 |

`supplementary_context[]` 与 `mechanism_context[]` 的元素是 `EvidenceItemPayload`：

| 字段 | 含义 |
| :--- | :--- |
| `chunk_id` | Milvus 主键。属性卡与原文块不同 |
| `chunk_kind` | `parsed_chunk` 或 `property_card` |
| `block_type` | `text`、`table`、`formula` 等 |
| `evidence_role` | `verified_property_card`、`literature_text`、`raw_table_context` |
| `can_promote_numbers_as_verified_fact` | 仅当角色是 `verified_property_card` 时为 `true` |
| `doc_id` / `block_id` | 回溯用 |
| `doc_type` | `TDS`、`PAPER`、`PATENT` |
| `polymer_family` | 家族 |
| `canonical_grade` | 块上的牌号。论文块经常是 `""` |
| `page_no` | 页码 |
| `bbox_json` | **字符串**形式的框 JSON，不是对象。溯源接口里的 `bbox` 才是解析后的数组 |
| `trust_level` | 文献块实测为 `raw_fact`。不要把它理解成 `expert_verified` |
| `scope_tag` | 可见域 |
| `header_context` | 章节或表题上下文 |
| `body_text` | 送进阅读的正文 |
| `footnote_text` | 脚注；没有则 `""` |
| `retrieval_score` | 粗排分。多路时是 RRF，单路稠密时是相似度 |
| `rerank_score` | V2 基线模型 `qwen3.7-text-rerank` 的 0–1 分（早期历史抓包默认曾使用 `gte-rerank-v2`，仅作兼容/历史说明）。没开精排则 `null` |
| `channels` | 实际命中的通道：`dense`、`bm25`、`exact` 的子集 |

**怎么判断是不是我想要的。**

- 筛选题：`route.mode` 是 `A`，数字只读 `gated_structured_facts`，不要从 `supplementary_context` 里再抄一个数。
- 机理题：`mode` 是 `B`，`gated_structured_facts` 是 `null`，`mechanism_context[].rerank_score` 都应 `≥ 0.25`，且 `can_promote_numbers_as_verified_fact` 对普通段落为 `false`。
- 又要数又要机理：`mode` 是 `C`，两个数组都有东西，而且不要交叉引用。
- 库外低相关：`abstained` 为 `true`，`abstention_reason` 为 `low_relevance`，`mechanism_context` 为 `[]`。没有 Mode A 触发的 PTFE 问句走这条，不走 `unsupported_polymer_family`。
- 34 族之外的筛选题：原因是 `unsupported_polymer_family`，门控对象是 `null`，HTTP 仍是 200。
- 解析失败：原因是 `structured_parse_failed`，门控对象是 `null`。
- 空交集：原因是 `empty_intersection`，门控对象还在，但 `rows` 为空。
- 消融：`experiment_id` 等于你传的值；`E1` 的 `rerank_score` 必须是 `null`。

### 3.6 `POST /api/v1/answer`

**用途。** 在同一次路由结果上给出可读回答。请求模型 `AnswerRequest` 就是 `RoutedQueryRequest`，10 个字段与 §3.5 那张表相同，没有额外键。响应模型是 `AnswerResponse`。它内部先走与 `POST /api/v1/query` 相同的检索，再调用 `synthesize_grounded_answer`。

三种模式：

- **Mode A：** `render_gated_facts_answer` 把门控桶渲染成确定性文本。**0 次**聊天模型。默认开启的声明核查器也不调用。`answer_text` 与 `structured_answer_text` 逐字相同，`mechanism_answer_text` 为 `null`。多牌号时首行是 `comparison_grades=A | B`。每条事实末尾带 `[doc_id|block_id|p.N]`。引用的 `evidence_role` 固定为 `gated_structured_fact`，`verified` 固定为 `true`。
- **Mode B：** 检索未拒答且 `mechanism_context` 非空时，才进入两阶段。阶段 1 是 `dashscope_answer_synthesizer`：`qwen-plus`，`temperature=0`，`prompt_version` 与 `schema_version` 都是 `"answer-v3"`。缓存键是问句与证据通道的哈希；命中本地缓存不再发 HTTP。提示词要求每句事实或因果声明都带行内 `[doc_id|block_id|p.N]`，禁止无引用的总结段，禁止把机理外推到通道里没有写明的材料。阶段 2 是 `dashscope_answer_verifier`：同为 `qwen-plus`、`temperature=0`，`prompt_version` 与 `schema_version` 都是 `"answer-verify-v1"`。缓存键按 `(query, passages, draft)` 另算，与阶段 1 分开。默认 `PolymerKBService(enable_answer_verification=True)` 会在首次需要时构建它。它只在阶段 1 得到非拒答初稿之后运行，逐句审计因果方向、比较级和程度副词、材料归属，以及行内三段坐标，并删改没有依据的句子。本地验真仍要求 `doc_id`、页码一致，并且 `block_id` 相等；属性卡还允许用 `chunk_id` 对上。对上的引用 `verified` 为 `true`，`evidence_role` 抄自命中块（`literature_text`、`verified_property_card` 或 `raw_table_context`）。对不上的是 `evidence_role="unverified"`、`verified=false`。
- **Mode C：** 结构化段仍是确定性渲染，不调用模型。机理段走与 Mode B 相同的两阶段。两段标题分别是 `[Verified Structured Properties]` 和 `[Literature Mechanism Context]`。机理段被拒答或缺失时，不挡住已经放行的数字；`warnings` 追加 `"no_grounded_literature_mechanism"`，机理段正文用 `No grounded literature mechanism was available.`。顶层原因码保持成功，不改成 `insufficient_evidence`。门控上的 `cross_document_synthesis_warning`、`multi_condition_bucket_warning`、`multi_source_values` 也会进入 `warnings`。

拒答句常量是 `ABSTAIN: insufficient evidence in provided context`。检索已经拒答时（含 `unsupported_polymer_family` 与 `low_relevance`），`abstention_reason` 沿用检索原因，`answer_text` 仍是这句，合成器与核查器都不调用。阶段 1 正文里只要出现这句，或正文为空白，整段人话被丢弃：`abstention_reason` 为 `insufficient_evidence`，`citations` 为 `[]`，并且不再调用核查器。阶段 1 写出了坐标但没有一条 `verified: true` 时，原因是 `unverified_citations`，`citations` 保留，同样不调用核查器。核查器把仍有依据的初稿改成拒答句或空白时，结果也是 `insufficient_evidence`，`citations` 为 `[]`。核查器若删掉全部已验真坐标，或自身抛错，则回退阶段 1 已验真初稿，回答保持可交付，HTTP 不会因此变成 500。显式关掉 `enable_answer_verification`，或只注入了合成函数、没有注入核查器时，停在阶段 1。

**方法与路径。** `POST /api/v1/answer`。Body 是 JSON。

#### 样例 1：Mode A，干态 PA66 筛选（真实 HTTP，0 次聊天模型）

```json
{"query": "筛选干态拉伸强度不低于 190 MPa 且拉伸模量不低于 10000 MPa 的 PA66 牌号", "top_k": 5}
```

`answer_text`（`structured_answer_text` 与它逐字相同，这里不贴第二份）：

```text
comparison_grades=Ultramid A3EG6 | Zytel 70G33L
grade=Ultramid A3EG6 property_name_std=tensile_strength
raw_value_str=190 raw_unit=MPa si_lower=190 si_lower_inclusive=true si_upper=190 si_upper_inclusive=true si_unit=MPa value_role=typical trust_level=model_extracted doc_revision=v1 condition_state=dry test_standard_raw=ISO 527 specimen_code=null condition_temp_c=23 condition_humidity_pct=null condition_load_mpa=null condition_thickness_mm=null condition_frequency_hz=null [doc_f58a43e2c572|doc_f58a43e2c572_p1_table_804dadf5d03d|p.1]
grade=Ultramid A3EG6 property_name_std=tensile_modulus
raw_value_str=10200 raw_unit=MPa si_lower=10200 si_lower_inclusive=true si_upper=10200 si_upper_inclusive=true si_unit=MPa value_role=typical trust_level=model_extracted doc_revision=v1 condition_state=dry test_standard_raw=ISO 527 specimen_code=null condition_temp_c=23 condition_humidity_pct=null condition_load_mpa=null condition_thickness_mm=null condition_frequency_hz=null [doc_f58a43e2c572|doc_f58a43e2c572_p1_table_804dadf5d03d|p.1]
grade=Zytel 70G33L property_name_std=tensile_strength
raw_value_str=195 raw_unit=MPa si_lower=195 si_lower_inclusive=true si_upper=195 si_upper_inclusive=true si_unit=MPa value_role=typical trust_level=model_extracted doc_revision=v1 condition_state=dry test_standard_raw=ISO 527-2/1A specimen_code=1A condition_temp_c=23 condition_humidity_pct=null condition_load_mpa=null condition_thickness_mm=null condition_frequency_hz=null [doc_ad97454d247b|doc_ad97454d247b_p1_table_55caaaa3399b|p.1]
grade=Zytel 70G33L property_name_std=tensile_modulus
raw_value_str=10500 raw_unit=MPa si_lower=10500 si_lower_inclusive=true si_upper=10500 si_upper_inclusive=true si_unit=MPa value_role=typical trust_level=model_extracted doc_revision=v1 condition_state=dry test_standard_raw=ISO 527-2/1A specimen_code=1A condition_temp_c=23 condition_humidity_pct=null condition_load_mpa=null condition_thickness_mm=null condition_frequency_hz=null [doc_ad97454d247b|doc_ad97454d247b_p1_table_55caaaa3399b|p.1]
```

```json
{
  "route": {"mode": "A", "triggered_mode_a": true, "trigger_reasons": ["comparator_or_range", "value_with_unit_or_enum", "grade_filter_or_lookup"], "has_mechanism_intent": false, "routing_enabled": true},
  "abstained": false, "abstention_reason": null, "mechanism_answer_text": null, "warnings": [],
  "citations": [
    {"doc_id": "doc_f58a43e2c572", "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "page_no": 1, "evidence_role": "gated_structured_fact", "verified": true},
    {"doc_id": "doc_f58a43e2c572", "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "page_no": 1, "evidence_role": "gated_structured_fact", "verified": true},
    {"doc_id": "doc_ad97454d247b", "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b", "page_no": 1, "evidence_role": "gated_structured_fact", "verified": true},
    {"doc_id": "doc_ad97454d247b", "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b", "page_no": 1, "evidence_role": "gated_structured_fact", "verified": true}
  ]
}
```

上面的 JSON 是节选，没有重复 `answer_text`。同一次 `query_response` 的摘要是：`abstained` 为 `false`，`experiment_id` 为 `null`，门控 4 行，补充块 2 条，机理块 0 条。完整对象与 §3.5 的 `RoutedQueryResponse` 相同。4 条引用都是 `gated_structured_fact` 且 `verified` 为 `true`。两张表各被两条物性共用。

#### 样例 2：Mode B，冻结机理问句，`top_k: 3`（真实 HTTP）

```json
{"query": "十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？", "top_k": 3}
```

```json
{
  "route": {"mode": "B", "triggered_mode_a": false, "trigger_reasons": [], "has_mechanism_intent": true, "routing_enabled": true},
  "abstained": true, "abstention_reason": "insufficient_evidence",
  "answer_text": "ABSTAIN: insufficient evidence in provided context",
  "structured_answer_text": null, "mechanism_answer_text": null, "citations": [], "warnings": []
}
```

上面是节选。同一次 `query_response` 本身没有拒答（`abstained` 为 `false`，`experiment_id` 为 `null`），`mechanism_context` 有 3 条，三条都是 `literature_text`，`doc_id` 为 `doc_44f9075302d6`，块 id 为 `doc_44f9075302d6_p1_text_6f2418a6b41e`（第 1 页）、`doc_44f9075302d6_p4_text_c4db22a34e96`（第 4 页）、`doc_44f9075302d6_p3_text_200499aa127b`（第 3 页）。阶段 1 或核查器 `answer-verify-v1` 只要写出精确拒答句，接口都会把整段人话和坐标一起丢掉。外层字段相同，不能从这次响应里分辨是哪一阶段写的拒答句。这次响应的 `citations` 是 `[]`，不能把它读成 `verified: true`。

验真通过时单条引用的形状（源码规则，不是上面这次的 `citations`）如下。`evidence_role` 来自命中块：

```json
{"doc_id": "doc_44f9075302d6", "block_id": "doc_44f9075302d6_p1_text_6f2418a6b41e", "page_no": 1, "evidence_role": "literature_text", "verified": true}
```

#### 样例 3：库外 PTFE（真实 HTTP，未调用合成器）

「什么关系」不触发机理词，`has_mechanism_intent` 为 `false`，但没有 Mode A 信号，路由仍是 B。精排没有留下通道，`query_response.mechanism_context` 为 `[]`，`query_response.abstained` 为 `true`，于是直接拒答，原因是检索侧的 `low_relevance`。合成器没有被调用。

```json
{"query": "PTFE 涂层的低摩擦系数与氟碳链结构有什么关系？", "top_k": 5}
```

```json
{
  "route": {"mode": "B", "triggered_mode_a": false, "trigger_reasons": [], "has_mechanism_intent": false, "routing_enabled": true},
  "abstained": true, "abstention_reason": "low_relevance",
  "answer_text": "ABSTAIN: insufficient evidence in provided context",
  "structured_answer_text": null, "mechanism_answer_text": null, "citations": [], "warnings": []
}
```

#### `AnswerResponse` 的 10 个字段

| 字段 | 类型 | 含义 |
| :--- | :--- | :--- |
| `query` | string | 原问句 |
| `route` | `RouteDecisionPayload` | 与 §3.5 相同的五元组：`mode`、`triggered_mode_a`、`trigger_reasons`、`has_mechanism_intent`、`routing_enabled` |
| `abstained` | bool | 这次回答是否不可交付 |
| `abstention_reason` | string 或 null | 检索侧 5 个原因（见 §3.5），或回答侧额外的 `insufficient_evidence` / `unverified_citations`。成功时为 `null` |
| `answer_text` | string | 给调用方读的正文。拒答时恒为上面那句 `ABSTAIN:` |
| `structured_answer_text` | string 或 null | Mode A/C 的确定性结构化段。Mode B 或拒答时为 `null` |
| `mechanism_answer_text` | string 或 null | Mode B/C 验真通过的机理段。没有接地机理或已拒答时为 `null` |
| `citations` | `AnswerCitationPayload[]` | 正文里出现过、并经过坐标核对的引用。`insufficient_evidence` 时被清空 |
| `warnings` | string[] | 门控告警名，以及 Mode C 的 `no_grounded_literature_mechanism` |
| `query_response` | `RoutedQueryResponse` | 同一次检索的完整结果。结构同 §3.5，上面的样例只给了摘要 |

#### `AnswerCitationPayload` 的 5 个字段

| 字段 | 类型 | 含义 |
| :--- | :--- | :--- |
| `doc_id` | string | 文档 id |
| `block_id` | string | 块 id。属性卡验真时模型也可能写了 `chunk_id`，对上后这里仍记下模型写出的那一段 |
| `page_no` | int | 页码。Mode A 没有页码时写成 `0` |
| `evidence_role` | string | `gated_structured_fact`（Mode A）、`literature_text`、`verified_property_card`、`raw_table_context`，或对不上的 `unverified` |
| `verified` | bool | 是否对上本次检索到的证据。默认模型是 `true`，对不上时显式为 `false` |

**怎么判断是不是我想要的。**

- Mode A 成功：`abstained` 为 `false`，两个正文字段相同，每条 `citations[].verified` 都是 `true`，角色都是 `gated_structured_fact`，`warnings` 为空或只是门控告警名。
- Mode B 成功：`mechanism_answer_text` 与 `answer_text` 相同，引用都在本次 `mechanism_context` 里，且至少有一条 `verified: true`。`raw_table_context` 即使验真通过，数字仍不能升格成筛选结论。
- Mode C：正文同时有两个标题。结构化段可以独立成立。`warnings` 含 `no_grounded_literature_mechanism` 时，只交付数字，不要补写机理。
- `insufficient_evidence`：阶段 1 或核查器的正文含拒答句，或为空白。`citations` 必须是 `[]`。不要把被丢弃的半段当答案。Mode C 若只是机理段被核查器拒掉，顶层仍交付数字，并带 `no_grounded_literature_mechanism`。
- `unverified_citations`：阶段 1 写出了坐标但没有一条验过。回答不可用，`citations` 还在，便于核对哪一条是假的。核查器不会在已有验真初稿上改出这个原因码；它删光坐标或抛错时回退初稿。
- `low_relevance`、`unsupported_polymer_family` 等检索原因：`query_response.abstained` 也是 `true`，合成器与核查器都没有被调用。

### 3.7 `POST /api/v1/search/literature`

**用途。** 显式 Mode B。**不运行三模式路由**，所以一句带数字的筛选题也会被当成文献检索，不会进硬门控。和 `POST /api/v1/query` 的差别是：这里没有 `route`，结果在 `results` 而不是 `mechanism_context`；可以按 `polymer_family`、`doc_type`、`grade` 过滤；`include_property_cards` 默认 `true`。

`grade` 过滤的是 Milvus 里的 `canonical_grade`。`experiment_id` 在 HTTP 模型里存在，默认 `null`（生产通道）。MCP 的同名工具**没有**这个参数。

**方法与路径。** `POST /api/v1/search/literature`

| 字段 | 类型 | 必填 | 默认 | 约束 | 含义 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `query` | string | 必填 | 无 |  | 检索句 |
| `caller_scope_filter` | string | 可选 | `"public"` |  | 可见域 |
| `polymer_family` | string 或 null | 可选 | `null` | 34 个代码，见 §3.3 | `null` 不加家族条件 |
| `doc_type` | string 或 null | 可选 | `null` | `TDS` `PAPER` `PATENT` | 文档类型 |
| `grade` | string 或 null | 可选 | `null` |  | 映射到 `canonical_grade`。空白字符串当成没传 |
| `include_property_cards` | bool | 可选 | `true` |  | `false` 时只查 `parsed_chunk` |
| `top_k` | integer | 可选 | `5` | `1`–`50` | 最终条数 |
| `experiment_id` | 字符串或 null | 可选 | `null` | 同上 7 个代码 | 只影响通道开关。服务层会把 `enable_mode_a_routing` 固定为 `false`，因为这条路径本来就不路由 |

```json
{"query": "十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？", "polymer_family": "EPOXY", "doc_type": "PAPER", "include_property_cards": true, "top_k": 3}
```

```powershell
$body = @'
{"query":"十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？","polymer_family":"EPOXY","doc_type":"PAPER","include_property_cards":true,"top_k":3}
'@
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/api/v1/search/literature -ContentType "application/json; charset=utf-8" -Body ([Text.Encoding]::UTF8.GetBytes($body))
```

```powershell
curl.exe -s -X POST http://127.0.0.1:8000/api/v1/search/literature -H "Content-Type: application/json; charset=utf-8" --data-binary "@lit.json"
```

```json
{
  "query": "十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？", "abstained": false, "abstention_reason": null,
  "experiment_id": null,
  "results": [
    {
      "chunk_id": "doc_44f9075302d6_p1_text_6f2418a6b41e", "chunk_kind": "parsed_chunk", "block_type": "text",
      "evidence_role": "literature_text", "can_promote_numbers_as_verified_fact": false,
      "doc_id": "doc_44f9075302d6", "block_id": "doc_44f9075302d6_p1_text_6f2418a6b41e", "doc_type": "PAPER",
      "polymer_family": "EPOXY", "canonical_grade": "", "page_no": 1,
      "bbox_json": "[{\"coords\":[112.0,240.0,864.0,333.0],\"page\":1}]", "trust_level": "raw_fact",
      "scope_tag": "public", "header_context": "二乙基次磷酸铝形貌调控及其在阻燃增韧环氧树脂中的应用",
      "body_text": "摘 要: 探讨了不同表面活性剂对二乙基次磷酸铝纳米颗粒形貌、热稳定性及其在环氧树脂(EP)中的应用性能的影响。通过扫描电子显微镜、X射线衍射仪、红外光谱表征和热重分析测试,发现十二烷基苯磺酸钠(SDBS)的加入可以明显改善颗粒的团聚现象,而十六烷基三甲基溴化铵(CTAB)的引入使二乙基次磷酸铝由颗粒状转变为棒状,并提高了其结晶化程度和热稳定性,同时改善了其在EP中的分散性和相容性,这些改变显著提升了EP的力学性能和阻燃性能。结果表明,通过选择合适的表面活性剂,可以调控二乙基次磷酸铝纳米颗粒的形貌和性能,从而优化其在EP中的应用效果。",
      "footnote_text": "", "retrieval_score": 0.032786883413791656, "rerank_score": 0.737208048844694,
      "channels": ["dense", "bm25"]
    }
  ]
}
```

完整 `top_k=3` 时前三条与场景 2 相同，且都是 `PAPER` + `EPOXY`。上面只留第 1 条。角色全是 `literature_text`，`can_promote_numbers_as_verified_fact` 全是 `false`。

| 字段 | 含义 |
| :--- | :--- |
| `query` | 回显 |
| `abstained` | 没有命中，或精排后为空，或最高精排分 `< 0.25` |
| `abstention_reason` | `no_evidence`（一路都没有，或精排返回空）或 `low_relevance`（有候选但最高分不够）。成功为 `null` |
| `experiment_id` | 回显。不传为 `null` |
| `results` | `EvidenceItemPayload` 数组，字段与 3.5 那张表一一对应，没有额外的键 |

`evidence_role` 三种：

| 值 | 何时出现 | `can_promote_numbers_as_verified_fact` |
| :--- | :--- | :--- |
| `verified_property_card` | `chunk_kind == property_card` | `true`。只有这种可以把数字当成已审核事实 |
| `literature_text` | 其他非表格块 | `false` |
| `raw_table_context` | `block_type == table` | `false`。表里的对照牌号和未审核 `±` 都不能当筛选结论 |

安全锁是硬编码的：`can_promote_numbers_as_verified_fact = (evidence_role == "verified_property_card")`。调用方不要自行改判。

Top-K 之前的 `is_literature_noise_hit` 与 §3.5 相同：中文参考文献、基金、作者简介、关键词，以及英文 `Received: … Accepted:`、ORCID、通讯作者、版权声明和孤立图表题注会被丢掉。属性卡与 `block_type` 为 `table` 的块保留。`experiment_id` 为 `E0` 时关闭这道过滤。

**怎么判断是不是我想要的。**

- 你要的是论文段落：角色是 `literature_text`，锁是 `false`，精排分 `≥ 0.25`。
- 你要的是可引用数字：角色必须是 `verified_property_card` 且锁为 `true`。否则回到 `POST /api/v1/query/properties`。
- 过滤了 `polymer_family` / `doc_type` 之后，每一条的对应字段都应一致。
- `abstained: true` 且原因是 `low_relevance` 时，`results` 必须是 `[]`。不要把阈值以下的段落展示给用户。

### 3.8 `GET /api/v1/evidence/{block_id}`

**用途。** 按块打开原文，可选再挂一条物性。只读 PostgreSQL。不调百炼。

- 块不存在，或块的 `scope_tag` 不等于 `caller_scope_filter`：HTTP **404**，正文仍是 `EvidenceSourceResponse`，`found: false`，`reason: "not_found_or_out_of_scope"`。
- 块在域内、不传 `prop_id`：返回全文 / 表网格，`property_fact` 与 `property_audit` 都是 `null`。
- `prop_id` 在 `v_searchable_properties` 里，且属于这块、这个域：`property_fact` 有值。这条事实是直接读出的，`match_certainty` 固定写成 `strict_guaranteed`，`predicate_idx` 固定 `0`，**不代表**它通过了某次数值比较。
- `prop_id` 在这块上，但不在放行视图里（例如 `pending_review` 的 `±` 行）：`property_fact` 为 `null`，`property_audit` 有审计字段。
- `prop_id` 根本不属于这块：HTTP 200，`found: true`，fact 和 audit 都是 `null`。不要把这种情况当成 404。

**方法与路径。** `GET /api/v1/evidence/{block_id}`

| 位置 | 名字 | 类型 | 必填 | 默认 | 含义 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Path | `block_id` | string | 必填 | 无 | 解析块主键 |
| Query | `prop_id` | string 或省略 | 可选 | 不挂物性 | 必须属于这块才有 fact 或 audit |
| Query | `caller_scope_filter` | string | 可选 | `"public"` | 与 `raw_documents.scope_tag` 精确相等 |

**情况 1：只传 `block_id`（论文摘要，无物性）。**

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/evidence/doc_44f9075302d6_p1_text_6f2418a6b41e"
```

```powershell
curl.exe -s "http://127.0.0.1:8000/api/v1/evidence/doc_44f9075302d6_p1_text_6f2418a6b41e"
```

```json
{
  "found": true, "reason": null, "block_id": "doc_44f9075302d6_p1_text_6f2418a6b41e",
  "doc_id": "doc_44f9075302d6", "doc_revision": "2026-02", "is_latest_revision": true, "doc_type": "PAPER",
  "polymer_family": "EPOXY", "manufacturer": null, "scope_tag": "public",
  "file_name": "004_中国塑料_2026_二乙基次磷酸铝形貌调控及其在阻燃增韧环氧树脂中的应用.pdf", "source_url": null,
  "parser_fingerprint": "vlm:6fd2ddde", "parse_status": "ready_for_index", "is_active_parse": true, "page_no": 1,
  "page_span": [1], "block_type": "text", "section_path": "二乙基次磷酸铝形貌调控及其在阻燃增韧环氧树脂中的应用",
  "bbox": [{"page": 1, "coords": [112.0, 240.0, 864.0, 333.0]}],
  "content_text": "摘 要: 探讨了不同表面活性剂对二乙基次磷酸铝纳米颗粒形貌、热稳定性及其在环氧树脂(EP)中的应用性能的影响。通过扫描电子显微镜、X射线衍射仪、红外光谱表征和热重分析测试,发现十二烷基苯磺酸钠(SDBS)的加入可以明显改善颗粒的团聚现象,而十六烷基三甲基溴化铵(CTAB)的引入使二乙基次磷酸铝由颗粒状转变为棒状,并提高了其结晶化程度和热稳定性,同时改善了其在EP中的分散性和相容性,这些改变显著提升了EP的力学性能和阻燃性能。结果表明,通过选择合适的表面活性剂,可以调控二乙基次磷酸铝纳米颗粒的形貌和性能,从而优化其在EP中的应用效果。",
  "content_html": null, "content_latex": null, "table_grid_json": null, "linked_footnote_ids": [],
  "linked_footnote_text": null, "is_cross_page_merged": false, "merge_audit_json": null, "property_fact": null,
  "property_audit": null
}
```

**情况 1 的放行物性。** 同一接口加上放行的 `prop_id`，返回表网格和 `property_fact`。这是 `Zytel 70G33L` 干态拉伸 195 MPa。

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/evidence/doc_ad97454d247b_p1_table_55caaaa3399b?prop_id=mp-4d8571d12bb643fa80884124cd17ce93"
```

```json
{
  "found": true, "reason": null, "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b",
  "doc_id": "doc_ad97454d247b", "doc_revision": "v1", "is_latest_revision": true, "doc_type": "TDS",
  "polymer_family": "PA66", "manufacturer": "Celanese-Bench", "scope_tag": "public",
  "file_name": "tds_pa66_zytel_70g33l.pdf", "source_url": null, "parser_fingerprint": "vlm:bef2c7d9",
  "parse_status": "ready_for_index", "is_active_parse": true, "page_no": 1, "page_span": [1],
  "block_type": "table", "section_path": "Open Benchmark TDS — Zytel 70G33L",
  "bbox": [{"page": 1, "coords": [73.0, 145.0, 959.0, 304.0]}],
  "content_text": "Property | Test Standard | Condition | Zytel 70G33L | Zytel 70G30HSL | Unit\nTensile Strength; ISO 527-2/1A; Dry; 23 °C | ISO 527-2/1A | Dry, 23 °C 1) | 195 | 180 | MPa\nTensile Strength; ISO 527-2/1A; Conditioned; 23 °C; 50% RH | ISO 527-2/1A | Conditioned, 23 °C, 50% RH 2) | 135 | 122 | MPa\nTensile Modulus; ISO 527-2/1A; Dry; 23 °C | ISO 527-2/1A | Dry, 23 °C 1) | 10500 | 9600 | MPa\nTensile Modulus; ISO 527-2/1A; Conditioned; 23 °C; 50% RH | ISO 527-2/1A | Conditioned, 23 °C, 50% RH 2) | 7200 | 6500 | MPa\nCharpy Notched Impact; ISO 179/1eA; Dry; 23 °C | ISO 179/1eA | Dry, 23 °C 1) | 13.5 | 11.5 | kJ/m2",
  "content_html": "<table><tr><td>Property</td><td>Test Standard</td><td>Condition</td><td>Zytel 70G33L</td><td>Zytel 70G30HSL</td><td>Unit</td></tr><tr><td>Tensile Strength; ISO 527-2/1A; Dry; 23 °C</td><td>ISO 527-2/1A</td><td>Dry, 23 °C 1)</td><td>195</td><td>180</td><td>MPa</td></tr><tr><td>Tensile Strength; ISO 527-2/1A; Conditioned; 23 °C; 50% RH</td><td>ISO 527-2/1A</td><td>Conditioned, 23 °C, 50% RH 2)</td><td>135</td><td>122</td><td>MPa</td></tr><tr><td>Tensile Modulus; ISO 527-2/1A; Dry; 23 °C</td><td>ISO 527-2/1A</td><td>Dry, 23 °C 1)</td><td>10500</td><td>9600</td><td>MPa</td></tr><tr><td>Tensile Modulus; ISO 527-2/1A; Conditioned; 23 °C; 50% RH</td><td>ISO 527-2/1A</td><td>Conditioned, 23 °C, 50% RH 2)</td><td>7200</td><td>6500</td><td>MPa</td></tr><tr><td>Charpy Notched Impact; ISO 179/1eA; Dry; 23 °C</td><td>ISO 179/1eA</td><td>Dry, 23 °C 1)</td><td>13.5</td><td>11.5</td><td>kJ/m2</td></tr></table>",
  "content_latex": null,
  "table_grid_json": {
    "cells": [
      [
        {"text": "Property", "col_headers": ["Property"], "row_headers": [], "footnote_markers": []},
        {"text": "Test Standard", "col_headers": ["Test Standard"], "row_headers": [], "footnote_markers": []},
        {"text": "Condition", "col_headers": ["Condition"], "row_headers": [], "footnote_markers": []},
        {"text": "Zytel 70G33L", "col_headers": ["Zytel 70G33L"], "row_headers": [], "footnote_markers": []},
        {"text": "Zytel 70G30HSL", "col_headers": ["Zytel 70G30HSL"], "row_headers": [], "footnote_markers": []},
        {"text": "Unit", "col_headers": ["Unit"], "row_headers": [], "footnote_markers": []}
      ],
      [
        {"text": "Tensile Strength; ISO 527-2/1A; Dry; 23 °C", "col_headers": ["Property"], "row_headers": [], "footnote_markers": []},
        {"text": "ISO 527-2/1A", "col_headers": ["Test Standard"], "row_headers": ["Tensile Strength; ISO 527-2/1A; Dry; 23 °C", "MPa"], "footnote_markers": []},
        {"text": "Dry, 23 °C 1)", "col_headers": ["Condition"], "row_headers": ["Tensile Strength; ISO 527-2/1A; Dry; 23 °C", "MPa"], "footnote_markers": ["1"]},
        {"text": "195", "col_headers": ["Zytel 70G33L"], "row_headers": ["Tensile Strength; ISO 527-2/1A; Dry; 23 °C", "MPa"], "footnote_markers": []},
        {"text": "180", "col_headers": ["Zytel 70G30HSL"], "row_headers": ["Tensile Strength; ISO 527-2/1A; Dry; 23 °C", "MPa"], "footnote_markers": []},
        {"text": "MPa", "col_headers": ["Unit"], "row_headers": ["Tensile Strength; ISO 527-2/1A; Dry; 23 °C"], "footnote_markers": []}
      ]
    ],
    "num_cols": 6, "num_rows": 6, "footnote_map": {"1": "1) Dry as molded, 23 °C"}, "has_valid_header": true,
    "header_row_count": 1
  },
  "linked_footnote_ids": ["doc_ad97454d247b_p1_footnote_570384720eb1"],
  "linked_footnote_text": "1) Dry as molded, 23 °C", "is_cross_page_merged": false, "merge_audit_json": null,
  "property_fact": {
    "prop_id": "mp-4d8571d12bb643fa80884124cd17ce93", "doc_id": "doc_ad97454d247b", "doc_revision": "v1",
    "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b", "grade_id": "grade_e81715b8f1db",
    "canonical_grade": "Zytel 70G33L", "polymer_family": "PA66", "manufacturer": "Celanese-Bench",
    "property_category": "Mechanical", "property_name_std": "tensile_strength",
    "property_name_raw": "Tensile Strength", "value_role": "typical", "raw_value_str": "195", "raw_unit": "MPa",
    "value_relation": "exact", "si_lower": 195.0, "si_lower_inclusive": true, "si_upper": 195.0,
    "si_upper_inclusive": true, "is_approximate": false, "si_unit": "MPa", "enum_value_std": null,
    "trust_level": "model_extracted", "review_status": "auto_approved", "scope_tag": "public",
    "match_certainty": "strict_guaranteed", "predicate_idx": 0,
    "conditions": {"test_standard_raw": "ISO 527-2/1A", "test_standard_family": "ISO 527", "specimen_code": "1A", "condition_state": "dry", "condition_temp_c": 23.0, "condition_humidity_pct": null, "condition_load_mpa": null, "condition_thickness_mm": null, "condition_frequency_hz": null, "condition_extra_json": {}},
    "citation": {"doc_id": "doc_ad97454d247b", "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b", "evidence_quote": "195", "evidence_page": 1, "evidence_bbox": null, "source_row_idx": 1, "source_col_idx": 3, "bound_col_header": "Zytel 70G33L", "bound_footnote_markers": []}
  },
  "property_audit": null
}
```

**情况 2：未放行的 `±` 行。** `Zytel 70G33L` 的弯曲强度原文是 `275 ± 10`，`review_status` 为 `pending_review`。没有 `property_fact`。

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/evidence/doc_ad97454d247b_p2_table_b3829913325e?prop_id=mp-2e1d1b765e974a519ffdb6678a2c5ee8"
```

```json
{
  "found": true, "reason": null, "block_id": "doc_ad97454d247b_p2_table_b3829913325e",
  "doc_id": "doc_ad97454d247b", "doc_revision": "v1", "is_latest_revision": true, "doc_type": "TDS",
  "polymer_family": "PA66", "manufacturer": "Celanese-Bench", "scope_tag": "public",
  "file_name": "tds_pa66_zytel_70g33l.pdf", "source_url": null, "parser_fingerprint": "vlm:bef2c7d9",
  "parse_status": "ready_for_index", "is_active_parse": true, "page_no": 2, "page_span": [2],
  "block_type": "table", "section_path": "Open Benchmark TDS — Zytel 70G33L",
  "bbox": [{"page": 2, "coords": [75.0, 217.0, 959.0, 262.0]}],
  "content_text": "Property | Test Standard | Condition | Zytel 70G33L | Zytel 70G30HSL | Unit\nFlexural Strength; ISO 178; Dry; 23 °C | ISO 178 | Dry, 23 °C | 275 ± 10 | 260 ± 8 | MPa",
  "content_html": "<table><tr><td>Property</td><td>Test Standard</td><td>Condition</td><td>Zytel 70G33L</td><td>Zytel 70G30HSL</td><td>Unit</td></tr><tr><td>Flexural Strength; ISO 178; Dry; 23 °C</td><td>ISO 178</td><td>Dry, 23 °C</td><td>275 ± 10</td><td>260 ± 8</td><td>MPa</td></tr></table>",
  "content_latex": null,
  "table_grid_json": {
    "cells": [
      [
        {"text": "Property", "col_headers": ["Property"], "row_headers": [], "footnote_markers": []},
        {"text": "Test Standard", "col_headers": ["Test Standard"], "row_headers": [], "footnote_markers": []},
        {"text": "Condition", "col_headers": ["Condition"], "row_headers": [], "footnote_markers": []},
        {"text": "Zytel 70G33L", "col_headers": ["Zytel 70G33L"], "row_headers": [], "footnote_markers": []},
        {"text": "Zytel 70G30HSL", "col_headers": ["Zytel 70G30HSL"], "row_headers": [], "footnote_markers": []},
        {"text": "Unit", "col_headers": ["Unit"], "row_headers": [], "footnote_markers": []}
      ],
      [
        {"text": "Flexural Strength; ISO 178; Dry; 23 °C", "col_headers": ["Property"], "row_headers": [], "footnote_markers": []},
        {"text": "ISO 178", "col_headers": ["Test Standard"], "row_headers": ["Flexural Strength; ISO 178; Dry; 23 °C", "MPa"], "footnote_markers": []},
        {"text": "Dry, 23 °C", "col_headers": ["Condition"], "row_headers": ["Flexural Strength; ISO 178; Dry; 23 °C", "MPa"], "footnote_markers": []},
        {"text": "275 ± 10", "col_headers": ["Zytel 70G33L"], "row_headers": ["Flexural Strength; ISO 178; Dry; 23 °C", "MPa"], "footnote_markers": []},
        {"text": "260 ± 8", "col_headers": ["Zytel 70G30HSL"], "row_headers": ["Flexural Strength; ISO 178; Dry; 23 °C", "MPa"], "footnote_markers": []},
        {"text": "MPa", "col_headers": ["Unit"], "row_headers": ["Flexural Strength; ISO 178; Dry; 23 °C"], "footnote_markers": []}
      ]
    ],
    "num_cols": 6, "num_rows": 2, "footnote_map": {}, "has_valid_header": true, "header_row_count": 1
  },
  "linked_footnote_ids": [], "linked_footnote_text": null, "is_cross_page_merged": false,
  "merge_audit_json": null, "property_fact": null,
  "property_audit": {"prop_id": "mp-2e1d1b765e974a519ffdb6678a2c5ee8", "review_status": "pending_review", "trust_level": "model_extracted", "conflict_group_id": null, "is_latest_revision": true, "doc_revision": "v1", "value_role": "typical"}
}
```

**情况 3：不存在，HTTP 404。**

```powershell
try { Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/evidence/does-not-exist" } catch { $_.ErrorDetails.Message }
```

```powershell
curl.exe -s -w "`nHTTP:%{http_code}`n" "http://127.0.0.1:8000/api/v1/evidence/does-not-exist"
```

```json
{
  "found": false, "reason": "not_found_or_out_of_scope", "block_id": "does-not-exist", "doc_id": null,
  "doc_revision": null, "is_latest_revision": null, "doc_type": null, "polymer_family": null,
  "manufacturer": null, "scope_tag": null, "file_name": null, "source_url": null, "parser_fingerprint": null,
  "parse_status": null, "is_active_parse": null, "page_no": null, "page_span": [], "block_type": null,
  "section_path": null, "bbox": null, "content_text": null, "content_html": null, "content_latex": null,
  "table_grid_json": null, "linked_footnote_ids": [], "linked_footnote_text": null, "is_cross_page_merged": null,
  "merge_audit_json": null, "property_fact": null, "property_audit": null
}
```

跨域同样是 404。块真实存在，但 `caller_scope_filter=private` 与库里的 `public` 不符：

```powershell
curl.exe -s -w "`nHTTP:%{http_code}`n" -G "http://127.0.0.1:8000/api/v1/evidence/doc_ad97454d247b_p1_table_55caaaa3399b" --data-urlencode "caller_scope_filter=private"
```

```json
{
  "found": false, "reason": "not_found_or_out_of_scope", "block_id": "doc_ad97454d247b_p1_table_55caaaa3399b",
  "doc_id": null, "doc_revision": null, "is_latest_revision": null, "doc_type": null, "polymer_family": null,
  "manufacturer": null, "scope_tag": null, "file_name": null, "source_url": null, "parser_fingerprint": null,
  "parse_status": null, "is_active_parse": null, "page_no": null, "page_span": [], "block_type": null,
  "section_path": null, "bbox": null, "content_text": null, "content_html": null, "content_latex": null,
  "table_grid_json": null, "linked_footnote_ids": [], "linked_footnote_text": null, "is_cross_page_merged": null,
  "merge_audit_json": null, "property_fact": null, "property_audit": null
}
```

`prop_id` 不属于该块时是 200，两个物性键都是 `null`（实测 `mp-does-not-belong` 打在摘要块上）。

#### 块字段

| 字段 | 含义 |
| :--- | :--- |
| `found` | 这块在当前域里是否存在 |
| `reason` | 找不到时为 `not_found_or_out_of_scope`，找到时为 `null` |
| `block_id` | 回显路径参数。404 时也回显你问的那个 id |
| `doc_id` | 文档 id |
| `doc_revision` | 版次，如 `v1` 或 `2026-02` |
| `is_latest_revision` | 是否该修订组的最新版 |
| `doc_type` / `polymer_family` / `manufacturer` | 文档分类 |
| `scope_tag` | 实际域 |
| `file_name` / `source_url` | 文件名与来源 URL。没有 URL 则 `null` |
| `parser_fingerprint` | 解析器指纹，如 `vlm:6fd2ddde` |
| `parse_status` | 实测 `ready_for_index` |
| `is_active_parse` | 是否当前有效解析 |
| `page_no` | 主页码 |
| `page_span` | 跨页页码列表 |
| `block_type` | `text` 或 `table` 等 |
| `section_path` | 章节路径 |
| `bbox` | 找到块时是数组。每个元素是 `page`（页码）和 `coords`（`[x0, y0, x1, y1]` 四个数）。404 时整个键为 `null` |
| `content_text` | 纯文本 |
| `content_html` | 表的 HTML；文本块为 `null` |
| `content_latex` | LaTeX；没有则 `null` |
| `table_grid_json` | 表网格对象；文本块为 `null`。六个键见下一张表 |
| `linked_footnote_ids` | 绑上的脚注 id |
| `linked_footnote_text` | 脚注正文 |
| `is_cross_page_merged` | 是否跨页合并 |
| `merge_audit_json` | 合并审计；没有则 `null` |
| `property_fact` | 放行行。结构同 3.4 的 `GatedPropertyFact`。直接打开时 `match_certainty` 恒为 `strict_guaranteed`，`predicate_idx` 恒为 `0` |
| `property_audit` | 未放行时的审计对象；放行或没问 `prop_id` 时为 `null` |

`table_grid_json` 只在表格块上是对象。结构来自 `src/polymer_kb/ingestion/table_grid.py`，键固定为下面 6 个，不会再多出别的键。`footnote_map` 里的 `"1"` 是脚注标记本身，不是字段名。下文样例的 `cells` 只保留第 0 行（表头）和第 1 行（第一条数据），实际行数看 `num_rows`。

| 字段 | 含义 |
| :--- | :--- |
| `has_valid_header` | 是否识别出可用表头。只有 `true` 才按表头绑列 |
| `header_row_count` | 表头占几行。没有表头时为 `0` |
| `num_rows` | `cells` 的行数 |
| `num_cols` | 列数。空表为 `0` |
| `cells` | 二维数组，先行后列 |
| `cells[][].text` | 这个格子的可见文本 |
| `cells[][].row_headers` | 该格左侧行头，字符串数组 |
| `cells[][].col_headers` | 该格上方列表头，字符串数组 |
| `cells[][].footnote_markers` | 落在该格上的脚注标记 |
| `footnote_map` | 对象。键是标记原文，值是脚注正文。没有脚注时为 `{}` |

`property_audit` 的键是服务层固定写下的这 7 个：

| 字段 | 含义 |
| :--- | :--- |
| `prop_id` | 你问的那一行 |
| `review_status` | 实测 `pending_review` |
| `trust_level` | 实测 `model_extracted` |
| `conflict_group_id` | 冲突组；没有则 `null` |
| `is_latest_revision` | 该物性行是否最新版 |
| `doc_revision` | 文档版次 |
| `value_role` | 实测弯曲强度这行是 `typical` |

**怎么判断是不是我想要的。**

- 只想读原文：`found` 为 `true`，`content_text` 能对上论文或表格，`property_fact` 为 `null`。
- 想引用一个已放行数字：`property_fact.raw_value_str` 与表内单元格一致，`property_audit` 为 `null`。195 MPa 这行应如此。
- 看到 `275 ± 10`：`property_fact` 必须是 `null`，`property_audit.review_status` 为 `pending_review`。若这里出现了 fact，就是把未审行放出来了。
- HTTP 404 且 `reason` 为 `not_found_or_out_of_scope`：id 写错，或域过滤写错。先用默认 `public` 再试。

### 3.9 `GET /api/v1/documents/{doc_id}/revisions`

**用途。** 列出与被问文档同一个 `revision_group_key`、且 `scope_tag` 匹配的全部版次。只读 PostgreSQL。当前冻结库每个组只有 1 个版次，所以 `total_revisions` 为 1；接口本身会在将来有多版时按 `created_at`、`doc_id` 升序返回。

不在域内或不存在：HTTP **404**，正文是 `{"detail":"not_found_or_out_of_scope"}`，**不是** `EvidenceSourceResponse`。

**方法与路径。** `GET /api/v1/documents/{doc_id}/revisions`

| 位置 | 名字 | 类型 | 必填 | 默认 | 含义 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Path | `doc_id` | string | 必填 | 无 | 任一版次的文档 id，不一定要是最新版 |
| Query | `caller_scope_filter` | string | 可选 | `"public"` | 其他域的同组文档会被丢掉；被问的那份若不在域内，整次 404 |

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/documents/doc_ad97454d247b/revisions"
```

```powershell
curl.exe -s "http://127.0.0.1:8000/api/v1/documents/doc_ad97454d247b/revisions"
```

```json
{
  "requested_doc_id": "doc_ad97454d247b", "revision_group_key": "doc_ad97454d247b",
  "latest_doc_id": "doc_ad97454d247b", "total_revisions": 1,
  "revisions": [
    {
      "doc_id": "doc_ad97454d247b", "doc_revision": "v1", "is_latest_revision": true,
      "revision_group_key": "doc_ad97454d247b",
      "sha256": "ad97454d247b6338f270c75bdf9a04e338f0fb7f8a7704abfcb68746e793729e", "doc_type": "TDS",
      "polymer_family": "PA66", "manufacturer": "Celanese-Bench", "scope_tag": "public",
      "file_name": "tds_pa66_zytel_70g33l.pdf", "source_url": null, "parser_fingerprint": "vlm:bef2c7d9",
      "parse_status": "ready_for_index", "created_at": "2026-12-15T11:47:47.344105Z", "active_block_count": 9,
      "total_block_count": 9, "property_status_counts": {"auto_approved": 16, "pending_review": 4}
    }
  ]
}
```

```powershell
curl.exe -s -w "`nHTTP:%{http_code}`n" "http://127.0.0.1:8000/api/v1/documents/does-not-exist/revisions"
```

```json
{"detail": "not_found_or_out_of_scope"}
```

| 字段 | 含义 |
| :--- | :--- |
| `requested_doc_id` | 你问的 id |
| `revision_group_key` | 修订组。本机这条等于 `doc_id` |
| `latest_doc_id` | `is_latest_revision` 为真的最后一条；没有则为 `null` |
| `total_revisions` | `revisions` 的长度 |
| `revisions[].doc_id` | 该版文档 id |
| `revisions[].doc_revision` | 版次标签，实测 `v1` |
| `revisions[].is_latest_revision` | 是否最新 |
| `revisions[].revision_group_key` | 同组键 |
| `revisions[].sha256` | 文件哈希 |
| `revisions[].doc_type` / `polymer_family` / `manufacturer` | 分类 |
| `revisions[].scope_tag` | 域 |
| `revisions[].file_name` / `source_url` | 文件与 URL |
| `revisions[].parser_fingerprint` | 解析器指纹 |
| `revisions[].parse_status` | 实测 `ready_for_index` |
| `revisions[].created_at` | ISO 8601 时间 |
| `revisions[].active_block_count` | `is_active_parse = true` 的块数。实测 Zytel TDS 为 **9** |
| `revisions[].total_block_count` | 全部块数。实测也是 **9** |
| `revisions[].property_status_counts` | 按 `review_status` 计数的对象。实测 `auto_approved: 16`、`pending_review: 4`。键会随状态变化，不是固定枚举表 |

**怎么判断是不是我想要的。**

- 200，`requested_doc_id` 等于路径，`active_block_count ≤ total_block_count`。
- Zytel 这份 TDS：9 个活跃块，16 条自动放行，4 条待审。待审里就包括 `275 ± 10`。
- 404 的正文只有 `detail`，不要按溯源接口去读 `found`。

---

## 第 4 章：FastMCP 全部 4 个工具

四个工具都注册在 `src/polymer_kb/mcp/server.py`。描述字符串与参数 schema 以本机 `list_tools` 为准。返回值和对应 HTTP 200 的 JSON 相同；差别在传输和少数参数。

共同差别：

- 没有 HTTP 状态码。找不到证据时 `get_evidence_source` 仍成功返回，`found: false`。FastAPI 会把同一对象包成 404。
- 校验失败是 MCP 工具错误（客户端看到 `is_error` 或校验异常），不是 HTTP 422。
- `search_literature_evidence` **没有** `experiment_id`。通道就是生产默认（精排开、属性卡开）。HTTP 的文献接口还可以传实验组。
- `query_structured_properties` 的参数是摊平的，不是再包一层 `"body"`。
- `limit` 和 `top_k` 在 MCP schema 里只是整数，没有 HTTP 那道 `1..100` / `1..50`。服务层对 `limit < 1` 会抛 `ValueError`。

### 4.1 `resolve_material_entity`

**用途。** 与 `GET /api/v1/entities/resolve` 相同。论文泛称试样的标准名是 `{标签} [{doc_id}]`。先用本工具取出 `canonical_grade` 与 `grade_id`，再交给 §4.2。裸 `S1` 对不上。`Zytel 70G33L` 与 `EP/10TEOPP` 不改名。详见 §3.3。

| 参数 | 类型 | 必填 | 默认 | 含义 |
| :--- | :--- | :--- | :--- | :--- |
| `query` | string | 是 | 无 | 牌号表面 |
| `polymer_family` | string 或 null | 否 | `null` | 34 个代码，见 §3.3 |
| `manufacturer` | string 或 null | 否 | `null` | 厂商过滤 |
| `limit` | integer | 否 | `10` | 条数。schema 未写上下界 |

```json
{"query": "70G33", "limit": 10}
```

返回就是 `ResolveEntityResponse`。`70G33` 的 `matches` 为 `[]`，与 §3.3 的前缀样例相同。问标准名时返回一条 `exact_canonical`：

```json
{
  "query": "Zytel 70G33L", "polymer_family": null, "manufacturer": null,
  "matches": [
    {
      "grade_id": "grade_e81715b8f1db", "canonical_grade": "Zytel 70G33L", "polymer_family": "PA66",
      "manufacturer": "Celanese-Bench", "base_grade_code": null, "color_variant_code": null,
      "match_kind": "exact_canonical", "matched_text": "Zytel 70G33L", "relations": []
    }
  ]
}
```

字段表见 §3.3。

### 4.2 `query_structured_properties`

**用途。** 与 `POST /api/v1/query/properties` 相同。工具内部把参数装成一个 `MultiPropertyFilterQuery`。HTTP 有 8 个顶层字段；这个 MCP 工具目前只暴露下面 7 个参数，**没有 `grades`**。多牌号对比走 HTTP，或由 Agent 按牌号拆开各调一次。

| 参数 | 类型 | 必填 | 默认 | 含义 |
| :--- | :--- | :--- | :--- | :--- |
| `predicates` | `PropertyPredicate[]` | 否（`grade` 非空时可 `[]`） | `[]` | 当 `grade` 为空时至少 1 条。25 个字段（含 `condition_load_kg` / `condition_direction`）、33 个物性名（由 26 项基础词表向前扩容）、6 个比较符、2 个区间策略、6 个角色、6 个 UL94、5 个默认容差全部同 §3.4 |
| `grade` | string 或 null | 否 | `null` | 牌号。非空时允许 `predicates=[]` 直接查询该牌号全量已收录物性。论文泛称试样用 §3.3 的 `{标签} [{doc_id}]` |
| `polymer_family` | string 或 null | 否 | `null` | 34 个代码，见 §3.3 |
| `manufacturer` | string 或 null | 否 | `null` | 厂商 |
| `allow_cross_doc_join` | bool | 否 | `false` | 跨文档 |
| `caller_scope_filter` | string | 否 | `"public"` | 域 |
| `min_trust_level` | `model_extracted` / `expert_verified` / null | 否 | `null` | 可信等级 |

```json
{
  "polymer_family": "PA66",
  "predicates": [{"property_name_std": "tensile_strength", "comparator": "gte", "value_si": 190, "condition_state": "dry"}]
}
```

返回 `GatedQueryResult`。下面是干态拉伸 ≥ 190 MPa、`polymer_family=PA66` 的节选：顶层标志加 1 条 `row`。完整调用还有其余命中行和 `buckets`，键与 §3.4 相同。

```json
{
  "abstained": false, "abstention_reason": null, "allow_cross_doc_join": false,
  "cross_document_synthesis_warning": false, "multi_source_values": false,
  "multi_condition_bucket_warning": false,
  "allowed_block_ids": ["doc_ad97454d247b_p1_table_55caaaa3399b", "doc_f58a43e2c572_p1_table_804dadf5d03d"],
  "rows": [
    {
      "prop_id": "mp-0839c00a44b94a3a8217f10f8c37ebe7", "doc_id": "doc_f58a43e2c572", "doc_revision": "v1",
      "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "grade_id": "grade_7d6c27d15628",
      "canonical_grade": "Ultramid A3EG6", "polymer_family": "PA66", "manufacturer": "BASF-Bench",
      "property_category": "Mechanical", "property_name_std": "tensile_strength",
      "property_name_raw": "Tensile Strength", "value_role": "typical", "raw_value_str": "190",
      "raw_unit": "MPa", "value_relation": "exact", "si_lower": 190.0, "si_lower_inclusive": true,
      "si_upper": 190.0, "si_upper_inclusive": true, "is_approximate": false, "si_unit": "MPa",
      "enum_value_std": null, "trust_level": "model_extracted", "review_status": "auto_approved",
      "scope_tag": "public", "match_certainty": "strict_guaranteed", "predicate_idx": 0,
      "conditions": {"test_standard_raw": "ISO 527", "test_standard_family": "ISO 527", "specimen_code": null, "condition_state": "dry", "condition_temp_c": 23.0, "condition_humidity_pct": null, "condition_load_mpa": null, "condition_thickness_mm": null, "condition_frequency_hz": null, "condition_extra_json": {}},
      "citation": {"doc_id": "doc_f58a43e2c572", "block_id": "doc_f58a43e2c572_p1_table_804dadf5d03d", "evidence_quote": "190", "evidence_page": 1, "evidence_bbox": null, "source_row_idx": 1, "source_col_idx": 4, "bound_col_header": "Ultramid A3EG6", "bound_footnote_markers": []}
    }
  ]
}
```

不在 33 项词表里的名字，以及 `between` 缺少 `value_si_max`，都会在工具层校验失败。

### 4.3 `search_literature_evidence`

**用途。** 与 `POST /api/v1/search/literature` 相同，但**不能**传 `experiment_id`，也不能改路由开关。原始表格数字保持未验证。

| 参数 | 类型 | 必填 | 默认 | 含义 |
| :--- | :--- | :--- | :--- | :--- |
| `query` | string | 是 | 无 | 检索句 |
| `caller_scope_filter` | string | 否 | `"public"` | 域 |
| `polymer_family` | string 或 null | 否 | `null` | 34 个代码，见 §3.3 |
| `doc_type` | `TDS` / `PAPER` / `PATENT` 或 null | 否 | `null` | 文档类型 |
| `grade` | string 或 null | 否 | `null` | `canonical_grade` 过滤 |
| `include_property_cards` | bool | 否 | `true` | 是否包含属性卡 |
| `top_k` | integer | 否 | `5` | schema 未写 1–50；HTTP 才有这道约束 |

```json
{"query": "十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？", "polymer_family": "EPOXY", "doc_type": "PAPER", "include_property_cards": true, "top_k": 3}
```

返回 `LiteratureSearchResponse`。没有 `experiment_id` 入参，响应里该键为 `null`。下面只留 1 条，用来看安全锁。`top_k=3` 的其余命中见 §3.7。

```json
{
  "query": "十二烷基苯磺酸钠改善团聚以及十六烷基三甲基溴化铵使二乙基次磷酸铝转变为棒状的作用机理是什么？", "abstained": false, "abstention_reason": null,
  "experiment_id": null,
  "results": [
    {
      "chunk_id": "doc_44f9075302d6_p1_text_6f2418a6b41e", "chunk_kind": "parsed_chunk", "block_type": "text",
      "evidence_role": "literature_text", "can_promote_numbers_as_verified_fact": false,
      "doc_id": "doc_44f9075302d6", "block_id": "doc_44f9075302d6_p1_text_6f2418a6b41e", "doc_type": "PAPER",
      "polymer_family": "EPOXY", "canonical_grade": "", "page_no": 1,
      "bbox_json": "[{\"coords\":[112.0,240.0,864.0,333.0],\"page\":1}]", "trust_level": "raw_fact",
      "scope_tag": "public", "header_context": "二乙基次磷酸铝形貌调控及其在阻燃增韧环氧树脂中的应用",
      "body_text": "摘 要: 探讨了不同表面活性剂对二乙基次磷酸铝纳米颗粒形貌、热稳定性及其在环氧树脂(EP)中的应用性能的影响。通过扫描电子显微镜、X射线衍射仪、红外光谱表征和热重分析测试,发现十二烷基苯磺酸钠(SDBS)的加入可以明显改善颗粒的团聚现象,而十六烷基三甲基溴化铵(CTAB)的引入使二乙基次磷酸铝由颗粒状转变为棒状,并提高了其结晶化程度和热稳定性,同时改善了其在EP中的分散性和相容性,这些改变显著提升了EP的力学性能和阻燃性能。结果表明,通过选择合适的表面活性剂,可以调控二乙基次磷酸铝纳米颗粒的形貌和性能,从而优化其在EP中的应用效果。",
      "footnote_text": "", "retrieval_score": 0.032786883413791656, "rerank_score": 0.737208048844694,
      "channels": ["dense", "bm25"]
    }
  ]
}
```

`can_promote_numbers_as_verified_fact` 为 `false` 时，不得把 `body_text` 里的数字说成筛选结论。字段见 §3.7。Top-K 之前的文献去噪与 §3.5、§3.7 相同：中英文论文样板（参考文献、基金、作者简介、关键词、英文收稿日期、ORCID、版权声明、孤立图表题注）不进入结果；属性卡与表格块保留。本工具没有 `experiment_id`，因此这道过滤始终打开。

### 4.4 `get_evidence_source`

**用途。** 与 `GET /api/v1/evidence/{block_id}` 相同。找不到时**不抛 404**，返回 `found: false`。

| 参数 | 类型 | 必填 | 默认 | 含义 |
| :--- | :--- | :--- | :--- | :--- |
| `block_id` | string | 是 | 无 | 块 id |
| `prop_id` | string 或 null | 否 | `null` | 可选物性行 |
| `caller_scope_filter` | string | 否 | `"public"` | 域 |

```json
{"block_id": "does-not-exist"}
```

```json
{"block_id": "doc_ad97454d247b_p2_table_b3829913325e", "prop_id": "mp-2e1d1b765e974a519ffdb6678a2c5ee8"}
```

第二例对应未放行的 `275 ± 10`：`property_fact` 为 `null`，`property_audit.review_status` 为 `pending_review`。字段见 §3.8。

第一例找不到块。MCP 没有 HTTP 404，工具调用成功，正文是：

```json
{
  "found": false, "reason": "not_found_or_out_of_scope", "block_id": "does-not-exist", "doc_id": null,
  "doc_revision": null, "is_latest_revision": null, "doc_type": null, "polymer_family": null,
  "manufacturer": null, "scope_tag": null, "file_name": null, "source_url": null, "parser_fingerprint": null,
  "parse_status": null, "is_active_parse": null, "page_no": null, "page_span": [], "block_type": null,
  "section_path": null, "bbox": null, "content_text": null, "content_html": null, "content_latex": null,
  "table_grid_json": null, "linked_footnote_ids": [], "linked_footnote_text": null, "is_cross_page_merged": null,
  "merge_audit_json": null, "property_fact": null, "property_audit": null
}
```

同一对象在 FastAPI 里会以 HTTP 404 返回。其余键全是 `null` 或空数组，与 §3.8 的 404 正文相同。

### 4.5 端到端四步剧本

用户说：「帮我找干态拉伸至少 190 MPa 的 PA66，并打开原文核对；再解释二乙基次磷酸铝怎么被表面活性剂改成棒状。」

Agent 不要调用一个「总结一切」的工具。按这个顺序：

1. **`resolve_material_entity`**，如果用户点了具体牌号。问 `Zytel 70G33L` 得到 `exact_canonical`；问 `70G33` 得到空列表，这时必须告诉用户没有这个牌号，禁止改去查 `70G33L`。本次剧本的筛选句没有点名单一牌号，这一步可以用来核对厂商字段 `Celanese-Bench`。
2. **`query_structured_properties`**，谓词用 `tensile_strength` / `gte` / `190` / `condition_state=dry` / `polymer_family=PA66`。只把 `rows` 里的牌号和 `raw_value_str` 读给用户，并保留 `citation.block_id` 与 `prop_id`。
3. **`get_evidence_source`**，用上一步的 `block_id` 和 `prop_id`。确认 `property_fact.raw_value_str` 与表格 `content_text` 一致。如果审计对象说 `pending_review`，这句话改口为「库里有未审核的 ± 行，不能当筛选结果」。
4. **`search_literature_evidence`**，用机理问句，`polymer_family=EPOXY`，`doc_type=PAPER`。只用 `rerank_score ≥ 0.25` 且角色为 `literature_text` 的段落解释 SDBS / CTAB。`can_promote_numbers_as_verified_fact` 为 `false`，所以这段解释不能反过去改第 2 步的 MPa 数字。

四步的数字、原文、机理分三个篮子。任何一步 `abstained` 或 `found: false`，就停在该步说明原因，不补写。

---

## 第 5 章：返回结果速读宝典

三秒钟只看这些键。

| 信号 | 看到什么 | 怎么处理 |
| :--- | :--- | :--- |
| `abstained: false` 且 `abstention_reason: null` | 有可交付结果 | 再按模式读对应数组 |
| `abstention_reason: "empty_intersection"` | 硬门控交集为空 | 如实说没有牌号满足。不要放宽条件再偷偷查一次然后当成功 |
| `abstention_reason: "structured_parse_failed"` | 句子像筛选题，但没变成合法结构体（含 33 项以外的未知物性） | 门控对象为 `null`。请用户改写成 33 项词表里的条件，或改走文献工具 |
| `abstention_reason: "unsupported_polymer_family"` | Mode A/C 问句只点到 34 族以外的树脂（如 PVC 筛选） | HTTP 200。门控对象为 `null`。0 次向量、0 次百炼。请改问 §3.3 的 34 族，或改走没有筛选触发的文献检索 |
| `abstention_reason: "no_evidence"` | 过滤后一路都没有，或精排返回空列表 | 放宽过滤或承认库里没有这段文献 |
| `abstention_reason: "low_relevance"` | 精排最高分 `< 0.25` | `mechanism_context` / `results` 必须为空。PTFE 那句就是这个原因 |
| `multi_source_values: true` | 同一条件桶里有多条不同 `prop_id` | 全部列出，不要平均 |
| `multi_condition_bucket_warning: true` | 同一物性命中了至少两个不等价条件（干/湿，或不同厚度、载荷） | 分桶展示。角色不同本身不触发 |
| `cross_document_synthesis_warning: true` | 请求开了 `allow_cross_doc_join` 并且有命中 | 提醒数字可能来自不同文档。空交集时这个键是 `false` |
| `match_certainty: "strict_guaranteed"` | 谓词策略是严格保证 | 可以按「满足门槛」表述 |
| `match_certainty: "possible_overlap"` | 谓词策略是 `overlap_candidate` | 只能说「区间有重叠」，不能说「整段都高于门槛」。直接打开证据时的 fact 恒为 `strict_guaranteed`，那只是查找标记 |
| `evidence_role` + `can_promote_numbers_as_verified_fact` | 三角色见 3.7 | 锁为 `false` 的数字不得进入筛选结论 |
| `retrieval_score` 约 `0.03279` 或上限约 `0.04918` | RRF，`k=60`。两路第 1 是 `2/61`，三路第 1 是 `3/61` | 粗排分小不等于不相关 |
| `rerank_score` 约 `0.74` | 高于 `0.25` | 文献可以展示 |
| `supplementary_context` 里 `rerank_score` 低于 `0.25` | 白名单原表回捞，不过 `low_relevance` 门槛 | 可以打开核对。数字仍只认 `gated_structured_facts`。原表的 `can_promote_numbers_as_verified_fact` 是 `false` |
| `rerank_score: null` 且 `experiment_id: "E1"` | 该组关闭精排，粗排分是稠密相似度（实测约 0.67） | 不要拿 0.67 去和 0.03279 比大小 |
| `experiment_id: null` | 在线默认，开关等于 `E4b`，但键本身不是 `"E4b"` | 正常 |
| `abstention_reason: "insufficient_evidence"` | `POST /api/v1/answer`：阶段 1（`answer-v3`）或核查器（`answer-verify-v1`）的正文含拒答句，或正文为空白 | `citations` 被清空。阶段 1 已是拒答时不会再调用核查器。Mode B 的 `query_response` 仍可能有机理块。Mode C 若只是机理段被核查器拒掉，顶层仍交付数字，并带 `no_grounded_literature_mechanism` |
| 核查器把初稿改成拒答句 | 阶段 2 认为删改之后已经没有通道能支撑的声明 | 顶层变成 `insufficient_evidence`。这不是检索失败，也不是 500。核查器异常，或删光阶段 1 已验真坐标时，回退初稿，回答仍可交付 |
| `abstention_reason: "unverified_citations"` | 阶段 1 初稿写出了 `[doc_id|block_id|p.N]`，但没有一条对上本次证据。此时不调用核查器 | `citations` 保留，且没有 `verified: true`。整段回答不可用。核查器不会在已有验真初稿上改出这个原因码 |
| `warnings` 含 `no_grounded_literature_mechanism` | Mode C 有结构化结果，没有接地机理 | 数字可以展示。不要补写机理 |
| `citations[].verified` | `true` 才表示坐标对上了这次检索 | Mode A 的角色恒为 `gated_structured_fact` |
| `status: "ready"` 或 `"degraded"` | 只出现在 `GET /readyz` | `"degraded"` 的 HTTP 是 503。`/healthz` 的 `ok` 不能代替它 |
| `outbox_pending` | 发件箱里 `status=pending` 的条数 | 完全同步时期望 `0`。非 0 只说明还有待同步事件 |

检索侧 `abstention_reason` 的合法值只有这 5 个：`empty_intersection`、`structured_parse_failed`、`unsupported_polymer_family`、`no_evidence`、`low_relevance`，以及成功时的 `null`。没有 `no_hits`。`POST /api/v1/query` 五者都会出现；`POST /api/v1/search/literature` 只用 `no_evidence` 与 `low_relevance`。`POST /api/v1/answer` 在检索已成功、但合成或核查不能交付时，额外使用 `insufficient_evidence` 与 `unverified_citations`。检索已经拒答时，回答接口沿用检索原因，`answer_text` 仍是 `ABSTAIN: insufficient evidence in provided context`。

---

## 第 6 章：HTTP 状态码与联调排错

| 状态码 | 何时 | 正文形状 |
| :--- | :--- | :--- |
| **200** | 进程正常处理完，包括业务拒答 | 各接口的响应模型。拒答看 `abstained` |
| **404** | 证据块不存在或跨域；文档修订组不存在或跨域 | 证据是完整的 `found: false` 对象。修订接口是 `{"detail":"not_found_or_out_of_scope"}` |
| **422** | Pydantic / FastAPI 校验失败 | `{"detail":[...]}`，每项有 `type`、`loc`、`msg`、`input`，有时还有 `ctx`（如 `{"ge": 1}` 或 `{"error": {}}`） |
| **500** | 未捕获异常。本文没有故意打出 500 | Starlette 默认正文是 `{"detail":"Internal Server Error"}`。具体原因在 uvicorn 日志 |
| **503** | `GET /readyz` 且 `status` 不是 `"ready"` | 仍是 `ReadinessResponse`。最外层异常路径上 `postgres_ok` 与 `index_ok` 为 `false`，`retrieval_backend` 为 `"unknown"`，计数为 `0`，`detail` 已脱敏 |

### 6.1 真实 422

未知物性名（不在 33 项里）：

```json
{
  "detail": [{"type": "value_error", "loc": ["body", "predicates", 0], "msg": "Value error, property_name_std 'not_a_property' is not in PROPERTY_VOCABULARY", "input": {"property_name_std": "not_a_property"}, "ctx": {"error": {}}}]
}
```

`between` 只给了下界：

```json
{
  "detail": [
    {"type": "value_error", "loc": ["body", "predicates", 0], "msg": "Value error, between requires value_si_min and value_si_max", "input": {"property_name_std": "tensile_strength", "comparator": "between", "value_si_min": 190.0}, "ctx": {"error": {}}}
  ]
}
```

`limit=0` 且没给 `query`（一次请求里的两个错误）：

```json
{
  "detail": [
    {"type": "missing", "loc": ["query", "query"], "msg": "Field required", "input": null},
    {"type": "greater_than_equal", "loc": ["query", "limit"], "msg": "Input should be greater than or equal to 1", "input": "0", "ctx": {"ge": 1}}
  ]
}
```

源码里还会返回 422 的情况：`value_si_min > value_si_max`（消息 `value_si_min must be <= value_si_max`）；`gte` 却没有 `value_si`；容差为负数（`condition_temp_tol_c must be >= 0` 等）；`ul94_rating` 的 `enum_value_std` 不是六个等级之一；**在 `grade` 与 `grades` 均为空时** `predicates` 为空数组（提示 `predicates must be non-empty unless grade or grades is specified`）；`top_k` 为 0 或 51。

### 6.2 真实 404

证据 id 不存在、证据跨域、修订 id 不存在，正文见 3.8 与 3.9。MCP 的 `get_evidence_source` 对同一块返回 200 语义的 `found: false`，宿主不要按 HTTP 码分支。

### 6.3 500 与环境

| 日志或现象 | 原因 | 处理 |
| :--- | :--- | :--- |
| `DashScope HTTP 400` 且正文含 `Arrearage` | 百炼账户欠费，或额度不含 `qwen3.7-text-embedding` / `qwen3.7-text-rerank` / `deepseek-v4.1-flash` / `qwen-plus` | 结清后再查。已经落在 `data/llm_cache/` 的问句不会再次扣费。`/healthz` 与硬门控不依赖百炼 |
| `Connection refused` 指向 `5432` | PostgreSQL 容器没起来 | `docker compose ps`，必要时 `docker compose up -d postgres` |
| 连接 Milvus 失败 | `MILVUS_PORT` 与 `MILVUS_URI` 不一致，或容器没有映射到该端口 | 两边写成同一个端口。默认是 `19530`。宿主机端口被占用时改成同一个其他端口（例如 `19531`），然后重启 uvicorn |
| 入库后文献检索一直空 | Outbox 还没刷进 Milvus | `python -m polymer_kb.sync.worker --drain --json`，再 `reconcile --check` |
| 表上有 `275 ± 10` 但筛选没有 | 行在 `pending_review`，视图不放行 | 用证据接口看 `property_audit`，不要改查询去“绕过” |
| 筛选 PVC、PS 等得到 `unsupported_polymer_family` | 问句触发了 Mode A，树脂不在 §3.3 的 34 族 | HTTP 200，门控为 `null`。不是 422，也不是 404。没有筛选触发的库外问句仍可能是 `low_relevance` |
| 机理初稿变成 `insufficient_evidence` | 阶段 2 `answer-verify-v1` 删改后没有支撑声明，或阶段 1 自己写出了拒答句 | HTTP 200。核查器超时或异常时回退阶段 1 已验真初稿，不会把 `POST /api/v1/answer` 打成 500 |
| PowerShell 中文查询 422 或乱码 | `-Body` 用了系统代码页 | 按本文把字符串转成 UTF-8 字节；或把 JSON 存成 UTF-8 文件交给 `curl.exe --data-binary` |
| MCP 客户端显示连不上 URL | 统一网关未开启 `/mcp` 或未带 `X-API-Key` | 若用 HTTP 接入请确认启动命令未传 `--no-mcp` 且地址为 `http://127.0.0.1:8000/mcp`；若用 `stdio` 子进程模式请按第 2.5 节配置 `command` / `args` / `cwd` |

业务拒答不是 500，也不是 404，也不是 422，也不是 503。`unsupported_polymer_family`、`low_relevance`、`empty_intersection`、`structured_parse_failed`、`insufficient_evidence`、`unverified_citations` 都是 HTTP 200。`unsupported_polymer_family` 不是未知物性名那种 422，也不是找不到文档那种 404。声明核查器抛错时回退阶段 1 初稿，不会把 `POST /api/v1/answer` 打成 500。503 只用于 `GET /readyz` 降级。
