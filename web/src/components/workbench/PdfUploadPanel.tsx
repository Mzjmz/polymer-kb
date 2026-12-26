import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiClientError, apiClient } from "../../api/client";
import type {
  DocumentUploadDocType,
  DocumentUploadJobStatus,
  DocumentUploadJobStatusValue,
  StructuredError,
} from "../../api/types";
import { usePortal } from "../../state/PortalContext";
import { EXTENDED_POLYMER_FAMILIES, formatPolymerFamilyLabel } from "../../utils/format";
import { FourElementCallout } from "../FourElementCallout";
import { IconAlert, IconCheck, IconRefresh, IconX } from "../Icons";

const MAX_PDF_BYTES = 30 * 1024 * 1024;
const POLL_INTERVAL_MS = 1200;

const UPLOAD_DOC_TYPES: Array<{ value: DocumentUploadDocType; label: string }> = [
  { value: "TDS", label: "TDS 物性表" },
  { value: "PAPER", label: "学术论文" },
  { value: "PATENT", label: "专利文献" },
  { value: "PROJECT_REPORT", label: "课题报告" },
];

const STAGE_STEPS: Array<{ key: DocumentUploadJobStatusValue; label: string }> = [
  { key: "queued", label: "排队中" },
  { key: "parsing", label: "解析中" },
  { key: "ingesting", label: "写库中" },
  { key: "syncing", label: "同步中" },
  { key: "completed", label: "完成" },
];

function getStageIndex(status: DocumentUploadJobStatusValue): number {
  const idx = STAGE_STEPS.findIndex((s) => s.key === status);
  return idx >= 0 ? idx : -1;
}

function formatJobStatusLabel(status: DocumentUploadJobStatusValue): string {
  switch (status) {
    case "queued":
      return "排队中";
    case "parsing":
      return "解析中";
    case "ingesting":
      return "写库中";
    case "syncing":
      return "同步中";
    case "completed":
      return "已完成";
    case "failed":
      return "失败";
    default:
      return status;
  }
}

export interface PdfUploadPanelProps {
  title?: string;
  compact?: boolean;
  hideFrozenBanner?: boolean;
  onCompleted?: (job: DocumentUploadJobStatus) => void;
}

