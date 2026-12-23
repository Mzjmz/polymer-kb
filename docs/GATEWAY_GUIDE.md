# Polymer-KB 统一公共入口交付与接入指南（Gateway Guide）

> **文档导航**
>
> - 📘 **完整技术手册**：[`../README.md`](../README.md)
> - 📗 **零基础白话版**：[`README_PLAIN.md`](./README_PLAIN.md)
> - 🚀 **FastAPI & FastMCP 实战手册（含抓包示例）**：[`USAGE_GUIDE.md`](./USAGE_GUIDE.md)
> - 🌐 **统一公共入口交付与接入指南（当前文档）**：[`GATEWAY_GUIDE.md`](./GATEWAY_GUIDE.md)
> - 📋 **演进总账与验收记录**：[`OPTIMIZATION_CHANGELOG.md`](./OPTIMIZATION_CHANGELOG.md)

本文档面向部署运维、后端集成、Agent 宿主接入与安全审计人员，完整说明 `polymer-kb` **单端口统一公共入口（Unified Knowledge Gateway，`GW-01..GW-05`）** 的架构拓扑、全生命周期 CLI、认证与作用域隔离、多协议接入、容器与反向代理模板以及运维验收清单。

> **密钥安全声明**：本文所有示例均使用占位符（如 `<YOUR_API_KEY>`），不包含任何真实 API Key 或生产口令。本地开发默认数据库密码仅以 `.env.example` 中的本地占位默认值为准；切勿将真实密钥提交到版本库或写入前端 URL / `localStorage`。

---

## 1. 架构总览（单端口统一公共入口）

通过单一 FastAPI 网关进程（`polymer-kb serve`），`polymer-kb` 在同一个监听端口（默认 `127.0.0.1:8000`）上统一承载四类对外协议，底层全部复用同一个 `PolymerKBService` 与权威运行时容器（`src/polymer_kb/runtime.py`），**零重复 SQL、零绕过硬门控**：

```mermaid
flowchart LR
    subgraph Clients["接入端"]
        Browser["浏览器用户 (Web SPA)"]
        RESTClient["业务系统 / 脚本 (REST)"]
        MCPHost["Cursor / Claude / Agent (MCP)"]
        OAIClient["OpenAI SDK / 聊天前端 (/v1)"]
    end

    subgraph Gateway["单端口统一网关 (polymer-kb serve :8000)"]
        MW["纯 ASGI 治理中间件\nRequest-ID · CORS · API Key/Scope\n限流 · 并发信号量 · 审计日志"]
        SPA["React+TS Web 门户\n/ · /explorer · /catalog · /integrations\n(缺失 web/dist 时自动回退 ui.py)"]
        REST["REST OpenAPI\n/api/v1/* · /docs · /redoc\n/healthz · /readyz"]
        MCP["Streamable HTTP MCP\n/mcp (严格 4 个原子工具)"]
        OAI["可选 OpenAI 兼容层\n/v1/models · /v1/chat/completions\n(默认关闭)"]
    end

    subgraph Backend["统一服务与存储"]
        SVC["PolymerKBService"]
        PG[("PostgreSQL\n结构化事实与审计")]
        MV[("Milvus\n混合向量索引")]
    end

    Browser --> MW
    RESTClient --> MW
    MCPHost --> MW
    OAIClient --> MW
    MW --> SPA
    MW --> REST
    MW --> MCP
    MW --> OAI
    REST --> SVC
    MCP --> SVC
    OAI --> SVC
    SVC --> PG
    SVC --> MV
```

### 1.1 四大协议面一览

