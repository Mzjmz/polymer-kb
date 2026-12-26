import React, { useState } from "react";
import { IconCheck, IconCopy, IconRefresh } from "../components/Icons";
import { usePortal } from "../state/PortalContext";
import { MCP_ATOMIC_TOOLS } from "../utils/constants";
import { copyToClipboard } from "../utils/format";

interface CopySnippetProps {
  id: string;
  label: string;
  code: string;
}

const CopySnippet: React.FC<CopySnippetProps> = ({ label, code }) => {
  const [copied, setCopied] = useState(false);
  const [fallback, setFallback] = useState(false);

  const handleCopy = async () => {
    const ok = await copyToClipboard(code);
    if (ok) {
      setCopied(true);
      setFallback(false);
      window.setTimeout(() => setCopied(false), 1800);
    } else {
      setFallback(true);
    }
  };

  return (
    <div className="code-block-wrap">
      <div className="code-block-head">
        <span className="mono">{label}</span>
        <button type="button" className="btn btn-sm btn-ghost" onClick={() => void handleCopy()}>
          {copied ? <IconCheck size={12} /> : <IconCopy size={12} />}
          <span>{copied ? "已复制" : "复制"}</span>
        </button>
      </div>
      <pre className="code-pre mono">{code}</pre>
      {fallback ? (
        <div className="copy-fallback-hint" role="status">
          浏览器限制自动写入剪贴板，请在上方代码块内手动选中并复制（Ctrl+C）。
        </div>
      ) : null}
    </div>
  );
};

interface SnippetTab {
  id: string;
  label: string;
  code: string;
}

const TabbedCopySnippet: React.FC<{ ariaLabel: string; tabs: SnippetTab[] }> = ({
  ariaLabel,
  tabs,
}) => {
  const [activeId, setActiveId] = useState(tabs[0]?.id ?? "");
  const [copiedId, setCopiedId] = useState<string | null>(null);
  const [fallbackId, setFallbackId] = useState<string | null>(null);

  const current = tabs.find((t) => t.id === activeId) ?? tabs[0];
  if (!current) return null;

  const handleCopy = async () => {
    const ok = await copyToClipboard(current.code);
    if (ok) {
      setCopiedId(current.id);
      setFallbackId(null);
      window.setTimeout(() => setCopiedId((prev) => (prev === current.id ? null : prev)), 1800);
    } else {
      setFallbackId(current.id);
    }
  };

  return (
    <div className="code-block-wrap">
      <div className="code-block-head">
        <div className="snippet-tabs" role="tablist" aria-label={ariaLabel}>
          {tabs.map((tab) => {
            const active = tab.id === current.id;
            return (
              <button
                key={tab.id}
                type="button"
                role="tab"
                aria-selected={active}
                className={`snippet-tab mono${active ? " is-active" : ""}`}
                onClick={() => setActiveId(tab.id)}
              >
                {tab.label}
              </button>
            );
          })}
        </div>
        <button type="button" className="btn btn-sm btn-ghost" onClick={() => void handleCopy()}>
          {copiedId === current.id ? <IconCheck size={12} /> : <IconCopy size={12} />}
          <span>{copiedId === current.id ? "已复制" : "复制"}</span>
        </button>
      </div>
      <pre className="code-pre mono">{current.code}</pre>
      {fallbackId === current.id ? (
        <div className="copy-fallback-hint" role="status">
          浏览器限制自动写入剪贴板，请在上方代码块内手动选中并复制（Ctrl+C）。
        </div>
      ) : null}
    </div>
  );
};