export const PdfUploadPanel: React.FC<PdfUploadPanelProps> = ({
  title = "在线 TDS / 文献 PDF 解析入库",
  compact = false,
  hideFrozenBanner = false,
  onCompleted,
}) => {
  const {
    scope,
    credVersion,
    polymerFamilies,
    catalogOverview,
    canWrite,
    authMeLoading,
    openCredentialModal,
    refreshCatalogOverview,
  } = usePortal();

  const isFrozenV1 =
    catalogOverview != null &&
    (catalogOverview.db_name?.toLowerCase() === "polymer_kb" ||
      catalogOverview.profile?.toLowerCase() === "v1");

  const familyOptions = useMemo(() => {
    const merged = new Set<string>([...polymerFamilies, ...EXTENDED_POLYMER_FAMILIES]);
    return Array.from(merged);
  }, [polymerFamilies]);

  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const pollTimerRef = useRef<number | null>(null);
  const pollAbortRef = useRef<AbortController | null>(null);
  const uploadAbortRef = useRef<AbortController | null>(null);
  const jobsAbortRef = useRef<AbortController | null>(null);
  const runEpochRef = useRef(0);
  const completedCallbackFiredRef = useRef<Set<string>>(new Set());
  const onCompletedRef = useRef(onCompleted);
  const refreshOverviewRef = useRef(refreshCatalogOverview);

  useEffect(() => {
    onCompletedRef.current = onCompleted;
  }, [onCompleted]);

  useEffect(() => {
    refreshOverviewRef.current = refreshCatalogOverview;
  }, [refreshCatalogOverview]);

  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [dragActive, setDragActive] = useState(false);
  const [docType, setDocType] = useState<DocumentUploadDocType>("TDS");
  const [polymerFamily, setPolymerFamily] = useState<string>("PA66");
  const [docTitle, setDocTitle] = useState<string>("");
  const [manufacturer, setManufacturer] = useState<string>("");
  const [syncAfterIngest, setSyncAfterIngest] = useState<boolean>(true);

  const [validationWarning, setValidationWarning] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [activeJob, setActiveJob] = useState<DocumentUploadJobStatus | null>(null);
  const [recentJobs, setRecentJobs] = useState<DocumentUploadJobStatus[]>([]);
  const [jobsError, setJobsError] = useState<StructuredError | null>(null);
  const [error, setError] = useState<StructuredError | null>(null);

  const stopPolling = useCallback(() => {
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    if (pollAbortRef.current) {
      pollAbortRef.current.abort();
      pollAbortRef.current = null;
    }
  }, []);

  const loadRecentJobs = useCallback(async () => {
    jobsAbortRef.current?.abort();
    const ctrl = new AbortController();
    jobsAbortRef.current = ctrl;
    const epoch = runEpochRef.current;
    setJobsError(null);
    try {
      const res = await apiClient.listDocumentUploadJobs(
        { caller_scope_filter: scope, limit: 10 },
        ctrl.signal,
      );
      if (epoch !== runEpochRef.current || ctrl.signal.aborted) return;
      setRecentJobs(res.data.jobs ?? []);
    } catch (err) {
      if (epoch !== runEpochRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      if (err instanceof ApiClientError) {
        setJobsError(err.structured);
      } else {
        setJobsError({
          kind: "network",
          step: "上传任务列表加载失败",
          reason: "无法连接网关读取近期 PDF 解析作业",
          impact: "已提交任务与新文件上传不受影响",
          nextStep: "请点击重试或检查网关服务状态。",
          retryable: true,
        });
      }
    }
  }, [scope]);

  // Strict scope/credential switch cleanup: stop polling and clear state
  useEffect(() => {
    runEpochRef.current += 1;
    stopPolling();
    uploadAbortRef.current?.abort();
    uploadAbortRef.current = null;
    jobsAbortRef.current?.abort();
    jobsAbortRef.current = null;
    setSelectedFile(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
    setValidationWarning(null);
    setSubmitting(false);
    setActiveJob(null);
    setRecentJobs([]);
    setJobsError(null);
    setError(null);
    completedCallbackFiredRef.current.clear();
  }, [scope, credVersion, stopPolling]);

  useEffect(() => {
    void loadRecentJobs();
    return () => {
      stopPolling();
      uploadAbortRef.current?.abort();
      jobsAbortRef.current?.abort();
    };
  }, [loadRecentJobs, stopPolling]);

  const schedulePoll = useCallback(
    (jobId: string, epoch: number) => {
      stopPolling();
      const pollOnce = async () => {
        if (epoch !== runEpochRef.current) return;
        const ctrl = new AbortController();
        pollAbortRef.current = ctrl;
        try {
          const res = await apiClient.getDocumentUploadJob(jobId, scope, ctrl.signal);
          if (epoch !== runEpochRef.current || ctrl.signal.aborted) return;
          const job = res.data;
          setActiveJob(job);
          setRecentJobs((prev) => {
            const rest = prev.filter((item) => item.job_id !== job.job_id);
            return [job, ...rest].slice(0, 10);
          });

          if (job.status === "completed") {
            stopPolling();
            if (!completedCallbackFiredRef.current.has(job.job_id)) {
              completedCallbackFiredRef.current.add(job.job_id);
              if (onCompletedRef.current) {
                onCompletedRef.current(job);
              } else {
                void refreshOverviewRef.current();
              }
            }
          } else if (job.status === "failed") {
            stopPolling();
          } else {
            pollTimerRef.current = window.setTimeout(() => void pollOnce(), POLL_INTERVAL_MS);
          }
        } catch (err) {
          if (epoch !== runEpochRef.current || ctrl.signal.aborted) return;
          if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
          stopPolling();
          if (err instanceof ApiClientError) {
            setError(err.structured);
          } else {
            setError({
              kind: "network",
              step: "入库任务轮询中断",
              reason: `无法查询任务 ${jobId} 的最新状态`,
              impact: "后端解析任务可能仍在继续执行",
              nextStep: "请稍后点击“刷新状态”查看进度。",
              retryable: true,
            });
          }
        }
      };

      pollTimerRef.current = window.setTimeout(() => void pollOnce(), 350);
    },
    [scope, stopPolling],
  );

  const validateAndPickFile = (file: File | null) => {
    setError(null);
    setValidationWarning(null);
    if (!file) {
      setSelectedFile(null);
      return;
    }
    const lowerName = file.name.trim().toLowerCase();
    if (!lowerName.endsWith(".pdf")) {
      setSelectedFile(null);
      setValidationWarning(`仅支持 .pdf 格式文件，当前文件为“${file.name}”。`);
      if (fileInputRef.current) fileInputRef.current.value = "";
      return;
    }
    if (file.size > MAX_PDF_BYTES) {
      setSelectedFile(null);
      const mb = (file.size / (1024 * 1024)).toFixed(1);
      setValidationWarning(`文件大小为 ${mb} MiB，超过单文件 30 MiB 上限，请拆分或压缩后上传。`);
      if (fileInputRef.current) fileInputRef.current.value = "";
      return;
    }
    setSelectedFile(file);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedFile || submitting) return;

    const epoch = runEpochRef.current;
    stopPolling();
    uploadAbortRef.current?.abort();
    const ctrl = new AbortController();
    uploadAbortRef.current = ctrl;

    setSubmitting(true);
    setError(null);
    setValidationWarning(null);

    try {
      const res = await apiClient.uploadDocumentPdf(
        selectedFile,
        {
          doc_type: docType,
          polymer_family: polymerFamily,
          caller_scope_filter: scope,
          title: docTitle || null,
          manufacturer: manufacturer || null,
          sync: syncAfterIngest,
          allow_v1_write: false,
        },
        ctrl.signal,
      );
      if (epoch !== runEpochRef.current || ctrl.signal.aborted) return;
      const job = res.data;
      setActiveJob(job);
      setRecentJobs((prev) => {
        const rest = prev.filter((item) => item.job_id !== job.job_id);
        return [job, ...rest].slice(0, 10);
      });

      if (job.status === "completed") {
        if (!completedCallbackFiredRef.current.has(job.job_id)) {
          completedCallbackFiredRef.current.add(job.job_id);
          if (onCompletedRef.current) {
            onCompletedRef.current(job);
          } else {
            void refreshOverviewRef.current();
          }
        }
      } else if (job.status !== "failed") {
        schedulePoll(job.job_id, epoch);
      }
    } catch (err) {
      if (epoch !== runEpochRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      if (err instanceof ApiClientError) {
        setError(err.structured);
      } else {
        setError({
          kind: "network",
          step: "PDF 上传未完成",
          reason: "与知识库网关连接中断，未能提交 PDF 解析作业",
          impact: "本地文件未受影响，知识库数据未发生变更",
          nextStep: "请检查服务就绪状态后重新提交。",
          retryable: true,
        });
      }
    } finally {
      if (epoch === runEpochRef.current && !ctrl.signal.aborted) {
        setSubmitting(false);
      }
    }
  };

  const activeStageIdx = activeJob ? getStageIndex(activeJob.status) : -1;
  const isJobRunning =
    activeJob !== null &&
    activeJob.status !== "completed" &&
    activeJob.status !== "failed";

  return (
    <section
      className={compact ? "pdf-upload-panel is-compact" : "surface-panel pdf-upload-panel"}
      aria-label={title}
    >
      <div className="section-head">
        <div className="section-title">
          <span className="dot dot-hybrid" aria-hidden="true" />
          <span>{title}</span>
          <span className="section-note mono">POST /api/v1/documents/upload</span>
        </div>
        <button
          type="button"
          className="btn btn-sm btn-ghost"
          onClick={() => void loadRecentJobs()}
          aria-label="刷新上传任务列表"
        >
          <IconRefresh size={13} />
          <span>刷新任务</span>
        </button>
      </div>

      {jobsError ? (
        <div style={{ marginBottom: 12 }}>
          <FourElementCallout
            error={jobsError}
            compact
            retryLabel="重试加载任务列表"
            onRetry={() => void loadRecentJobs()}
            onOpenCredentials={openCredentialModal}
          />
          <button
            type="button"
            className="btn btn-sm btn-ghost"
            style={{ marginTop: 4 }}
            onClick={() => setJobsError(null)}
          >
            关闭提示
          </button>
        </div>
      ) : null}

      {!authMeLoading && !canWrite ? (
        <div className="callout callout-warn" role="status" style={{ marginBottom: 12 }}>
          <div className="callout-title">
            <IconAlert size={14} />
            <span>当前账号为只读权限（reader），已禁用文档上传与入库操作。</span>
          </div>
        </div>
      ) : null}

      {!hideFrozenBanner && isFrozenV1 ? (
        <div className="frozen-v1-banner" role="status">
          <IconAlert size={15} />
          <span>
            当前连接为冻结基准库 <strong>polymer_kb (v1)</strong>，在线 PDF 入库、批次克隆/湿实验回填与周报导入写操作默认会被服务端护栏拦截（HTTP 409）。请以活库（如 <code className="mono">polymer_kb_stress100</code>）启动网关后再执行写入。
          </span>
        </div>
      ) : null}

      <form onSubmit={(e) => void handleSubmit(e)}>
        <div
          className={`wb-dropzone${dragActive ? " is-dragover" : ""}`}
          onDragOver={(e) => {
            e.preventDefault();
            setDragActive(true);
          }}
          onDragLeave={() => setDragActive(false)}
          onDrop={(e) => {
            e.preventDefault();
            setDragActive(false);
            const dropped = e.dataTransfer.files?.[0] ?? null;
            validateAndPickFile(dropped);
          }}
        >
          <div className="wb-dropzone-title">
            {selectedFile
              ? `已选择 PDF：${selectedFile.name} (${(selectedFile.size / 1024).toFixed(1)} KB)`
              : "拖拽 .pdf 文档（TDS / 学术论文 / 专利 / 课题报告）到此处，上限 30 MiB"}
          </div>
          <div className="wb-dropzone-actions" style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", justifyContent: "center" }}>
            <input
              ref={fileInputRef}
              id="pdf-upload-file-input"
              type="file"
              accept=".pdf,application/pdf"
              aria-label="选择 PDF 文档"
              onChange={(e) => validateAndPickFile(e.target.files?.[0] ?? null)}
            />
            {selectedFile ? (
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => validateAndPickFile(null)}
                aria-label="清除已选 PDF"
              >
                <IconX size={12} />
                <span>移除</span>
              </button>
            ) : null}
          </div>
        </div>

        {validationWarning ? (
          <div className="warnings-strip" role="alert" style={{ marginTop: 10 }}>
            <div className="warning-item">
              <IconAlert size={14} />
              <span>{validationWarning}</span>
            </div>
          </div>
        ) : null}

        <div className="form-grid-top" style={{ marginTop: 12 }}>
          <div className="form-inline-field">
            <label htmlFor="pdf-doc-type">文档类型</label>
            <select
              id="pdf-doc-type"
              className="select"
              value={docType}
              onChange={(e) => setDocType(e.target.value as DocumentUploadDocType)}
            >
              {UPLOAD_DOC_TYPES.map((dt) => (
                <option key={dt.value} value={dt.value}>
                  {dt.value} · {dt.label}
                </option>
              ))}
            </select>
          </div>

          <div className="form-inline-field">
            <label htmlFor="pdf-polymer-family">材料家族（{familyOptions.length} 族）</label>
            <select
              id="pdf-polymer-family"
              className="select"
              value={polymerFamily}
              onChange={(e) => setPolymerFamily(e.target.value)}
            >
              {familyOptions.map((code) => (
                <option key={code} value={code}>
                  {code} · {formatPolymerFamilyLabel(code)}
                </option>
              ))}
            </select>
          </div>

          <div className="form-inline-field" style={{ flex: "1 1 180px" }}>
            <label htmlFor="pdf-doc-title">文档标题（可选）</label>
            <input
              id="pdf-doc-title"
              className="input"
              placeholder="如 Zytel 70G33L TDS 2026"
              value={docTitle}
              onChange={(e) => setDocTitle(e.target.value)}
            />
          </div>

          <div className="form-inline-field" style={{ flex: "1 1 160px" }}>
            <label htmlFor="pdf-manufacturer">厂商（可选）</label>
            <input
              id="pdf-manufacturer"
              className="input"
              placeholder="如 DuPont / BASF"
              value={manufacturer}
              onChange={(e) => setManufacturer(e.target.value)}
            />
          </div>
        </div>

        <div className="wb-action-bar">
          <label className="switch-inline">
            <input
              type="checkbox"
              checked={syncAfterIngest}
              onChange={(e) => setSyncAfterIngest(e.target.checked)}
            />
            <span>入库后自动同步向量库 (sync)</span>
          </label>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
            {activeJob && isJobRunning ? (
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => schedulePoll(activeJob.job_id, runEpochRef.current)}
              >
                刷新状态
              </button>
            ) : null}
            <button
              type="submit"
              className="btn btn-primary"
              disabled={!canWrite || !selectedFile || submitting}
              title={!canWrite ? "只读角色 (reader) 无法上传文档" : undefined}
            >
              {submitting ? "提交中…" : "上传并解析入库"}
            </button>
          </div>
        </div>
      </form>

      {error ? (
        <div style={{ marginTop: 12 }}>
          <FourElementCallout
            error={error}
            onOpenCredentials={openCredentialModal}
          />
        </div>
      ) : null}

      {activeJob ? (
        <div
          className={`callout ${
            activeJob.status === "failed"
              ? "callout-err"
              : activeJob.status === "completed"
                ? "callout-ok"
                : "callout-accent"
          }`}
          role="status"
          aria-live="polite"
          style={{ marginTop: 14 }}
        >
          <div className="callout-head">
            <div className="callout-title">
              {activeJob.status === "completed" ? (
                <IconCheck size={14} />
              ) : activeJob.status === "failed" ? (
                <IconAlert size={14} />
              ) : (
                <span className="pulse-ring" aria-hidden="true" />
              )}
              <span>
                任务 <strong className="mono">{activeJob.job_id}</strong> · {activeJob.file_name}
              </span>
              <span
                className={`pill ${
                  activeJob.status === "completed"
                    ? "pill-ok"
                    : activeJob.status === "failed"
                      ? "pill-err"
                      : "pill-hybrid"
                }`}
              >
                {formatJobStatusLabel(activeJob.status)}
              </span>
              {activeJob.parser_backend ? (
                <span
                  className={`pill mono ${
                    activeJob.parser_backend === "pypdf_fallback" ? "pill-warn" : "pill-ok"
                  }`}
                >
                  {activeJob.parser_backend === "pypdf_fallback"
                    ? "pypdf_fallback 降级解析"
                    : "mineru 精细解析"}
                </span>
              ) : null}
            </div>
          </div>

          <div className="pdf-job-progress" aria-label="PDF 入库阶段进度">
            {STAGE_STEPS.map((step, idx) => {
              const isDone =
                activeJob.status === "completed" ||
                (activeStageIdx >= 0 && idx < activeStageIdx);
              const isCurrent =
                activeJob.status !== "completed" &&
                activeJob.status !== "failed" &&
                activeJob.status === step.key;
              return (
                <div
                  key={step.key}
                  className={`pdf-job-step${isDone ? " is-done" : ""}${isCurrent ? " is-current" : ""}`}
                >
                  <span className="pdf-job-step-dot mono">{isDone ? "✓" : idx + 1}</span>
                  <span>{step.label}</span>
                </div>
              );
            })}
          </div>

          <div className="section-note mono" style={{ marginTop: 8 }}>
            doc_id: {activeJob.doc_id ?? "—"} · 解析块: {activeJob.blocks_count} · 物性:{" "}
            {activeJob.properties_count} · Outbox: {activeJob.outbox_enqueued} · 已同步切片:{" "}
            {activeJob.synced_chunks}
          </div>

          {activeJob.parser_backend === "pypdf_fallback" ? (
            <div className="warning-item" style={{ marginTop: 8 }}>
              <IconAlert size={14} />
              <span>
                当前任务使用了 <strong>pypdf_fallback</strong> 降级文本解析（MinerU 不可用），表格结构与坐标框精度可能下降，建议后续抽查或复核入库物性。
              </span>
            </div>
          ) : null}

          {activeJob.error ? (
            <div className="warning-item" style={{ marginTop: 8, color: "var(--sem-err)" }}>
              <IconAlert size={14} />
              <span>任务失败原因：{activeJob.error}</span>
            </div>
          ) : null}

          {activeJob.warnings && activeJob.warnings.length > 0 ? (
            <div className="warnings-strip" style={{ marginTop: 8 }}>
              {activeJob.warnings.map((w, idx) => (
                <div key={idx} className="warning-item">
                  <IconAlert size={14} />
                  <span>{w}</span>
                </div>
              ))}
            </div>
          ) : null}
        </div>
      ) : null}

      {recentJobs.length > 0 ? (
        <details className="raw-echo-details" style={{ marginTop: 12 }}>
          <summary className="raw-echo-summary">
            近期上传作业记录（{recentJobs.length} 条）
          </summary>
          <div className="raw-echo-body">
            <div className="table-frame">
              <table>
                <thead>
                  <tr>
                    <th>文件 / 作业号</th>
                    <th>类型 / 家族</th>
                    <th>解析器</th>
                    <th>状态</th>
                    <th className="num">块 / 物性</th>
                  </tr>
                </thead>
                <tbody>
                  {recentJobs.map((job) => (
                    <tr key={job.job_id}>
                      <td>
                        <div style={{ fontWeight: 500 }}>{job.file_name}</div>
                        <div className="section-note mono">{job.job_id}</div>
                      </td>
                      <td>
                        <span className="cond-tag mono">{job.doc_type}</span>{" "}
                        <span className="cond-tag mono">{job.polymer_family}</span>
                      </td>
                      <td className="mono">{job.parser_backend ?? "—"}</td>
                      <td>
                        <span
                          className={`pill ${
                            job.status === "completed"
                              ? "pill-ok"
                              : job.status === "failed"
                                ? "pill-err"
                                : "pill-subtle"
                          }`}
                        >
                          {formatJobStatusLabel(job.status)}
                        </span>
                      </td>
                      <td className="num mono">
                        {job.blocks_count} / {job.properties_count}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </details>
      ) : null}
    </section>
  );
};