| 协议面 | 路径 | 默认状态 | 说明 |
| :--- | :--- | :--- | :--- |
| **现代 Web 门户 SPA** | `/`、`/explorer`、`/catalog`、`/integrations`、`/assets/*` | 开启 | React + TypeScript + Vite 构建（`web/dist`），采用 V3 聚合物材料科技美学，内置 **3 套零蓝可切换色板**：`钛白`（`titanium-kapton`：钛白陶瓷 × 聚酰亚胺熔橙）、`碳纤`（`carbon-copper`：碳纤维黑 × 熔铜激光橙）、`偏光`（`dichroic-quartz`：光学石英 × 偏光干涉紫）。当 `web/dist/index.html` 不存在时自动回退至零依赖内联控制台 `src/polymer_kb/api/ui.py`。HTML 入口响应头为 `Cache-Control: no-cache`，带哈希静态资源为 `public, max-age=31536000, immutable` 并拒绝路径穿越。 |
| **REST OpenAPI** | `/api/v1/*`、`/docs`、`/redoc`、`/openapi.json`、`/healthz`、`/readyz` | 开启 | 保留原有核心查询/证据/版次与课题 Mode D 端点，新增 3 个只读目录发现端点：`/api/v1/catalog/overview`、`/api/v1/catalog/documents`、`/api/v1/catalog/grades`；另有 `GET /healthz`（零 IO 存活探针）与 `GET /readyz`（实查 PG 与索引就绪，降级返回 `503`）。SSE 流式接口（`POST /api/v1/answer/stream`）、工作流接口（`api/workflows.py`）与 Wave 6D 接口（`api/wave6d.py`）以 `include_in_schema=False` 挂载，不污染核心 OpenAPI 契约。 |
| **Streamable HTTP MCP** | `/mcp`（内部通过 `_McpPathNormalizeMiddleware` 将精确 `/mcp` 规范化为 `/mcp/`，避免 `307` 重定向） | 开启（可用 `--no-mcp` 或 `GATEWAY_ENABLE_MCP_HTTP=false` 关闭） | **严格保持 4 个原子工具**（与 `stdio` 共用同一份 `create_mcp_server()`）：`resolve_material_entity`、`query_structured_properties`、`search_literature_evidence`、`get_evidence_source`。不暴露智能路由或自然语言合成工具，防止 Agent 将文献段落数字误当成已审核物性。 |
| **OpenAI 兼容适配器** | `GET /v1/models`、`POST /v1/chat/completions`（`stream=false/true`） | **默认关闭**（需 `--enable-openai-compat` 或 `GATEWAY_ENABLE_OPENAI_COMPAT=true` 开启） | `include_in_schema=False` 注册，不污染 `/openapi.json`。对外暴露模型 ID `polymer-kb`，支持纯文本与多模态 `content` 数组中的 `type: "text"` 片段提取（上限 `4000` 字符）。响应 Markdown 显式保留 `[Mode X]`、`[Abstained: ...]`、`### Structured Facts`、`### Mechanism & Literature Context`（注明文献数字未核验）、`### Warnings` 与 `### Citations`；`usage` 字段固定为 `0` 占位。 |

> **关键说明**：关于 9 个核心 REST 端点与 4 个 MCP 工具的详细字段字典及真实响应抓包，请继续参阅 [`USAGE_GUIDE.md`](./USAGE_GUIDE.md)。

---

## 2. 快速启动与全生命周期 CLI（`polymer-kb`）

项目通过 `pyproject.toml` 注册了统一入口命令 `polymer-kb`（指向 `polymer_kb.cli:main`）。

### 2.1 前端构建与本地启动网关

```powershell
# 1. 构建 React + TS 门户静态资源（产出 web/dist）
cd D:\codeSpace\BigModel\polymer-kb\web
npm ci
npm run build
# 可选校验：npm run typecheck ; npm test

# 2. 回到仓库根目录，启动单端口统一网关（默认绑定 127.0.0.1:8000）
cd D:\codeSpace\BigModel\polymer-kb
polymer-kb serve --profile v1 --host 127.0.0.1 --port 8000
```

若使用虚拟环境未激活时的可执行文件，可将 `polymer-kb` 替换为 `.\.venv\Scripts\polymer-kb.exe`（或 `.\.venv\Scripts\python.exe -m polymer_kb.cli`）。

启动后控制台会打印实际启用的入口：

- `Web UI: http://127.0.0.1:8000/`（含 `/explorer`、`/catalog`、`/integrations`）
- `Swagger: http://127.0.0.1:8000/docs`
- `MCP HTTP: http://127.0.0.1:8000/mcp`（未传 `--no-mcp` 时）
- `OpenAI Compat: http://127.0.0.1:8000/v1`（仅在 `--enable-openai-compat` 或 `GATEWAY_ENABLE_OPENAI_COMPAT=true` 时）

### 2.2 全生命周期子命令速查表

