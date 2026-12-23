import React, { useEffect, useRef, useState } from "react";
import { getStoredApiKey } from "../api/client";
import { usePortal } from "../state/PortalContext";
import { IconX } from "./Icons";

export const CredentialModal: React.FC = () => {
  const { credentialModalOpen, closeCredentialModal, scope, saveCredentials, resetCredentials } =
    usePortal();
  const [apiKeyInput, setApiKeyInput] = useState("");
  const [scopeInput, setScopeInput] = useState(scope);
  const [validationError, setValidationError] = useState<string | null>(null);
  const keyRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (!credentialModalOpen) {
      setApiKeyInput("");
      setValidationError(null);
      return;
    }
    setApiKeyInput(getStoredApiKey());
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

  const handleSave = (e: React.FormEvent) => {
    e.preventDefault();
    const cleanedScope = scopeInput.trim();
    if (!cleanedScope) {
      setValidationError("保存未执行：数据作用域（caller_scope_filter）不能为空；请输入有效作用域（默认 public）。");
      return;
    }
    saveCredentials(apiKeyInput, cleanedScope);
    closeCredentialModal();
  };

  const handleReset = () => {
    resetCredentials();
    setApiKeyInput("");
    setScopeInput("public");
    setValidationError(null);
    closeCredentialModal();
  };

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
              权限与作用域裁决 100% 由服务端执行。API Key 仅暂存于当前标签页{" "}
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

        <div className="field">
          <label htmlFor="cred-key-input">API Key（服务端开启鉴权时必填）</label>
          <input
            ref={keyRef}
            id="cred-key-input"
            type="password"
            autoComplete="off"
            className="input mono"
            placeholder="pkb_live_••••••••••••"
            value={apiKeyInput}
            onChange={(e) => setApiKeyInput(e.target.value)}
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
          <button type="button" className="btn btn-sm btn-ghost" onClick={handleReset}>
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
