import React, { useEffect, useMemo, useRef, useState } from "react";
import { ApiClientError, apiClient } from "../../api/client";
import type {
  CloneRunResponse,
  ExperimentRunInput,
  ProjectImportResponse,
  ProjectListEntry,
  ReportDraftExtractResponse,
  StructuredError,
} from "../../api/types";
import { usePortal } from "../../state/PortalContext";
import { FourElementCallout } from "../FourElementCallout";
import { IconAlert, IconCheck } from "../Icons";

interface ImportDraftTabProps {
  projects: ProjectListEntry[];
  selectedProjectCode: string;
  onSelectProject: (code: string) => void;
  onProjectMutated: (projectCode?: string) => void;
}

export const ImportDraftTab: React.FC<ImportDraftTabProps> = ({
  projects,
  selectedProjectCode,
  onSelectProject,
  onProjectMutated,
}) => {
  const { scope, credVersion, openCredentialModal, refreshCatalogOverview } = usePortal();

  // Card 1: Template & Excel/JSON Import
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const reportFileInputRef = useRef<HTMLInputElement | null>(null);
  const [downloadingTpl, setDownloadingTpl] = useState(false);
  const [tplStatus, setTplStatus] = useState<string | null>(null);
  const [importFile, setImportFile] = useState<File | null>(null);
  const [dragActive, setDragActive] = useState(false);
  const [lastImportWasDryRun, setLastImportWasDryRun] = useState(true);
  const [importSync, setImportSync] = useState(false);
  const [importing, setImporting] = useState(false);
  const [importResult, setImportResult] = useState<ProjectImportResponse | null>(null);
  const [importError, setImportError] = useState<StructuredError | null>(null);

  // Card 2: Unstructured Report Extract & Human Confirm
  const [draftProjectCode, setDraftProjectCode] = useState(selectedProjectCode);
  const [reportFile, setReportFile] = useState<File | null>(null);
  const [useLlm, setUseLlm] = useState(true);
  const [extracting, setExtracting] = useState(false);
  const [extractResult, setExtractResult] = useState<ReportDraftExtractResponse | null>(null);
  const [extractError, setExtractError] = useState<StructuredError | null>(null);

  const [draftJsonText, setDraftJsonText] = useState("");
  const [reviewerNote, setReviewerNote] = useState("");
  const [confirmSync, setConfirmSync] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [confirmResult, setConfirmResult] = useState<CloneRunResponse | null>(null);
  const [confirmError, setConfirmError] = useState<StructuredError | null>(null);

  useEffect(() => {
    setImportFile(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
    setImportResult(null);
    setImportError(null);
    setTplStatus(null);
    setReportFile(null);
    if (reportFileInputRef.current) reportFileInputRef.current.value = "";
    setExtractResult(null);
    setExtractError(null);
    setDraftJsonText("");
    setReviewerNote("");
    setConfirmResult(null);
    setConfirmError(null);
    setDraftProjectCode("");
  }, [scope, credVersion]);

  useEffect(() => {
    if (selectedProjectCode) {
      setDraftProjectCode(selectedProjectCode);
    } else if (projects.length > 0) {
      setDraftProjectCode((prev) =>
        prev && projects.some((p) => p.project_code === prev) ? prev : projects[0].project_code,
      );
    } else {
      setDraftProjectCode("");
    }
  }, [selectedProjectCode, projects]);

  const effectiveDraftProject = draftProjectCode || selectedProjectCode;

  const jsonValidation = useMemo(() => {
    if (!draftJsonText.trim()) {
      return { ok: false as const, error: "JSON 内容不能为空", parsed: null };
    }
    try {
      const parsed = JSON.parse(draftJsonText) as unknown;
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
        return { ok: false as const, error: "草案根节点必须为 JSON 对象", parsed: null };
      }
      return { ok: true as const, error: null, parsed: parsed as ExperimentRunInput };
    } catch (err) {
      return {
        ok: false as const,
        error: err instanceof Error ? err.message : "JSON 语法错误",
        parsed: null,
      };
    }
  }, [draftJsonText]);

  const handleDownloadTemplate = async () => {
    if (downloadingTpl) return;
    setDownloadingTpl(true);
    setTplStatus(null);
    setImportError(null);
    try {
      const blob = await apiClient.downloadTemplateXlsx();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "polymer_kb_experiment_template.xlsx";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
      setTplStatus("已触发 7-Sheet Excel 模板下载 (polymer_kb_experiment_template.xlsx)。");
    } catch (err) {
      if (err instanceof ApiClientError) {
        setImportError(err.structured);
      } else {
        setImportError({
          kind: "network",
          step: "模板下载失败",
          reason: "无法从网关获取模板文件",
          impact: "未对知识库产生变更",
          nextStep: "请检查服务状态后重试。",
          retryable: true,
        });
      }
    } finally {
      setDownloadingTpl(false);
    }
  };

  const handleRunImport = async (dryRun: boolean) => {
    if (!importFile || importing) return;
    setLastImportWasDryRun(dryRun);
    setImporting(true);
    setImportError(null);
    try {
      const res = await apiClient.postImportProject(importFile, {
        dry_run: dryRun,
        sync: !dryRun && importSync,
      });
      setImportResult(res.data);
      if (!dryRun && res.data.valid) {
        onProjectMutated(res.data.project_code);
      }
    } catch (err) {
      if (err instanceof ApiClientError) {
        setImportError(err.structured);
      } else {
        setImportError({
          kind: "network",
          step: dryRun ? "导入预检失败" : "结构化导入失败",
          reason: "无法连接网关上传实验表格",
          impact: "本地文件未受影响",
          nextStep: "请检查服务连通性后重试。",
          retryable: true,
        });
      }
    } finally {
      setImporting(false);
    }
  };

  const handleExtractDraft = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!reportFile || extracting) return;
    const targetProject = effectiveDraftProject.trim();
    if (!targetProject) {
      setExtractError({
        kind: "validation",
        step: "抽取未发起",
        reason: "请先选择或填写目标课题编号 (project_code)",
        impact: "文件未上传",
        nextStep: "在课题下拉框中选择已有课题，或先导入新课题后再抽取周报。",
        retryable: false,
      });
      return;
    }

    setExtracting(true);
    setExtractError(null);
    setConfirmResult(null);
    setConfirmError(null);
    try {
      const res = await apiClient.postExtractReportDraft(targetProject, reportFile, {
        use_llm: useLlm,
      });
      setExtractResult(res.data);
      setDraftJsonText(JSON.stringify(res.data.draft, null, 2));
    } catch (err) {
      if (err instanceof ApiClientError) {
        setExtractError(err.structured);
      } else {
        setExtractError({
          kind: "network",
          step: "周报草案抽取失败",
          reason: "无法连接网关解析周报文档",
          impact: "课题库未产生写入",
          nextStep: "请检查服务状态后重试。",
          retryable: true,
        });
      }
    } finally {
      setExtracting(false);
    }
  };

  const handleConfirmDraft = async () => {
    if (!extractResult || !jsonValidation.ok || confirming) return;
    setConfirming(true);
    setConfirmError(null);
    try {
      const res = await apiClient.postConfirmReportDraft(
        extractResult.project_code,
        extractResult.review_id,
        {
          draft: jsonValidation.parsed,
          reviewer_note: reviewerNote.trim() || undefined,
          sync: confirmSync,
        },
      );
      setConfirmResult(res.data);
      onProjectMutated(extractResult.project_code);
      void refreshCatalogOverview();
    } catch (err) {
      if (err instanceof ApiClientError) {
        setConfirmError(err.structured);
      } else {
        setConfirmError({
          kind: "network",
          step: "人工确认写入失败",
          reason: "无法连接网关提交草案确认",
          impact: "你的 JSON 编辑内容已保留在编辑框内",
          nextStep: "请检查服务状态后重试。",
          retryable: true,
        });
      }
    } finally {
      setConfirming(false);
    }
  };

  return (
    <div className="wb-stack">
      {/* Card 1: 7-Sheet Excel Template & Structured Import */}
      <section className="surface-panel" aria-label="7-Sheet Excel 模板下载与结构化导入">
        <div className="section-head">
          <div className="section-title">
            <span className="dot dot-ok" aria-hidden="true" />
            <span>01 · 7-Sheet Excel 模板下载与结构化导入</span>
            <span className="section-note mono">POST /api/v1/projects/import</span>
          </div>
          <button
            type="button"
            className="btn btn-sm"
            disabled={downloadingTpl}
            onClick={() => void handleDownloadTemplate()}
          >
            {downloadingTpl ? "下载中…" : "下载 7-Sheet Excel 模板 (.xlsx)"}
          </button>
        </div>

        {tplStatus ? (
          <div className="section-note" role="status" style={{ marginBottom: 10 }}>
            {tplStatus}
          </div>
        ) : null}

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
            const dropped = e.dataTransfer.files?.[0];
            if (dropped) {
              setImportFile(dropped);
              setImportResult(null);
              setImportError(null);
            }
          }}
        >
          <div className="wb-dropzone-title">
            {importFile
              ? `已选择文件：${importFile.name} (${(importFile.size / 1024).toFixed(1)} KB)`
              : "拖拽 .xlsx 或 .json 实验数据文件到此处，或点击下方选择文件"}
          </div>
          <div className="wb-dropzone-actions">
            <input
              ref={fileInputRef}
              id="wb-import-file"
              type="file"
              accept=".xlsx,.json"
              aria-label="选择 Excel 或 JSON 实验文件"
              onChange={(e) => {
                const picked = e.target.files?.[0] ?? null;
                setImportFile(picked);
                setImportResult(null);
                setImportError(null);
              }}
            />
          </div>
        </div>

        <div className="wb-action-bar">
          <div style={{ display: "flex", alignItems: "center", gap: 14, flexWrap: "wrap" }}>
            <label className="switch-inline">
              <input
                type="checkbox"
                checked={importSync}
                onChange={(e) => setImportSync(e.target.checked)}
              />
              <span>写入后同步索引 (sync)</span>
            </label>
          </div>

          <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
            <button
              type="button"
              className="btn"
              disabled={!importFile || importing}
              onClick={() => void handleRunImport(true)}
            >
              {importing ? "处理中…" : "预检导入"}
            </button>
            <button
              type="button"
              className="btn btn-primary"
              disabled={!importFile || importing}
              onClick={() => void handleRunImport(false)}
            >
              {importing ? "导入中…" : "执行导入"}
            </button>
          </div>
        </div>

        {importError ? (
          <FourElementCallout
            error={importError}
            onRetry={() => void handleRunImport(lastImportWasDryRun)}
            onOpenCredentials={openCredentialModal}
          />
        ) : null}

        {importResult ? (
          <div
            className={`callout ${importResult.valid ? "callout-ok" : "callout-warn"}`}
            role="status"
          >
            <div className="callout-head">
              <div className="callout-title">
                {importResult.valid ? <IconCheck size={14} /> : <IconAlert size={14} />}
                <span>
                  {importResult.dry_run ? "结构化导入预检完成" : "结构化课题已写入"}：
                  <strong className="mono">{importResult.project_code}</strong>
                </span>
                <span className="cond-tag mono">{importResult.scope_tag}</span>
                <span className={`pill ${importResult.valid ? "pill-ok" : "pill-err"}`}>
                  {importResult.valid ? "校验通过" : "存在阻断项"}
                </span>
              </div>
            </div>
            <div className="callout-body">
              <div className="section-note mono">
                批次: {importResult.runs_imported} · 物性: {importResult.properties_imported} · 结论:{" "}
                {importResult.outcomes_imported} · Outbox: {importResult.outbox_enqueued}
              </div>

              {importResult.issues.length > 0 ? (
                <div className="table-frame" style={{ marginTop: 10 }}>
                  <table>
                    <thead>
                      <tr>
                        <th>级别</th>
                        <th>Sheet</th>
                        <th>批次</th>
                        <th>字段</th>
                        <th>校验详情</th>
                      </tr>
                    </thead>
                    <tbody>
                      {importResult.issues.map((iss, idx) => (
                        <tr key={idx}>
                          <td>
                            <span
                              className={`pill ${iss.severity === "error" ? "pill-err" : "pill-warn"}`}
                            >
                              {iss.severity}
                            </span>
                          </td>
                          <td className="mono">{iss.sheet ?? "—"}</td>
                          <td className="mono">{iss.run_code ?? "—"}</td>
                          <td className="mono">{iss.field ?? "—"}</td>
                          <td>{iss.message}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : null}

              {importResult.warnings.length > 0 ? (
                <div className="section-note" style={{ marginTop: 8 }}>
                  提示：{importResult.warnings.join("；")}
                </div>
              ) : null}
            </div>
          </div>
        ) : null}
      </section>

      {/* Card 2: Unstructured Weekly Report Extract & Human Confirm */}
      <section className="surface-panel" aria-label="非标周报抽取与人工确认流">
        <div className="section-head">
          <div className="section-title">
            <span className="dot dot-ref" aria-hidden="true" />
            <span>02 · 非标周报抽取与人工确认流</span>
            <span className="section-note mono">
              POST /api/v1/projects/{"{project}"}/report-drafts/extract → confirm
            </span>
          </div>
        </div>

        <form onSubmit={(e) => void handleExtractDraft(e)}>
          <div className="form-grid-top">
            <div className="form-inline-field" style={{ flex: "1 1 200px" }}>
              <label htmlFor="draft-project-select">归属实验课题</label>
              {projects.length > 0 ? (
                <select
                  id="draft-project-select"
                  className="select"
                  value={effectiveDraftProject}
                  onChange={(e) => {
                    setDraftProjectCode(e.target.value);
                    onSelectProject(e.target.value);
                  }}
                >
                  {projects.map((p) => (
                    <option key={p.project_code} value={p.project_code}>
                      {p.project_code} · {p.title}
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  id="draft-project-select"
                  className="input mono"
                  placeholder="输入课题编号 (如 PRJ-01)"
                  value={draftProjectCode}
                  onChange={(e) => setDraftProjectCode(e.target.value)}
                />
              )}
            </div>

            <div className="form-inline-field" style={{ flex: "1 1 240px" }}>
              <label htmlFor="draft-report-file">非标周报文档 (.docx / .pdf / .md / .txt)</label>
              <input
                ref={reportFileInputRef}
                id="draft-report-file"
                type="file"
                accept=".docx,.pdf,.md,.txt"
                onChange={(e) => setReportFile(e.target.files?.[0] ?? null)}
              />
            </div>

            <label className="switch-inline" style={{ paddingBottom: 6 }}>
              <input
                type="checkbox"
                checked={useLlm}
                onChange={(e) => setUseLlm(e.target.checked)}
              />
              <span>启用 LLM 辅助抽取 (use_llm)</span>
            </label>

            <button
              type="submit"
              className="btn btn-primary"
              disabled={!reportFile || extracting}
            >
              {extracting ? "抽取中…" : "上传抽取草案"}
            </button>
          </div>
        </form>

        {extractError ? (
          <FourElementCallout
            error={extractError}
            onOpenCredentials={openCredentialModal}
          />
        ) : null}

        {extractResult ? (
          <div className="wb-draft-stage" style={{ marginTop: 14 }}>
            <div className="wb-telemetry-pills" style={{ marginBottom: 10 }}>
              <span className="pill pill-hybrid mono">review_id #{extractResult.review_id}</span>
              <span className="pill pill-subtle mono">
                抽取模式: {extractResult.extractor_mode}
              </span>
              <span className={`pill ${extractResult.valid ? "pill-ok" : "pill-warn"}`}>
                {extractResult.valid ? "草案校验通过" : "草案需人工修订"}
              </span>
              <span className="cond-tag mono">{extractResult.source_name}</span>
            </div>

            {extractResult.raw_excerpt ? (
              <details className="raw-echo-details" style={{ marginBottom: 12 }}>
                <summary className="raw-echo-summary">查看周报原文摘录 (raw_excerpt)</summary>
                <div className="raw-echo-body">
                  <pre className="wb-excerpt-pre">{extractResult.raw_excerpt}</pre>
                </div>
              </details>
            ) : null}

            {extractResult.issues.length > 0 ? (
              <div className="warnings-strip" style={{ marginBottom: 12 }}>
                {extractResult.issues.map((iss, idx) => (
                  <div key={idx} className="warning-item">
                    <IconAlert size={14} />
                    <span>
                      <strong className="mono">[{iss.severity}]</strong> {iss.field}: {iss.message}
                    </span>
                  </div>
                ))}
              </div>
            ) : null}

            <div className="section-head" style={{ marginBottom: 6 }}>
              <label htmlFor="wb-draft-json" className="section-micro">
                可编辑实验草案 JSON（人工校对后提交写入 L5）
              </label>
              <span className={`pill ${jsonValidation.ok ? "pill-ok" : "pill-err"}`}>
                {jsonValidation.ok ? "JSON 格式有效 ✓" : `JSON 语法错误：${jsonValidation.error}`}
              </span>
            </div>

            <textarea
              id="wb-draft-json"
              aria-label="草案 JSON 编辑区"
              className={`wb-json-editor mono${jsonValidation.ok ? "" : " input-error"}`}
              rows={12}
              value={draftJsonText}
              onChange={(e) => setDraftJsonText(e.target.value)}
            />

            <div className="wb-action-bar">
              <div style={{ display: "flex", alignItems: "center", gap: 10, flex: "1 1 280px" }}>
                <input
                  className="input input-sm"
                  style={{ flex: 1 }}
                  aria-label="审核确认备注"
                  placeholder="可选：填写人工核对备注 (reviewer_note)…"
                  value={reviewerNote}
                  onChange={(e) => setReviewerNote(e.target.value)}
                />
                <label className="switch-inline">
                  <input
                    type="checkbox"
                    checked={confirmSync}
                    onChange={(e) => setConfirmSync(e.target.checked)}
                  />
                  <span>写入后同步索引</span>
                </label>
              </div>
              <button
                type="button"
                className="btn btn-primary"
                disabled={!jsonValidation.ok || confirming}
                onClick={() => void handleConfirmDraft()}
              >
                {confirming ? "提交中…" : "人工确认并写入 L5"}
              </button>
            </div>

            {confirmError ? (
              <FourElementCallout
                error={confirmError}
                onRetry={() => void handleConfirmDraft()}
                onOpenCredentials={openCredentialModal}
              />
            ) : null}

            {confirmResult ? (
              <div className="callout callout-ok" role="status">
                <div className="callout-title">
                  <IconCheck size={14} />
                  <span>
                    草案已确认并写入课题 {confirmResult.project_code} · 批次{" "}
                    <strong className="mono">{confirmResult.new_run_code}</strong>（物性{" "}
                    {confirmResult.properties_imported} 条，Outbox {confirmResult.outbox_enqueued}）
                  </span>
                </div>
              </div>
            ) : null}
          </div>
        ) : null}
      </section>
    </div>
  );
};