| 类别 | 命令 | 主要参数（均以 `src/polymer_kb/cli.py` 为准） | 用途 |
| :--- | :--- | :--- | :--- |
| **查询** | `polymer-kb ask "<问题>"` | `--profile {v1,stress100}`、`--db-name`、`--collection`、`--direct`、`--no-verify`、`--experiment-id {E0,E1,E2a,E2b,E3,E4a,E4b}`、`--scope`、`--cross-doc`、`--top-k`、`--json` | 单次只读问答并退出 |
| **查询** | `polymer-kb chat` | 同 `ask`（无 `--json`） | 只读交互式 REPL（内置 `/help`、`/profile`、`/status`、`/evidence <block_id>`、`/reset`、`/clear`、`/quit`、`/exit`；保留最近 6 轮上下文） |
| **网关** | `polymer-kb serve` | `--profile`、`--db-name`、`--collection`、`--direct`、`--no-verify`、`--host`（默认 `127.0.0.1`）、`--port`（默认 `8000`）、`--auth-mode {none,api_key}`、`--no-mcp`、`--enable-openai-compat`、`--allow-insecure-public` | 启动单端口统一网关（Web + REST + `/mcp` + 可选 `/v1`） |
| **运维** | `polymer-kb status` | `--profile`、`--db-name`、`--collection`、`--direct`、`--json` | 检查 PostgreSQL、向量索引与 outbox 就绪态（`ready` 返回 `0`，否则 `1`） |
| **MCP** | `polymer-kb mcp` | `--profile`、`--db-name`、`--collection`、`--direct`、`--no-verify`、`--transport {stdio,http}`（默认 `stdio`）、`--host`（默认 `127.0.0.1`）、`--port`（默认 `8001`）、`--path`（默认 `/mcp`）、`--auth-mode {none,api_key}`、`--allow-insecure-public` | 独立运行 FastMCP 4 工具服务（支持本地 `stdio` 或独立 HTTP） |
| **数据库** | `polymer-kb db migrate` | `--profile`、`--db-name`、`--database-url` | 执行 `sql/` 目录下尚未应用的增量 SQL 迁移 |
| **入库** | `polymer-kb ingest ...` | 透传至 `polymer_kb.ingestion.pipeline`，额外支持 `--profile` / `--db-name` | 解析并入库单个 PDF 文档 |
| **审核** | `polymer-kb review ...` | 透传至 `polymer_kb.ingestion.review_cli`，额外支持 `--profile` / `--db-name` | 查询或裁决人工审核队列条目 |
| **同步** | `polymer-kb sync worker` | 透传至 `polymer_kb.sync.worker`，额外支持 `--profile` / `--db-name` / `--collection` | 消费 `milvus_sync_outbox` 并写入混合向量索引 |
| **同步** | `polymer-kb sync reconcile` | 透传至 `polymer_kb.sync.reconcile`，额外支持 `--profile` / `--db-name` / `--collection` | 对账 PostgreSQL 与混合向量索引差异并按需修复 |
| **实验** | `polymer-kb exp-template <out.xlsx>` | `--blank` | 生成 7-Sheet 课题实验工作簿模板（默认含 PA66-GF30 示例行） |
| **实验** | `polymer-kb exp-import <input>` | `--profile`、`--db-name`、`--collection`、`--direct`、`--sync`、`--dry-run`、`--no-outbox`、`--allow-v1-write`、`--json` | 校验并导入 `.xlsx` / `.json` / CSV 目录实验数据（默认拒绝写入冻结 `v1` 库） |
| **实验** | `polymer-kb exp-advise <project_code> "<目标>"` | `--profile`、`--db-name`、`--collection`、`--direct`、`--no-literature`、`--top-k`（`1..20`）、`--json` | 运行 Mode D 双源实验方案建议（严格隔离在 `project:<code>` 作用域） |

> **国内网络代理提示**：调用百炼（DashScope）国内接口时，如环境设置了 `HTTP_PROXY` / `HTTPS_PROXY`，可加 `--direct`（设置 `trust_env=False`）直连国内端点。  
> **profile 含义**：`v1` 指向 `.env` 中 `PG_DATABASE`（默认 `polymer_kb`）与 `polymer_knowledge_chunks`；`stress100` 指向隔离库 `polymer_kb_stress100` 与 `polymer_knowledge_chunks_stress100`。

---

## 3. 认证、作用域隔离与安全基线

### 3.1 全部 `GATEWAY_*` 环境变量

以下变量定义在 `src/polymer_kb/config.py`（通过 `.env` 或进程环境变量注入）：

