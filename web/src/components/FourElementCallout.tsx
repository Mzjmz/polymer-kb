import React from "react";
import type { StructuredError } from "../api/types";
import { IconKey, IconRefresh } from "./Icons";

interface FourElementCalloutProps {
  error: StructuredError;
  onRetry?: () => void;
  onOpenCredentials?: () => void;
  onDismiss?: () => void;
  retryLabel?: string;
  compact?: boolean;
}

function headerLabelForKind(kind: StructuredError["kind"]): string {
  switch (kind) {
    case "validation":
      return "输入校验提示";
    case "unauthorized":
      return "需要身份认证";
    case "forbidden":
      return "访问受限";
    case "rate_limited":
      return "请求频率受限";
    case "cancelled":
      return "等待已中断";
    case "degraded":
      return "服务状态提醒";
    case "not_found":
      return "资源未找到";
    case "network":
      return "连接异常";
    default:
      return "执行异常";
  }
}

export const FourElementCallout: React.FC<FourElementCalloutProps> = ({
  error,
  onRetry,
  onOpenCredentials,
  onDismiss,
  retryLabel = "重试",
  compact = false,
}) => {
  const isWarn =
    error.kind === "cancelled" ||
    error.kind === "degraded" ||
    error.kind === "rate_limited" ||
    (compact && error.kind === "validation");
  const toneClass = isWarn ? "callout-warn" : "callout-err";
  const dotClass = isWarn ? "dot-warn" : "dot-err";

  if (compact) {
    return (
      <div
        className={`callout callout-compact ${toneClass}`}
        role={isWarn ? "status" : "alert"}
        aria-live={isWarn ? "polite" : "assertive"}
      >
        <div className="callout-head">
          <div className="callout-title">
            <span className={`dot ${dotClass}`} aria-hidden="true" />
            <span>{error.step}</span>
            <span className="callout-compact-sep" aria-hidden="true">
              —
            </span>
            <span className="callout-compact-reason">{error.reason}</span>
          </div>
          <div className="callout-actions">
            {error.needsCredentials && onOpenCredentials ? (
              <button type="button" className="btn btn-sm btn-primary" onClick={onOpenCredentials}>
                <IconKey size={13} />
                <span>打开凭证</span>
              </button>
            ) : null}
            {error.retryable && onRetry ? (
              <button type="button" className="btn btn-sm" onClick={onRetry}>
                <IconRefresh size={13} />
                <span>{retryLabel}</span>
              </button>
            ) : null}
            {onDismiss ? (
              <button type="button" className="btn btn-sm btn-ghost" onClick={onDismiss}>
                收起
              </button>
            ) : null}
          </div>
        </div>
        <div className="callout-compact-body">
          <span>影响：{error.impact}</span>
          <span aria-hidden="true"> · </span>
          <span>下一步：{error.nextStep}</span>
        </div>
      </div>
    );
  }

  return (
    <div
      className={`callout ${toneClass}`}
      role={isWarn ? "status" : "alert"}
      aria-live={isWarn ? "polite" : "assertive"}
    >
      <div className="callout-head">
        <div className="callout-title">
          <span className={`dot ${dotClass}`} aria-hidden="true" />
          <span>{headerLabelForKind(error.kind)}</span>
          {error.status ? <span className="pill pill-subtle mono">HTTP {error.status}</span> : null}
        </div>
        <div className="callout-actions">
          {error.needsCredentials && onOpenCredentials ? (
            <button type="button" className="btn btn-sm btn-primary" onClick={onOpenCredentials}>
              <IconKey size={13} />
              <span>打开凭证与作用域</span>
            </button>
          ) : null}
          {error.retryable && onRetry ? (
            <button type="button" className="btn btn-sm" onClick={onRetry}>
              <IconRefresh size={13} />
              <span>{retryLabel}</span>
            </button>
          ) : null}
          {onDismiss ? (
            <button type="button" className="btn btn-sm btn-ghost" onClick={onDismiss}>
              收起
            </button>
          ) : null}
        </div>
      </div>

      <dl className="four-el">
        <dt className="four-k">失败步骤</dt>
        <dd className="four-v">{error.step}</dd>
        <dt className="four-k">失败原因</dt>
        <dd className="four-v">{error.reason}</dd>
        <dt className="four-k">数据影响</dt>
        <dd className="four-v">{error.impact}</dd>
        <dt className="four-k">下一步</dt>
        <dd className="four-v">{error.nextStep}</dd>
      </dl>

      {error.requestId ? (
        <div className="section-note mono" style={{ marginTop: 8 }}>
          X-Request-ID: {error.requestId}
        </div>
      ) : null}
    </div>
  );
};
