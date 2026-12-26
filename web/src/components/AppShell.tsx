import React, { useEffect, useRef, useState } from "react";
import { NavLink, useLocation, useNavigate } from "react-router-dom";
import { usePortal } from "../state/PortalContext";
import { PALETTES } from "../utils/constants";
import { normalizeRouteMode } from "../utils/format";
import { CredentialModal } from "./CredentialModal";
import { EvidenceDrawer } from "./EvidenceDrawer";
import { FourElementCallout } from "./FourElementCallout";
import {
  IconBook,
  IconChat,
  IconCode,
  IconCompose,
  IconFlask,
  IconKey,
  IconLogo,
  IconPlus,
  IconRefresh,
  IconSliders,
} from "./Icons";
import { RevisionModal } from "./RevisionModal";

const ROUTE_TITLES: Record<string, string> = {
  "/": "智能问答",
  "/explorer": "牌号与物性筛选",
  "/catalog": "资产目录",
  "/integrations": "接入中心",
  "/workbench": "实验与审核",
};

function historyDotClass(mode: string, abstained: boolean): string {
  if (abstained) return "dot-warn";
  const norm = normalizeRouteMode(mode);
  if (norm === "A") return "dot-ok";
  if (norm === "B") return "dot-ref";
  return "dot-hybrid";
}