| 环境变量 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `GATEWAY_AUTH_MODE` | `none` | 认证模式：`none`（仅推荐本机回环调试）或 `api_key`（强制校验 API Key 与作用域） |
| `GATEWAY_API_KEYS_JSON` | `""` | 内联 JSON 字符串形式的 API Key 清单（`repr=False`，严禁提交真实值） |
| `GATEWAY_API_KEYS_FILE` | 空（`None`） | 外部 API Key 配置文件路径（支持 `.json`、`.yaml`、`.yml`；相对路径基于 `PROJECT_ROOT` 解析） |
| `GATEWAY_ALLOW_INSECURE_PUBLIC_BIND` | `false` | 是否允许在 `GATEWAY_AUTH_MODE=none` 下绑定非回环地址（等价 `--allow-insecure-public`） |
| `GATEWAY_CORS_ORIGINS` | `""` | 逗号分隔的允许跨域来源列表（如 `http://127.0.0.1:5173,https://portal.example.com`） |
| `GATEWAY_MAX_CONCURRENT_LLM` | `4` | 重量级 LLM 端点并发信号量上限（`ge=0`；设为 `0` 关闭限制） |
| `GATEWAY_LLM_RATE_LIMIT_PER_MIN` | `0` | 按调用方（已鉴权为 `caller:<caller_id>`，匿名按 `ip:<host>`）令牌桶每分钟限流（`0` 关闭） |
| `GATEWAY_LLM_RATE_LIMIT_BURST` | `0` | 令牌桶突发容量（`0` 时自动推导） |
| `GATEWAY_ENABLE_MCP_HTTP` | `true` | 是否在 `polymer-kb serve` 中挂载 `/mcp` Streamable HTTP |
| `GATEWAY_ENABLE_OPENAI_COMPAT` | `false` | 是否启用 `/v1/models` 与 `/v1/chat/completions`（等价 `--enable-openai-compat`） |
| `GATEWAY_AUDIT_LOG_ENABLED` | `true` | 是否输出结构化 JSON 审计日志（`polymer_kb.gateway.audit`） |
| `GATEWAY_WEB_DIST_DIR` | `web/dist` | 前端 SPA 静态构建目录（缺失 `index.html` 时自动回退 `ui.py`） |

### 3.2 非回环绑定 Fail-Closed 护栏

`validate_public_bind_policy()`（`src/polymer_kb/api/auth.py`）在 `polymer-kb serve` 与 `polymer-kb mcp --transport http` 启动前强制执行：

- 仅 `localhost` 以及回环 IP（如 `127.0.0.1`、`::1`）被视为回环地址。
- 当绑定非回环地址（如 `0.0.0.0`、`::` 或局域网 IP）且 `auth_mode == "none"` 时，进程将**直接拒绝启动（退出码 `2`）**，除非：
  - 配置 `GATEWAY_AUTH_MODE=api_key` 并提供有效 Key（**生产唯一推荐**），或
  - 显式传入 `--allow-insecure-public` / 设置 `GATEWAY_ALLOW_INSECURE_PUBLIC_BIND=true`（仅限受控隔离环境）。

### 3.3 API Key 配置格式、角色与作用域匹配

`AuthPolicy.from_settings()` 支持从 `GATEWAY_API_KEYS_JSON` 与 `GATEWAY_API_KEYS_FILE` 叠加加载（禁止重复 Key，启动即校验）。支持以下 JSON/YAML 结构：

- 列表：`[ { ... }, ... ]`
- 包装对象：`{ "keys": [ ... ] }` 或 `{ "api_keys": [ ... ] }`
- 命名映射：`{ "alice": { "key": "<YOUR_API_KEY>", ... } }`
- 以 Key 为键的映射：`{ "<YOUR_API_KEY>": { "caller_id": "alice", ... } }`

单条记录字段：

| 字段（兼容别名） | 必填 | 默认值 | 说明 |
| :--- | :---: | :--- | :--- |
| `key`（`api_key` / `token`） | 是 | — | 调用方密钥，请求头匹配使用 `hmac.compare_digest` 恒定时间比对 |
| `caller_id`（`name`） | 是（列表中可自动编号） | — | 审计日志与限流键使用的调用方标识 |
| `role` | 否 | `reader` | 合法值：`reader`、`reviewer`、`admin`（写入/审核工作流要求 `reviewer` 或 `admin`） |
| `allowed_scopes`（`scopes` / `scope`） | 否 | `["public"]` | 允许访问的作用域集合。支持精确匹配（如 `public`、`project:pa66_fr_demo`）、前缀通配（如 `project:*`）与全通配 `*` |

**请求级通配符禁止**：任何客户端请求若在 `caller_scope_filter` 中包含 `*` 或 NUL 字节 `\x00`，或未获对应作用域授权，均会被直接拒绝并返回 `403 FORBIDDEN_SCOPE`。

