import React from "react";
import type { StructuredError } from "../api/types";
import { IconAlert, IconKey, IconRefresh } from "./Icons";

interface FourElementCalloutProps {
  error: StructuredError;
  onRetry?: () => void;
  onOpenCredentials?: () => void;
  onDismiss?: () => void;
  retryLabel?: string;
}

export const FourElementCallout: React.FC<FourElementCalloutProps> = ({
  error,
  onRetry,
  onOpenCredentials,
  onDismiss,
  retryLabel = "重试",
}) => {
  const isWarn = error.kind === "cancelled" || error.kind === "degraded" || error.kind === "rate_limited";
  const toneClass = isWarn ? "callout-warn" : "callout-err";
  const dotClass = isWarn ? "dot-warn" : "dot-err";

  return (
    <div
      className={`callout ${toneClass}`}
      role={isWarn ? "status" : "alert"}
      aria-live={isWarn ? "polite" : "assertive"}
    >
      <div className="callout-head">
        <div className="callout-title">
          <span className={`dot ${dotClass}`} aria-hidden="true" />
          <IconAlert size={15} />
          <span>{error.step}</span>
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
