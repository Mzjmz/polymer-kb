import React, { useEffect, useRef, useState } from "react";
import { getStoredApiKey, getStoredAuthTokenType } from "../api/client";
import type { AuthTokenType, UserRole } from "../api/types";
import { usePortal } from "../state/PortalContext";
import { IconAlert, IconX } from "./Icons";

function formatRoleBadge(role: UserRole): { label: string; pillClass: string } {
  switch (role) {
    case "admin":
      return { label: "管理员 (admin)", pillClass: "pill-ok" };
    case "reviewer":
      return { label: "审核与写入 (reviewer)", pillClass: "pill-hybrid" };
    case "reader":
    default:
      return { label: "只读 (reader)", pillClass: "pill-warn" };
  }
}

export const CredentialModal: React.FC = () => {
  const {
    credentialModalOpen,
    closeCredentialModal,
    scope,
    authMe,
    authMeLoading,
    authError,
    oidcConfig,
    oidcBusy,
    startOidcLogin,
    saveCredentials,
    resetCredentials,
  } = usePortal();
  const [tokenType, setTokenType] = useState<AuthTokenType>("api_key");
  // Keep API Key and OIDC Bearer inputs isolated so switching tabs never leaks one into the other
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [bearerTokenInput, setBearerTokenInput] = useState("");
  const [scopeInput, setScopeInput] = useState(scope);
  const [validationError, setValidationError] = useState<string | null>(null);
  const keyRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!credentialModalOpen) {
      setApiKeyInput("");
      setBearerTokenInput("");
      setValidationError(null);
      return;
    }
    const storedType = getStoredAuthTokenType();
    const storedSecret = getStoredApiKey();
    setTokenType(storedType);
    if (storedType === "bearer") {
      setApiKeyInput("");
      setBearerTokenInput(storedSecret);
    } else {
      setApiKeyInput(storedSecret);
      setBearerTokenInput("");
    }
    setScopeInput(scope);
    setValidationError(null);
    window.setTimeout(() => keyRef.current?.focus(), 0);
  }, [credentialModalOpen, scope]);

  useEffect(() => {
    if (!credentialModalOpen) return;
    const root = document.documentElement;
    const prevCount = Number.parseInt(root.dataset.modalLockCount || "0", 10) || 0;
    if (prevCount === 0) {
      root.dataset.modalPrevOverflow = document.body.style.overflow;
      document.body.style.overflow = "hidden";
    }
    root.dataset.modalLockCount = String(prevCount + 1);
    return () => {
      const current = Number.parseInt(root.dataset.modalLockCount || "0", 10) || 0;
      const next = Math.max(0, current - 1);
      if (next === 0) {
        document.body.style.overflow = root.dataset.modalPrevOverflow ?? "";
        delete root.dataset.modalLockCount;
        delete root.dataset.modalPrevOverflow;
      } else {
        root.dataset.modalLockCount = String(next);
      }
    };
  }, [credentialModalOpen]);

  useEffect(() => {
    if (!credentialModalOpen) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        closeCredentialModal();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [credentialModalOpen, closeCredentialModal]);

  if (!credentialModalOpen) return null;

  const activeSecret = tokenType === "bearer" ? bearerTokenInput : apiKeyInput;

  const handleSave = (e: React.FormEvent) => {
    e.preventDefault();
    const cleanedScope = scopeInput.trim();
    if (!cleanedScope) {
      setValidationError("保存未执行：数据作用域（caller_scope_filter）不能为空；请输入有效作用域（默认 public）。");
      return;
    }
    saveCredentials(activeSecret, cleanedScope, tokenType);
    closeCredentialModal();
  };

  const handleReset = () => {
    resetCredentials();
    setTokenType("api_key");
    setApiKeyInput("");
    setBearerTokenInput("");
    setScopeInput("public");
    setValidationError(null);
    closeCredentialModal();
  };

  const roleBadge = authMe ? formatRoleBadge(authMe.role) : null;

  return (
    <div
      className="modal-scrim"
      onClick={(e) => {
        if (e.target === e.currentTarget) closeCredentialModal();
      }}
    >
      <form
        className="modal-box"
        role="dialog"
        aria-modal="true"
        aria-labelledby="cred-modal-title"
        onSubmit={handleSave}
      >
        <div className="modal-head">
          <div>
            <h2 className="modal-title" id="cred-modal-title">
              访问凭证与作用域
            </h2>
            <p className="section-note" style={{ margin: "6px 0 0" }}>
              权限与作用域裁决 100% 由服务端执行。凭证仅暂存于当前标签页{" "}
              <span className="mono">sessionStorage</span>，关闭即清除，不写入 URL 或{" "}
              <span className="mono">localStorage</span>。
            </p>
          </div>
          <button
            type="button"
            className="btn btn-sm btn-ghost"
            onClick={closeCredentialModal}
            aria-label="关闭凭证弹窗"
          >
            <IconX size={13} />
          </button>
        </div>

        {authError ? (
          <div className="callout callout-err" role="alert" style={{ marginBottom: 12 }}>
            <div className="callout-title">
              <IconAlert size={14} />
              <span>{authError}</span>
            </div>
          </div>
        ) : null}

        {authMeLoading ? (
          <div className="section-note" role="status" style={{ marginBottom: 12 }}>
            正在识别当前身份与角色权限…
          </div>
        ) : authMe ? (
          <div className="cred-identity-box" role="status" aria-label="当前已识别身份">
            <div className="cred-identity-head">
              <span className="kv-k">当前身份</span>
              <span className="mono" style={{ fontWeight: 600 }}>
                {authMe.caller_id || "anonymous"}
              </span>
              {roleBadge ? <span className={`pill ${roleBadge.pillClass}`}>{roleBadge.label}</span> : null}
              <span className="cond-tag mono">
                {authMe.auth_method === "oidc"
                  ? "OIDC Bearer"
                  : authMe.auth_method === "api_key"
                    ? "API Key"
                    : "免鉴权"}
              </span>
            </div>
            {authMe.allowed_scopes && authMe.allowed_scopes.length > 0 ? (
              <div className="cond-line" style={{ marginTop: 6 }}>
                <span className="section-note">已授权作用域：</span>
                {authMe.allowed_scopes.map((sc) => (
                  <span key={sc} className="cond-tag mono">
                    {sc}
                  </span>
                ))}
              </div>
            ) : null}
          </div>
        ) : null}

        <div className="field">
          <span className="field-label">凭证类型</span>
          <div className="filter-pill-group" role="tablist" aria-label="凭证认证方式切换">
            <button
              type="button"
              role="tab"
              aria-selected={tokenType === "api_key"}
              className={`filter-pill${tokenType === "api_key" ? " is-active" : ""}`}
              onClick={() => setTokenType("api_key")}
            >
              API Key
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tokenType === "bearer"}
              className={`filter-pill${tokenType === "bearer" ? " is-active" : ""}`}
              onClick={() => setTokenType("bearer")}
            >
              OIDC / JWT Bearer Token
            </button>
          </div>
        </div>

        {tokenType === "bearer" ? (
          <div className="cred-identity-box" style={{ marginBottom: 12 }} aria-label="企业 SSO 登录入口">
            <div className="cred-identity-head" style={{ justifyContent: "space-between", gap: 8, flexWrap: "wrap" }}>
              <div>
                <div style={{ fontWeight: 600, fontSize: 13 }}>企业 SSO（OIDC PKCE S256）</div>
                <div className="section-note" style={{ margin: "2px 0 0" }}>
                  {oidcConfig?.enabled
                    ? "通过浏览器标准 Authorization Code + PKCE (S256) 安全登录，无需粘贴密钥。"
                    : "管理员配置 GATEWAY_OIDC_BROWSER_* 环境变量后即可开启一键登录；当前可继续在下方粘贴 Token。"}
                </div>
              </div>
              {oidcConfig?.enabled ? (
                <button
                  type="button"
                  className="btn btn-primary btn-sm"
                  disabled={oidcBusy}
                  onClick={() => void startOidcLogin()}
                >
                  {oidcBusy ? "正在跳转 SSO…" : "通过企业 SSO（OIDC PKCE）登录"}
                </button>
              ) : (
                <span className="pill pill-subtle">未启用 SSO</span>
              )}
            </div>
          </div>
        ) : null}

        <div className="field">
          <label htmlFor="cred-key-input">
            {tokenType === "bearer"
              ? "OIDC / JWT Bearer Token（发送 Authorization: Bearer）"
              : "API Key（发送 X-API-Key，服务端开启鉴权时必填）"}
          </label>
          <input
            ref={keyRef}
            id="cred-key-input"
            type="password"
            autoComplete="off"
            className="input mono"
            placeholder={
              tokenType === "bearer" ? "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9…" : "pkb_live_••••••••••••"
            }
            value={activeSecret}
            onChange={(e) => {
              if (tokenType === "bearer") {
                setBearerTokenInput(e.target.value);
              } else {
                setApiKeyInput(e.target.value);
              }
            }}
          />
        </div>

        <div className="field">
          <label htmlFor="cred-scope-input">数据作用域（caller_scope_filter）</label>
          <input
            id="cred-scope-input"
            type="text"
            className={`input mono${validationError ? " input-error" : ""}`}
            placeholder="public"
            value={scopeInput}
            onChange={(e) => {
              setScopeInput(e.target.value);
              if (validationError) setValidationError(null);
            }}
          />
          {validationError ? (
            <div className="error-inline" role="alert">
              {validationError}
            </div>
          ) : null}
        </div>

        <div className="modal-foot">
          <button
            type="button"
            className="btn btn-sm btn-ghost"
            onClick={handleReset}
            title="登出并清除当前 API Key / OIDC Bearer 凭证"
          >
            清除凭证并重置为 public
          </button>
          <button type="submit" className="btn btn-primary btn-sm">
            保存并刷新状态
          </button>
        </div>
      </form>
    </div>
  );
};