**`GATEWAY_API_KEYS_JSON` 示例（占位符）**：

```json
{
  "keys": [
    {
      "key": "<YOUR_READER_API_KEY>",
      "caller_id": "public-reader",
      "role": "reader",
      "allowed_scopes": ["public"]
    },
    {
      "key": "<YOUR_PROJECT_REVIEWER_API_KEY>",
      "caller_id": "pa66-team",
      "role": "reviewer",
      "allowed_scopes": ["public", "project:*"]
    },
    {
      "key": "<YOUR_ADMIN_API_KEY>",
      "caller_id": "platform-admin",
      "role": "admin",
      "allowed_scopes": ["*"]
    }
  ]
}
```

**`GATEWAY_API_KEYS_FILE`（YAML）示例（占位符）**：

```yaml
keys:
  - key: "<YOUR_READER_API_KEY>"
    caller_id: public-reader
    role: reader
    allowed_scopes:
      - public
  - key: "<YOUR_PROJECT_API_KEY>"
    caller_id: pa66-lab
    role: reviewer
    allowed_scopes:
      - public
      - project:pa66_fr_demo
```

### 3.4 鉴权请求头与免鉴权路径

- **请求头传递**（二选一；若同时提供且不一致，返回 `401 UNAUTHORIZED`）：
  - `Authorization: Bearer <YOUR_API_KEY>`
  - `X-API-Key: <YOUR_API_KEY>`
- **免鉴权安全 GET/HEAD 路径**：`/`、`/explorer`、`/catalog`、`/integrations`、`/assets/*`（路径规范化后）、`/healthz`、`/docs`、`/docs/oauth2-redirect`、`/redoc`、`/openapi.json`、`/favicon.ico`。
- **需鉴权路径**：启用 `api_key` 模式后，所有 `/api/*`、`/mcp`、`/v1/*` 以及 **`/readyz`** 均要求通过鉴权。

### 3.5 治理中间件与前端凭证策略

网关使用**纯 ASGI** 实现 `GatewayGovernanceMiddleware`（`src/polymer_kb/api/middleware.py`，不使用 `BaseHTTPMiddleware`），确保 SSE 与 Streamable HTTP 长连接不被缓冲或破坏：

- **`X-Request-ID` 透传**：若请求头携带合法 `X-Request-ID`（匹配 `^[A-Za-z0-9._:-]{1,128}$`）则原样复用，否则生成 `req_<16位十六进制>` 并写入响应头与错误体。
- **统一错误信封（`error_envelope`）**：
  ```json
  {
    "detail": "unauthorized",
    "error": {
      "code": "UNAUTHORIZED",
      "message": "Missing or invalid API key.",
      "request_id": "req_0123456789abcdef"
    }
  }
  ```
  错误消息在输出前经 `redact_secrets()` 自动脱敏（清除已配置的 API Key、数据库密码、`Bearer` 凭证、`x-api-key` 值与 URL `user:pass@`）。
- **安全响应头**：默认下发 `X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: same-origin`。
- **CORS**：由 `GATEWAY_CORS_ORIGINS` 控制，允许方法 `GET, POST, OPTIONS`，允许请求头 `Authorization, Content-Type, X-API-Key, X-Request-ID, Mcp-Session-Id`，暴露响应头 `X-Request-ID, Mcp-Session-Id`。
- **请求体检查上限**：针对 `/api/` 与 `/v1/` 下 JSON `POST` 的前置作用域检查限制最大 `2 MiB`，超限返回 `413 PAYLOAD_TOO_LARGE`。
- **重型 LLM 路径并发与限流保护**：对 `POST /api/v1/answer`、`/api/v1/answer/stream`、`/api/v1/query`、`/api/v1/search/literature`、`/v1/chat/completions`、`/api/v1/projects/*/advise`、`/api/v1/projects/*/report-drafts/extract` 施加 `TokenBucketRateLimiter`（触发返回 `429` + `Retry-After`）与每事件循环 `asyncio.Semaphore`（`GATEWAY_MAX_CONCURRENT_LLM`，获取超时返回 `429 TOO_MANY_REQUESTS`）。
- **结构化 JSON 审计日志**：记录器名称 `polymer_kb.gateway.audit`，每条记录包含 `timestamp`、`request_id`、`caller_id`、`role`、`protocol`（`web`/`rest`/`mcp`/`openai`/`probe`）、`method`、`path`、`status_code`、`latency_ms`，并在落日志前执行密钥脱敏。
- **浏览器 `sessionStorage` 凭证策略**：Web 门户凭证弹窗（`web/src/components/CredentialModal.tsx`）仅将 API Key 暂存在当前标签页的 `sessionStorage`（键名 `polymer_kb_api_key`），关闭标签页即清除，**绝不写入 URL 或 `localStorage`**。权限与作用域裁决 100% 由服务端执行。

