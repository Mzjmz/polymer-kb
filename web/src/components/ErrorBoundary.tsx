import React from "react";

interface ErrorBoundaryState {
  hasError: boolean;
  errorMessage: string;
}

interface ErrorBoundaryProps {
  children: React.ReactNode;
}

export class ErrorBoundary extends React.Component<ErrorBoundaryProps, ErrorBoundaryState> {
  constructor(props: ErrorBoundaryProps) {
    super(props);
    this.state = { hasError: false, errorMessage: "" };
  }

  static getDerivedStateFromError(error: unknown): ErrorBoundaryState {
    const message =
      error instanceof Error
        ? error.message || error.name
        : typeof error === "string"
          ? error
          : "未知渲染异常";
    return { hasError: true, errorMessage: message };
  }

  override componentDidCatch(error: unknown, info: React.ErrorInfo): void {
    // Keep lightweight console diagnostics without leaking secrets.
    console.error("ErrorBoundary caught render error:", error, info.componentStack);
  }

  private handleReload = (): void => {
    window.location.reload();
  };

  private handleGoHome = (): void => {
    this.setState({ hasError: false, errorMessage: "" });
    window.location.assign("/");
  };

  override render(): React.ReactNode {
    if (!this.state.hasError) {
      return this.props.children;
    }

    return (
      <main className="error-boundary-shell" role="alert" aria-live="assertive">
        <div className="error-boundary-card">
          <div className="lead-kicker mono">
            <span className="dot dot-err" aria-hidden="true" />
            <span>UI RENDER ERROR // SAFETY FALLBACK</span>
          </div>
          <h1 className="page-h1" style={{ marginTop: 8 }}>
            页面渲染遇到意外错误
          </h1>
          <p className="page-desc" style={{ marginTop: 8 }}>
            当前界面未能完成渲染。你的后端知识库数据未受任何影响，可尝试重新加载页面或返回问答首页。
          </p>
          {this.state.errorMessage ? (
            <pre className="code-pre mono error-boundary-detail">{this.state.errorMessage}</pre>
          ) : null}
          <div className="error-boundary-actions">
            <button type="button" className="btn btn-primary" onClick={this.handleReload}>
              重新加载页面
            </button>
            <button type="button" className="btn" onClick={this.handleGoHome}>
              返回问答首页
            </button>
          </div>
        </div>
      </main>
    );
  }
}

export default ErrorBoundary;