export const AppShell: React.FC<{ children: React.ReactNode }> = ({ children }) => {
  const {
    palette,
    setPalette,
    scope,
    hasApiKey,
    authMe,
    authMeLoading,
    authError,
    canWrite,
    refreshAuthMe,
    readiness,
    readinessInitialized,
    readinessLoading,
    readinessError,
    refreshReadiness,
    catalogOverview,
    catalogOverviewError,
    openCredentialModal,
    qaRunning,
    qaHistory,
    activeHistoryId,
    startNewQa,
    selectHistoryItem,
  } = usePortal();

  const location = useLocation();
  const navigate = useNavigate();
  const [historyOpen, setHistoryOpen] = useState(() =>
    typeof window !== "undefined" ? window.innerWidth > 900 : true,
  );
  const [popoverOpen, setPopoverOpen] = useState(false);
  const popRef = useRef<HTMLDivElement | null>(null);
  const readyBtnRef = useRef<HTMLButtonElement | null>(null);

  useEffect(() => {
    if (!popoverOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setPopoverOpen(false);
        readyBtnRef.current?.focus();
      }
    };
    const onClick = (e: MouseEvent) => {
      const target = e.target as Node;
      if (
        popRef.current &&
        !popRef.current.contains(target) &&
        readyBtnRef.current &&
        !readyBtnRef.current.contains(target)
      ) {
        setPopoverOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    window.addEventListener("mousedown", onClick);
    return () => {
      window.removeEventListener("keydown", onKey);
      window.removeEventListener("mousedown", onClick);
    };
  }, [popoverOpen]);

  const pageTitle = ROUTE_TITLES[location.pathname] ?? "Polymer-KB";
  const profile = catalogOverview?.profile ?? "v1";
  const dbName = catalogOverview?.db_name ?? "pg";
  const collectionName = catalogOverview?.collection_name ?? "polymer_knowledge_chunks";
  const mcpEnabled = catalogOverview?.capabilities.mcp_http_enabled ?? true;
  const isUnauth =
    readinessError?.kind === "unauthorized" || catalogOverviewError?.kind === "unauthorized";
  const isForbidden =
    readinessError?.kind === "forbidden" || catalogOverviewError?.kind === "forbidden";
  const authMode =
    catalogOverview?.capabilities.auth_mode ?? (isUnauth || isForbidden ? "api_key" : "none");

  const isReady = readiness?.status === "ready";
  const hasPendingOutbox = Boolean(isReady && readiness && readiness.outbox_pending > 0);
  const isDegraded = readiness?.status === "degraded";
  const isChecking = !readinessInitialized || readinessLoading;
  const readyLabel = isChecking
    ? "检测中…"
    : hasPendingOutbox
      ? `就绪 · 待同步 ${readiness!.outbox_pending}`
      : isReady
        ? "服务就绪"
        : isDegraded
          ? "服务降级"
          : isUnauth
            ? "需要认证"
            : isForbidden
              ? "访问受限"
              : "服务降级";
  const readyDot = isChecking ? "dot-muted" : hasPendingOutbox ? "dot-warn" : isReady ? "dot-ok" : "dot-warn";

  return (
    <div className="shell">
      <aside className="sidebar" aria-label="主导航">
        <NavLink to="/" className="brand">
          <div className="brand-left">
            <div className="brand-logo">
              <IconLogo size={14} />
            </div>
            <div>
              <div className="brand-name">Polymer-KB</div>
              <div className="brand-code mono">MATERIAL // ENGINE</div>
            </div>
          </div>
        </NavLink>

        <nav className="nav-group" aria-label="工作区导航">
          <NavLink to="/" end className="nav-link">
            <IconChat />
            <span>智能问答</span>
          </NavLink>
          <NavLink to="/explorer" className="nav-link">
            <IconSliders />
            <span>牌号与物性筛选</span>
          </NavLink>
          <NavLink to="/catalog" className="nav-link">
            <IconBook />
            <span>资产目录</span>
          </NavLink>
          <NavLink to="/integrations" className="nav-link">
            <IconCode />
            <span>接入中心</span>
          </NavLink>
          <NavLink to="/workbench" className="nav-link">
            <IconFlask />
            <span>实验与审核</span>
          </NavLink>
        </nav>

        <div className="sidebar-divider" />

        <button
          type="button"
          className="sidebar-new-btn"
          disabled={qaRunning}
          title="开启新的空白检索窗口"
          aria-label="新建检索"
          onClick={() => {
            startNewQa();
            if (location.pathname !== "/") {
              navigate("/");
            }
          }}
        >
          <span className="sidebar-new-btn-lead">
            <span className="sidebar-new-icon" aria-hidden="true">
              <IconCompose size={12} />
            </span>
            <span className="sidebar-new-label">新建检索</span>
          </span>
          <IconPlus size={12} className="sidebar-new-cue" />
        </button>

        <div className="history-header">
          <span className="section-micro">本页历史 ({qaHistory.length})</span>
          <button
            type="button"
            className="ghost-icon-btn"
            aria-expanded={historyOpen}
            onClick={() => setHistoryOpen((v) => !v)}
          >
            {historyOpen ? "收起" : "展开"}
          </button>
        </div>

        {historyOpen ? (
          <div className="history-list" aria-label="最近 20 条问答历史">
            {qaHistory.length === 0 ? (
              <div className="history-empty">暂无本会话问答记录</div>
            ) : (
              qaHistory.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  disabled={qaRunning}
                  className={`hist-btn${activeHistoryId === item.id ? " is-active" : ""}`}
                  title={item.query}
                  onClick={() => {
                    selectHistoryItem(item.id);
                    if (location.pathname !== "/") {
                      navigate("/");
                    }
                  }}
                >
                  <span
                    className={`dot ${historyDotClass(item.mode, item.abstained)}`}
                    aria-hidden="true"
                  />
                  <span className="hist-text">{item.query}</span>
                </button>
              ))
            )}
          </div>
        ) : null}

        <div className="sidebar-foot">
          <div className="section-micro" style={{ padding: "0 4px" }}>
            材料主题色
          </div>
          <div className="palette-bar" role="group" aria-label="切换材料科技配色">
            {PALETTES.map((p) => (
              <button
                key={p.id}
                type="button"
                className={`pal-swatch-btn${palette === p.id ? " is-active" : ""}`}
                title={p.title}
                aria-pressed={palette === p.id}
                onClick={() => setPalette(p.id)}
              >
                <span className={`sw-dot ${p.dotClass}`} aria-hidden="true" />
                <span>{p.label}</span>
              </button>
            ))}
          </div>
          <div className="foot-meta mono">
            <span>MCP {mcpEnabled ? "/mcp ✓" : "off"}</span>
            <a href="/docs" target="_blank" rel="noreferrer">
              Swagger /docs ↗
            </a>
          </div>
        </div>
      </aside>

      <div className="main">
        <header className="topbar">
          <div className="topbar-left">
            <h1 className="topbar-title">{pageTitle}</h1>
            <span className="topbar-sep" aria-hidden="true">
              /
            </span>
            <span className="topbar-meta mono" title={collectionName}>
              {profile} · {dbName}
            </span>
          </div>

          <div className="topbar-right">
            <button
              ref={readyBtnRef}
              type="button"
              className="top-pill"
              aria-expanded={popoverOpen}
              onClick={() => setPopoverOpen((v) => !v)}
            >
              <span className={`dot ${readyDot}`} aria-hidden="true" />
              <span>{readyLabel}</span>
            </button>

            <button type="button" className="top-pill" onClick={openCredentialModal}>
              <IconKey size={12} />
              <span>凭证与作用域:</span>
              <span className="top-pill-scope-val mono">{scope}</span>
              {authMe?.authenticated ? (
                <span
                  className={`pill topbar-role-pill ${
                    authMe.role === "admin"
                      ? "pill-ok"
                      : authMe.role === "reviewer"
                        ? "pill-hybrid"
                        : "pill-warn"
                  }`}
                  title={`身份：${authMe.caller_id} · 方式：${authMe.auth_method}${!canWrite ? "（只读权限）" : ""}`}
                >
                  {authMe.role === "reader"
                    ? "只读 · reader"
                    : authMe.role === "reviewer"
                      ? "reviewer"
                      : "admin"}
                </span>
              ) : null}
              {authMode === "api_key" && !hasApiKey ? (
                <span className="dot dot-warn" title="网关已启用鉴权，尚未填写凭证" />
              ) : null}
            </button>

            {popoverOpen ? (
              <div ref={popRef} className="popover" role="dialog" aria-label="系统就绪详情">
                <div className="popover-head">
                  <span className="popover-title">网关与底座就绪态</span>
                  <span className={`pill ${isReady && !hasPendingOutbox ? "pill-ok" : "pill-warn"}`}>
                    <span className={`dot ${readyDot}`} aria-hidden="true" />
                    <span>
                      {isChecking
                        ? "检测中…"
                        : hasPendingOutbox
                          ? "就绪 · 待同步"
                          : isReady
                            ? "服务就绪"
                            : isDegraded
                              ? "服务降级"
                              : isUnauth
                                ? "需要认证"
                                : isForbidden
                                  ? "访问受限"
                                  : "服务降级"}
                    </span>
                  </span>
                </div>

                {readiness ? (
                  <div className="kv-grid">
                    <span className="kv-k">PostgreSQL 硬门控</span>
                    <span className="kv-v mono">
                      {readiness.postgres_ok ? "正常" : "不可用"}
                    </span>
                    <span className="kv-k">向量索引 ({readiness.retrieval_backend})</span>
                    <span className="kv-v mono">{readiness.index_ok ? "正常" : "不可用"}</span>
                    <span className="kv-k">就绪文档</span>
                    <span className="kv-v mono">{readiness.documents_ready}</span>
                    <span className="kv-k">活跃解析块</span>
                    <span className="kv-v mono">{readiness.active_blocks}</span>
                    <span className="kv-k">放行物性</span>
                    <span className="kv-v mono">{readiness.searchable_properties}</span>
                    <span className="kv-k">待同步队列</span>
                    <span className="kv-v mono">
                      {readiness.outbox_pending === 0 ? "0（已同步）" : readiness.outbox_pending}
                    </span>
                  </div>
                ) : null}

                {readinessError ? (
                  <FourElementCallout
                    error={readinessError}
                    onRetry={() => void refreshReadiness()}
                    onOpenCredentials={openCredentialModal}
                    retryLabel="重新检测"
                  />
                ) : null}

                <div className="popover-actions">
                  <span className="section-note" title="GET /readyz">
                    就绪探针 · /readyz
                  </span>
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={readinessLoading}
                    onClick={() => void refreshReadiness()}
                  >
                    <IconRefresh size={12} />
                    <span>重新检测</span>
                  </button>
                </div>
              </div>
            ) : null}
          </div>
        </header>

        {authError ? (
          <div
            className="callout callout-err"
            role="alert"
            style={{
              margin: "12px 24px 0",
              display: "flex",
              alignItems: "center",
              justifyContent: "space-between",
              gap: 12,
              flexWrap: "wrap",
            }}
          >
            <div className="callout-title" style={{ marginBottom: 0 }}>
              <span className="dot dot-err" aria-hidden="true" />
              <span>{authError}</span>
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: 8, flexShrink: 0 }}>
              <button
                type="button"
                className="btn btn-sm btn-primary"
                onClick={openCredentialModal}
              >
                配置凭证
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={authMeLoading}
                onClick={() => void refreshAuthMe()}
              >
                {authMeLoading ? "验证中…" : "重试验证"}
              </button>
            </div>
          </div>
        ) : null}

        {children}
      </div>

      <EvidenceDrawer />
      <CredentialModal />
      <RevisionModal />
    </div>
  );
};