---

## 4. 多协议客户端接入示例

### 4.1 REST（`curl` 与 PowerShell）

**`curl`（Linux / macOS / Git Bash）**：

```bash
# 存活探针（零 IO，免鉴权）
curl -sS http://127.0.0.1:8000/healthz

# 就绪探针（开启 api_key 时需携带密钥）
curl -sS -H "X-API-Key: <YOUR_API_KEY>" http://127.0.0.1:8000/readyz

# 目录总览
curl -sS -H "X-API-Key: <YOUR_API_KEY>" \
  "http://127.0.0.1:8000/api/v1/catalog/overview?caller_scope_filter=public"

# 智能路由问答
curl -sS -X POST "http://127.0.0.1:8000/api/v1/answer" \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <YOUR_API_KEY>" \
  -d '{
    "query": "Zytel 70G33L 干态拉伸强度是多少？",
    "caller_scope_filter": "public",
    "experiment_id": "E4b",
    "top_k": 5
  }'
```

**PowerShell**：

```powershell
$headers = @{ "X-API-Key" = "<YOUR_API_KEY>" }

# 就绪探针
Invoke-RestMethod -Uri "http://127.0.0.1:8000/readyz" -Headers $headers

# 目录总览
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/v1/catalog/overview?caller_scope_filter=public" -Headers $headers

# 智能路由问答
$body = @{
  query = "Zytel 70G33L 干态拉伸强度是多少？"
  caller_scope_filter = "public"
  experiment_id = "E4b"
  top_k = 5
} | ConvertTo-Json -Depth 5

Invoke-RestMethod -Method Post `
  -Uri "http://127.0.0.1:8000/api/v1/answer" `
  -Headers $headers `
  -ContentType "application/json; charset=utf-8" `
  -Body $body
```

### 4.2 Streamable HTTP MCP（推荐远程 / 多客户端接入）

**Cursor / Claude / 通用 MCP 宿主 JSON 配置**：

```json
{
  "mcpServers": {
    "polymer-kb": {
      "url": "http://127.0.0.1:8000/mcp",
      "headers": {
        "X-API-Key": "<YOUR_API_KEY>"
      }
    }
  }
}
```

> 若网关以 `GATEWAY_AUTH_MODE=none` 仅在本机回环运行，可省略 `headers`。

**Python `fastmcp.Client`（`StreamableHttpTransport`）验证脚本**：

```python
import asyncio
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport


async def main() -> None:
    transport = StreamableHttpTransport(
        url="http://127.0.0.1:8000/mcp",
        headers={"X-API-Key": "<YOUR_API_KEY>"},
    )
    async with Client(transport) as client:
        tools = await client.list_tools()
        print("TOOLS:", [t.name for t in tools])

        res = await client.call_tool(
            "resolve_material_entity",
            {"query": "70G33"},
        )
        print("RESOLVE:", res.structured_content)


asyncio.run(main())
```

期望打印的 4 个工具名固定为：`['resolve_material_entity', 'query_structured_properties', 'search_literature_evidence', 'get_evidence_source']`。

### 4.3 本地 `stdio` MCP（单机 IDE 子进程）

无需先启动 `polymer-kb serve`，宿主直接拉起子进程：

```json
{
  "mcpServers": {
    "polymer-kb-stdio": {
      "command": "D:\\codeSpace\\BigModel\\polymer-kb\\.venv\\Scripts\\polymer-kb.exe",
      "args": ["mcp", "--profile", "v1"],
      "cwd": "D:\\codeSpace\\BigModel\\polymer-kb"
    }
  }
}
```

仍兼容传统模块入口：`python -m polymer_kb.mcp.server`（同样支持 `--transport http --host 127.0.0.1 --port 8001 --path /mcp --auth-mode api_key`）。

### 4.4 可选 OpenAI 兼容 SDK（`/v1`）

启动网关时需显式开启 `--enable-openai-compat`（或设置 `GATEWAY_ENABLE_OPENAI_COMPAT=true`）：

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://127.0.0.1:8000/v1",
    api_key="<YOUR_API_KEY>",  # auth_mode=none 时可填任意非空占位串
)