function escapeBashSingleQuoted(value: string): string {
  return value.replace(/'/g, "'\\''");
}

function escapePowerShellSingleQuoted(value: string): string {
  return value.replace(/'/g, "''");
}

export const IntegrationsPage: React.FC = () => {
  const {
    readiness,
    readinessInitialized,
    readinessLoading,
    readinessError,
    refreshReadiness,
    catalogOverview,
    catalogOverviewError,
    scope,
  } = usePortal();

  const origin =
    typeof window !== "undefined" && window.location?.origin
      ? window.location.origin
      : "http://127.0.0.1:8000";
  const currentHost =
    typeof window !== "undefined" && window.location?.hostname
      ? window.location.hostname
      : "127.0.0.1";
  const currentPort =
    typeof window !== "undefined" && window.location?.port
      ? window.location.port
      : "8000";

  const authRequired =
    readinessError?.kind === "unauthorized" || catalogOverviewError?.kind === "unauthorized";
  const isForbidden =
    readinessError?.kind === "forbidden" || catalogOverviewError?.kind === "forbidden";

  const caps = catalogOverview?.capabilities ?? {
    mcp_http_enabled: true,
    mcp_endpoint: "/mcp",
    openai_compat_enabled: false,
    auth_mode: (authRequired || isForbidden ? "api_key" : "none") as "none" | "api_key",
  };

  const mcpUrl = `${origin}${caps.mcp_endpoint || "/mcp"}`;
  const authNoteHeader =
    caps.auth_mode === "api_key" ? `\n  -H "X-API-Key: <YOUR_API_KEY>" \\` : "";

  const curlPayload = JSON.stringify(
    {
      query: "Zytel 70G33L 干态拉伸强度是多少？",
      caller_scope_filter: scope,
    },
    null,
    2,
  );
  const curlSnippet = `curl -sS -X POST \\
  '${escapeBashSingleQuoted(`${origin}/api/v1/answer`)}' \\
  -H "Content-Type: application/json" \\${authNoteHeader}
  -d '${escapeBashSingleQuoted(curlPayload)}'`;

  const psScope = escapePowerShellSingleQuoted(scope);
  const psUri = escapePowerShellSingleQuoted(`${origin}/api/v1/answer`);
  const psSnippet = `$uri = '${psUri}'
$headers = @{
  'Content-Type' = 'application/json; charset=utf-8'${
    caps.auth_mode === "api_key" ? "\n  'X-API-Key' = '<YOUR_API_KEY>'" : ""
  }
}
$payload = @{
  query = 'Zytel 70G33L 干态拉伸强度是多少？'
  caller_scope_filter = '${psScope}'
} | ConvertTo-Json -Compress
$bytes = [Text.Encoding]::UTF8.GetBytes($payload)
Invoke-RestMethod -Method Post -Uri $uri \`
  -Headers $headers -Body $bytes`;

  const mcpHttpJson = JSON.stringify(
    {
      mcpServers: {
        "polymer-kb": {
          url: mcpUrl,
          ...(caps.auth_mode === "api_key"
            ? { headers: { "X-API-Key": "<YOUR_API_KEY>" } }
            : {}),
        },
      },
    },
    null,
    2,
  );

  const mcpPythonSnippet =
    caps.auth_mode === "api_key"
      ? `from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

transport = StreamableHttpTransport(
    url="${mcpUrl}",
    headers={"X-API-Key": "<YOUR_API_KEY>"},
)
async with Client(transport) as client:
    tools = await client.list_tools()
    res = await client.call_tool(
        "resolve_material_entity", {"query": "70G33L"}
    )`
      : `from fastmcp import Client

async with Client("${mcpUrl}") as client:
    tools = await client.list_tools()
    res = await client.call_tool(
        "resolve_material_entity", {"query": "70G33L"}
    )`;

  const stdioJson = JSON.stringify(
    {
      mcpServers: {
        "polymer-kb-local": {
          command: "polymer-kb",
          args: ["mcp", "--profile", catalogOverview?.profile ?? "v1"],
        },
      },
    },
    null,
    2,
  );

  const openaiSnippet = caps.openai_compat_enabled
    ? `from openai import OpenAI

client = OpenAI(
    base_url="${origin}/v1",
    api_key="<YOUR_API_KEY>",
)
resp = client.chat.completions.create(
    model="polymer-kb",
    messages=[{"role": "user", "content": "Zytel 70G33L 干态拉伸强度是多少？"}],
)
print(resp.choices[0].message.content)`
    : `# 启动网关时启用 OpenAI 兼容路由（/v1/*）
polymer-kb serve --enable-openai-compat \\
  --host ${currentHost} --port ${currentPort}
# 或设置环境变量
GATEWAY_ENABLE_OPENAI_COMPAT=true`;

  const hasOutboxPending = readiness?.status === "ready" && readiness.outbox_pending > 0;
  const readinessDotClass =
    !readinessInitialized || readinessLoading
      ? "dot-muted"
      : readiness?.status === "ready" && !hasOutboxPending
        ? "dot-ok"
        : "dot-warn";

  const readinessLabel =
    !readinessInitialized || readinessLoading
      ? "检测中…"
      : readiness?.status === "ready"
        ? hasOutboxPending
          ? `就绪 · 待同步 ${readiness.outbox_pending}`
          : "服务就绪"
        : readiness?.status === "degraded"
          ? "服务降级"
          : authRequired
            ? "需要认证 (401)"
            : isForbidden
              ? "访问受限 (403)"
              : "服务降级";

  return (
    <main className="canvas-wide" aria-label="公共接入中心">
      <div className="page-lead">
        <div className="lead-kicker mono">
          <span className="dot dot-ok" aria-hidden="true" />
          <span>UNIFIED KNOWLEDGE GATEWAY // SINGLE PORT</span>
        </div>
        <h2 className="page-h1">公共接入中心</h2>
        <p className="page-desc">
          单端口统一聚合 REST OpenAPI、Streamable HTTP MCP 与可选 OpenAI 兼容层，共享同一鉴权与 Scope 强绑定策略。所有片段均不回显真实密钥。
        </p>
      </div>

      {/* Live Readiness & Capabilities Card */}
      <section className="surface-panel" aria-label="服务状态与能力挂载总览">
        <div className="section-head">
          <div className="section-title">
            <span>服务状态与能力挂载总览</span>
            <span className="section-note mono">{origin}</span>
          </div>
          <button
            type="button"
            className="btn btn-sm"
            disabled={readinessLoading}
            onClick={() => void refreshReadiness()}
          >
            <IconRefresh size={12} />
            <span>刷新就绪态</span>
          </button>
        </div>

        <div className="status-summary-grid">
          <div className="status-summary-cell">
            <div className="status-summary-label">网关就绪态 (/readyz)</div>
            <div className="status-summary-value">
              <span
                className={`dot ${readinessDotClass}`}
                aria-hidden="true"
                style={{ marginRight: 6 }}
              />
              {readinessLabel}
            </div>
          </div>

          <div className="status-summary-cell">
            <div className="status-summary-label" title="auth_mode">
              鉴权模式
            </div>
            <div className="status-summary-value" title={caps.auth_mode}>
              {caps.auth_mode === "api_key"
                ? "API Key / OIDC JWT 强鉴权"
                : "无鉴权（本地模式）"}
            </div>
          </div>

          <div className="status-summary-cell">
            <div className="status-summary-label">Streamable HTTP MCP</div>
            <div className="status-summary-value">
              {caps.mcp_http_enabled ? `已挂载 (${caps.mcp_endpoint})` : "未启用"}
            </div>
          </div>

          <div className="status-summary-cell">
            <div className="status-summary-label">OpenAI 兼容层 (/v1/*)</div>
            <div className="status-summary-value">
              {caps.openai_compat_enabled ? "已启用" : "未启用（按需开启）"}
            </div>
          </div>
        </div>
      </section>

      {/* 4 Protocol Cards: 2 wide split rows + 1 balanced dual-column row */}
      <div className="proto-grid">
        {/* Card 1: REST OpenAPI */}
        <article className="proto-card proto-card-wide">
          <div className="proto-split">
            <div>
              <div className="proto-card-head">
                <div>
                  <h3 className="proto-title">REST OpenAPI</h3>
                  <p className="proto-desc">
                    标准 HTTP+JSON 接口，覆盖智能问答、硬门控多物性查询、牌号消歧、原文溯源与资产目录。
                  </p>
                </div>
                <span className="pill pill-ok">
                  <span className="dot dot-ok" aria-hidden="true" />
                  <span>已启用</span>
                </span>
              </div>

              <div className="proto-links">
                <a className="btn btn-sm" href="/docs" target="_blank" rel="noreferrer">
                  Swagger /docs（需鉴权） ↗
                </a>
                <a className="btn btn-sm" href="/redoc" target="_blank" rel="noreferrer">
                  ReDoc /redoc（需鉴权） ↗
                </a>
                <a className="btn btn-sm" href="/openapi.json" target="_blank" rel="noreferrer">
                  /openapi.json（需鉴权） ↗
                </a>
              </div>

              <div className="callout callout-subtle" style={{ marginTop: 12 }}>
                <div className="section-note" style={{ marginBottom: 8 }}>
                  <strong>契约分层说明：</strong>公共{" "}
                  <span className="mono">/openapi.json</span>、<span className="mono">/docs</span>{" "}
                  与 <span className="mono">/redoc</span> 严格锁定 <strong>15 路径</strong>
                  公共只读契约（用于外部集成与稳定 SDK 生成）；完整商业 API（{" "}
                  <span className="mono">/openapi-full.json</span> 与{" "}
                  <span className="mono">/docs-full</span>，共 <strong>36 路径</strong>）额外涵盖文档上传/下架、课题生命周期、审核裁决与批量审核等管理端点。
                </div>
                <div className="proto-links" style={{ marginTop: 0 }}>
                  <a className="btn btn-sm" href="/openapi-full.json" target="_blank" rel="noreferrer">
                    完整规范 /openapi-full.json（需鉴权） ↗
                  </a>
                  <a className="btn btn-sm" href="/docs-full" target="_blank" rel="noreferrer">
                    完整文档 /docs-full（需鉴权） ↗
                  </a>
                </div>
                <div className="section-note" style={{ marginTop: 8 }}>
                  说明：上述 5 个文档与规范链接（<span className="mono">/docs</span>、
                  <span className="mono">/redoc</span>、
                  <span className="mono">/openapi.json</span>、
                  <span className="mono">/docs-full</span>、
                  <span className="mono">/openapi-full.json</span>）在开启{" "}
                  <span className="mono">api_key</span> 模式（支持 API Key 与 OIDC JWT）下
                  <strong>均强制鉴权</strong>。浏览器新标签页不会自动附带门户{" "}
                  <span className="mono">sessionStorage</span> 请求头，请通过反向代理注入请求头，或使用以下命令携带{" "}
                  <span className="mono">X-API-Key</span> /{" "}
                  <span className="mono">Authorization: Bearer</span> 拉取：
                </div>
                <pre className="code-pre mono" style={{ marginTop: 6 }}>
                  {`# API Key 模式（支持 /docs、/redoc、/openapi.json、/docs-full、/openapi-full.json）
curl -sS -H "X-API-Key: <YOUR_API_KEY>" '${escapeBashSingleQuoted(`${origin}/openapi-full.json`)}'
# OIDC JWT 模式
curl -sS -H "Authorization: Bearer <OIDC_JWT>" '${escapeBashSingleQuoted(`${origin}/openapi.json`)}'`}
                </pre>
              </div>
            </div>

            <TabbedCopySnippet
              ariaLabel="REST 调用示例切换"
              tabs={[
                { id: "rest-curl", label: "curl", code: curlSnippet },
                { id: "rest-ps", label: "PowerShell", code: psSnippet },
              ]}
            />
          </div>
        </article>

        {/* Card 2: Streamable HTTP MCP */}
        <article className="proto-card proto-card-wide">
          <div className="proto-card-head">
            <div>
              <h3 className="proto-title">Streamable HTTP MCP</h3>
              <p className="proto-desc">
                供 IDE / Agent 远程接入，固定仅暴露 4 个原子工具（不含自由问答工具，确保调用方掌握证据核验边界）。
              </p>
            </div>
            <span className={`pill ${caps.mcp_http_enabled ? "pill-ok" : "pill-warn"}`}>
              <span
                className={`dot ${caps.mcp_http_enabled ? "dot-ok" : "dot-warn"}`}
                aria-hidden="true"
              />
              <span>{caps.mcp_http_enabled ? "已挂载" : "未启用"}</span>
            </span>
          </div>

          <div className="proto-split">
            <div className="tool-chip-list" aria-label="4 个 FastMCP 原子工具清单">
              {MCP_ATOMIC_TOOLS.map((tool) => (
                <details className="tool-schema-details" key={tool.name}>
                  <summary className="tool-schema-summary">
                    <span className="mono" style={{ fontWeight: 600 }}>
                      {tool.name}
                    </span>
                    <span className="section-note">{tool.desc}</span>
                  </summary>
                  <div className="tool-schema-body">
                    <div className="section-note" style={{ marginBottom: 6 }}>
                      返回说明：{tool.outputNote}
                    </div>
                    {caps.auth_mode === "api_key" ? (
                      <div className="section-note mono" style={{ marginBottom: 6 }}>
                        Header: X-API-Key: &lt;YOUR_API_KEY&gt;
                      </div>
                    ) : null}
                    <pre className="code-pre mono">
                      {JSON.stringify(tool.inputExample, null, 2)}
                    </pre>
                  </div>
                </details>
              ))}
            </div>

            <TabbedCopySnippet
              ariaLabel="MCP 客户端配置切换"
              tabs={[
                { id: "mcp-json", label: "IDE JSON（Cursor / Claude）", code: mcpHttpJson },
                { id: "mcp-py", label: "Python FastMCP Client", code: mcpPythonSnippet },
              ]}
            />
          </div>
        </article>

        {/* Card 3: Local stdio MCP */}
        <article className="proto-card">
          <div className="proto-card-head">
            <div>
              <h3 className="proto-title">本地 stdio MCP</h3>
              <p className="proto-desc">
                适合本机桌面宿主直接通过子进程启动，无需暴露监听端口。
              </p>
            </div>
            <span className="pill pill-subtle">CLI 本地模式</span>
          </div>

          <CopySnippet id="stdio-json" label="polymer-kb mcp（stdio 配置）" code={stdioJson} />
        </article>

        {/* Card 4: OpenAI Compatible */}
        <article className="proto-card">
          <div className="proto-card-head">
            <div>
              <h3 className="proto-title">OpenAI 兼容入口 (/v1/*)</h3>
              <p className="proto-desc">
                {caps.openai_compat_enabled
                  ? "当前网关已开启 /v1/chat/completions 与 /v1/models，可直接对接标准 OpenAI SDK。"
                  : "当前网关默认关闭 /v1 兼容路由；如需接入 OpenAI SDK 客户端，请按下方命令开启。"}
              </p>
            </div>
            <span className={`pill ${caps.openai_compat_enabled ? "pill-ok" : "pill-warn"}`}>
              <span
                className={`dot ${caps.openai_compat_enabled ? "dot-ok" : "dot-warn"}`}
                aria-hidden="true"
              />
              <span>{caps.openai_compat_enabled ? "已启用" : "未启用"}</span>
            </span>
          </div>

          <CopySnippet
            id="openai-code"
            label={caps.openai_compat_enabled ? "Python OpenAI SDK" : "开启方式（CLI / 环境变量）"}
            code={openaiSnippet}
          />
        </article>
      </div>
    </main>
  );
};