# 1. 非流式
resp = client.chat.completions.create(
    model="polymer-kb",
    messages=[{"role": "user", "content": "Zytel 70G33L 干态拉伸强度是多少？"}],
    stream=False,
)
print(resp.choices[0].message.content)

# 2. 流式 SSE
stream = client.chat.completions.create(
    model="polymer-kb",
    messages=[{"role": "user", "content": "PA66 玻纤增强机理是什么？"}],
    stream=True,
)
for chunk in stream:
    delta = chunk.choices[0].delta.content
    if delta:
        print(delta, end="", flush=True)
print()
```

---

## 5. 容器化与反向代理部署

### 5.1 为什么 `docker-compose.yml` 保持 4 个基础服务

仓库根目录的 `docker-compose.yml` 严格遵循既定 4 容器基线（`postgres`、`etcd`、`minio`、`milvus-standalone`），不混入应用层服务，以便开发与验收环境独立起停数据库/向量栈。

网关容器通过 **多阶段 [`Dockerfile`](../Dockerfile) + 叠加编排文件 [`docker-compose.gateway.yml`](../docker-compose.gateway.yml)** 独立交付：

```powershell
# 同时启动 4 个基础服务 + 统一网关叠加层
docker compose -f docker-compose.yml -f docker-compose.gateway.yml up -d --build
```

**容器鉴权与端口暴露红线**：

1. **生产或局域网共享部署（推荐）**：在 `.env` 或编排环境变量中设置 `GATEWAY_AUTH_MODE=api_key`，并通过 `GATEWAY_API_KEYS_FILE`（只读挂载密钥文件）或 `GATEWAY_API_KEYS_JSON` 注入密钥。
2. **仅本机调试无鉴权**：由于容器内服务通常需要绑定 `0.0.0.0:8000` 才能被端口转发访问，此时触发 Fail-Closed 护栏。只有在宿主机端口映射**严格限定为回环地址 `127.0.0.1:8000:8000`** 时，才允许临时设置 `GATEWAY_ALLOW_INSECURE_PUBLIC_BIND=true`；**严禁**在未开启 `api_key` 的情况下映射为 `0.0.0.0:8000:8000` 或暴露到公网。

### 5.2 反向代理模板要点（Caddy 与 Nginx）

仓库内置反向代理模板 [`deploy/Caddyfile`](../deploy/Caddyfile) 与 [`deploy/nginx.conf`](../deploy/nginx.conf)（部署时替换为实际域名与 TLS 证书）。部署任意反代时，**必须关闭响应缓冲**，否则 SSE（`/api/v1/answer/stream`、`/v1/chat/completions` 流式）与 Streamable HTTP MCP（`/mcp`）会出现首包延迟甚至断流：

- **Caddy（`deploy/Caddyfile`）**：在 `reverse_proxy` 中配置 `flush_interval -1`（并将流式路由独立于 `encode zstd gzip`），确保 SSE/MCP 逐帧透传；同时通过 `request_body { max_size 12MB }` 与后端上传上限对齐。
- **Nginx（`deploy/nginx.conf`）**：针对 `/mcp`、`/mcp/`、`/api/v1/answer/stream` 与 `/v1/chat/completions` 配置：
  ```nginx
  proxy_http_version 1.1;
  proxy_set_header Connection "";
  gzip off;
  proxy_buffering off;
  proxy_cache off;
  proxy_read_timeout 300s;
  proxy_send_timeout 300s;
  ```
  并将 `Host`、`X-Forwarded-For`、`X-Forwarded-Proto`、`X-Request-ID` 与 `Mcp-Session-Id` 正确透传给上游网关。注意：上游 SSE 响应已自行携带 `X-Accel-Buffering: no`，**切勿**在 Nginx `location` 块内单独写 `add_header`（否则会覆盖丢弃 `server` 级安全响应头）。

---

## 6. 运维排错与验收核对清单

### 6.1 `/healthz` vs `/readyz`

| 探测端点 | 是否连 DB/Milvus | 鉴权要求（`api_key` 模式） | 返回行为 |
| :--- | :---: | :---: | :--- |
| `GET /healthz` | **否（零 IO）** | 免鉴权 | 进程存活即返回 `200`，适合 Docker / K8s `livenessProbe` |
| `GET /readyz` | **是**（实查 PG 4 项计数与向量索引探测） | **需鉴权** | 全部就绪返回 `200`；PG 或向量索引异常返回 **`503`**，响应体仍为 `ReadinessResponse`，用于 `readinessProbe` 与排障 |

### 6.2 常见 HTTP 状态码速查

| 状态码 | 错误码 / 典型场景 | 排查建议 |
| :---: | :--- | :--- |
| `400` | `BAD_REQUEST`（冲突的 `Content-Type` 请求头等） | 检查客户端是否重复设置不同 `Content-Type` |
| `401` | `UNAUTHORIZED`（缺失/错误/冲突的 `Authorization` 或 `X-API-Key`） | 核对 `GATEWAY_API_KEYS_JSON` / `GATEWAY_API_KEYS_FILE` 是否已加载；不要同时传两个不同的 Key 头 |
| `403` | `FORBIDDEN_SCOPE` / 角色不足 | 调用方未获目标 `caller_scope_filter`（或 `project:<code>`）授权，或请求中携带了 `*` 通配符 / `\x00`；写操作与审核操作要求 `reviewer` 或 `admin` |
| `404` | 资源不存在或跨作用域不可见 | `evidence` / `revisions` / `project snapshot` 等接口对无权或不存在资源统一返回 `404`，防止探测泄漏 |
| `409` | `FROZEN_V1_WRITE_BLOCKED` | 写入冻结 `v1` 数据库被安全拦截；请切换到隔离库或由 `admin` 显式放行 |
| `413` | `PAYLOAD_TOO_LARGE` | JSON `POST` 请求体超过中间件前置作用域检查上限（`2 MiB`） |
| `422` | Pydantic / 参数校验失败 | 检查必填字段、枚举值、分页范围及 NUL 字符；OpenAI 兼容接口要求至少一条非空 `user` 消息且长度 `<= 4000` |
| `429` | `TOO_MANY_REQUESTS` | 触发令牌桶限流（响应含 `Retry-After`）或并发信号量上限 `GATEWAY_MAX_CONCURRENT_LLM`；按退避策略重试或合理调大配置 |
| `500` | 服务端未捕获异常 | 通过响应头/响应体中的 `request_id` 在 `polymer_kb.gateway.audit` 日志中检索脱敏堆栈 |
| `503` | `/readyz` 未就绪 | 检查 `docker compose ps` 中 `polymer-kb-postgres` 与 `polymer-kb-milvus` 健康状态，确认 `.env` 中 `MILVUS_PORT` 与 `MILVUS_URI` 端口一致 |

### 6.3 索引对账（`reconcile --check`）

入库、人工审核改写或实验数据同步后，执行对账确认 PostgreSQL 与 Milvus 零差异：

```powershell
polymer-kb sync reconcile --profile v1 --check --json
# 或模块入口：
.\.venv\Scripts\python.exe -m polymer_kb.sync.reconcile --check --json
```

期望输出中 `total_diff` 为 `0`。若存在差集，先执行 `polymer-kb sync worker --profile v1 --drain` 再重新对账。

### 6.4 交付验收核对清单

- [ ] `docker compose ps` 中 4 个基础容器均为 `Up (healthy)`（`postgres`、`etcd`、`minio`、`milvus-standalone`）
- [ ] `web/dist/index.html` 已构建，`GET /`、`/explorer`、`/catalog`、`/integrations` 均返回 `200`（如无构建产物，确认回退 `ui.py` 正常）
- [ ] `GET /healthz` 返回 `200`（零 IO）；`GET /readyz` 返回 `200` 且 `status=ready`
- [ ] 启用 `GATEWAY_AUTH_MODE=api_key` 后：未带 Key 访问 `/api/v1/*`、`/mcp`、`/readyz` 返回 `401`；越权或通配 `caller_scope_filter` 返回 `403`
- [ ] 非回环地址（如 `0.0.0.0`）配合 `auth_mode=none` 启动被拒绝（退出码 `2`）
- [ ] Streamable HTTP `/mcp` 恰好返回 4 个原子工具，无第 5 个工具
- [ ] 未开启 `--enable-openai-compat` 时 `/v1/models` 不存在；开启后 `stream=false/true` 均返回 Markdown 且保留可信边界说明
- [ ] 反向代理已关闭缓冲（Caddy `flush_interval -1` / Nginx `proxy_buffering off`），SSE 进度流与 `/mcp` 实时可达
- [ ] `polymer-kb sync reconcile --profile v1 --check --json` 返回 `total_diff=0`
- [ ] 仓库、文档与前端构建产物中无真实 API Key 或生产口令；前端 API Key 仅驻留 `sessionStorage`
