import React, { useEffect, useMemo, useRef, useState } from "react";
import { ApiClientError, apiClient } from "../../api/client";
import type {
  CloneRunResponse,
  ConditionState,
  ExperimentRunInput,
  FormulationComponentInput,
  OutcomeNoteInput,
  ProcessParamInput,
  ProjectImportResponse,
  ProjectListEntry,
  ReportDraftExtractResponse,
  StructuredError,
  TestResultInput,
} from "../../api/types";
import { usePortal } from "../../state/PortalContext";
import {
  EXTENDED_PROPERTY_VOCABULARY,
  formatDisplayUnit,
  formatPropertyLabel,
  formatPropertyOptionLabel,
} from "../../utils/format";
import { FourElementCallout } from "../FourElementCallout";
import { IconAlert, IconCheck, IconPlus, IconX } from "../Icons";
import { PdfUploadPanel } from "./PdfUploadPanel";

interface ImportDraftTabProps {
  projects: ProjectListEntry[];
  selectedProjectCode: string;
  onSelectProject: (code: string) => void;
  onProjectMutated: (projectCode?: string) => void;
}

const COMPONENT_ROLES = [
  "matrix",
  "filler",
  "flame_retardant",
  "toughener",
  "compatibilizer",
  "antioxidant",
  "lubricant",
  "curing_agent",
  "catalyst",
  "nucleating_agent",
  "other",
] as const;

const PROCESS_STAGES = [
  "drying",
  "compounding",
  "injection",
  "molding",
  "annealing",
  "curing",
  "post_curing",
  "other",
] as const;

const STATUS_OPTIONS = [
  { value: "pending_test", label: "待测试 (pending_test)" },
  { value: "passed", label: "通过 (passed)" },
  { value: "partial", label: "部分达标 (partial)" },
  { value: "failed", label: "未通过 (failed)" },
  { value: "aborted", label: "中止 (aborted)" },
  { value: "completed", label: "已完成 (completed)" },
] as const;

export const ImportDraftTab: React.FC<ImportDraftTabProps> = ({
  projects,
  selectedProjectCode,
  onSelectProject,
  onProjectMutated,
}) => {
  const {
    scope,
    credVersion,
    canWrite,
    authMeLoading,
    propertyVocabulary,
    catalogOverview,
    openCredentialModal,
  } = usePortal();

  const isFrozenV1 =
    catalogOverview != null &&
    (catalogOverview.db_name?.toLowerCase() === "polymer_kb" ||
      catalogOverview.profile?.toLowerCase() === "v1");

  const effectivePropVocab = useMemo(() => {
    const byName = new Map(EXTENDED_PROPERTY_VOCABULARY.map((item) => [item.property_name_std, item]));
    for (const item of propertyVocabulary) {
      byName.set(item.property_name_std, item);
    }
    return Array.from(byName.values());
  }, [propertyVocabulary]);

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

  const [draftViewMode, setDraftViewMode] = useState<"form" | "json">("form");
  const [draftObj, setDraftObj] = useState<ExperimentRunInput | null>(null);
  const draftObjRef = useRef<ExperimentRunInput | null>(null);
  const [draftJsonText, setDraftJsonText] = useState("");
  const [reviewerNote, setReviewerNote] = useState("");
  const [confirmSync, setConfirmSync] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [confirmResult, setConfirmResult] = useState<CloneRunResponse | null>(null);
  const [confirmError, setConfirmError] = useState<StructuredError | null>(null);

  const scopeEpochRef = useRef(0);
  const tplAbortRef = useRef<AbortController | null>(null);
  const importAbortRef = useRef<AbortController | null>(null);
  const extractAbortRef = useRef<AbortController | null>(null);
  const confirmAbortRef = useRef<AbortController | null>(null);

  const abortAllRequests = () => {
    tplAbortRef.current?.abort();
    tplAbortRef.current = null;
    importAbortRef.current?.abort();
    importAbortRef.current = null;
    extractAbortRef.current?.abort();
    extractAbortRef.current = null;
    confirmAbortRef.current?.abort();
    confirmAbortRef.current = null;
  };

  useEffect(() => {
    return () => {
      scopeEpochRef.current += 1;
      abortAllRequests();
    };
  }, []);

  useEffect(() => {
    scopeEpochRef.current += 1;
    abortAllRequests();
    setDownloadingTpl(false);
    setImporting(false);
    setExtracting(false);
    setConfirming(false);
    setImportFile(null);
    if (fileInputRef.current) fileInputRef.current.value = "";
    setImportResult(null);
    setImportError(null);
    setTplStatus(null);
    setReportFile(null);
    if (reportFileInputRef.current) reportFileInputRef.current.value = "";
    setExtractResult(null);
    setExtractError(null);
    setDraftViewMode("form");
    draftObjRef.current = null;
    setDraftObj(null);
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

  const syncFormToJson = (updater: (prev: ExperimentRunInput) => ExperimentRunInput) => {
    const base: ExperimentRunInput = draftObjRef.current ?? { run_code: "" };
    const next = updater(base);
    draftObjRef.current = next;
    setDraftObj(next);
    setDraftJsonText(JSON.stringify(next, null, 2));
  };

  const handleJsonChange = (nextText: string) => {
    setDraftJsonText(nextText);
    try {
      const parsed = JSON.parse(nextText) as unknown;
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        const clean = parsed as ExperimentRunInput;
        draftObjRef.current = clean;
        setDraftObj(clean);
      }
    } catch {
      // Keep last valid form object while user fixes JSON syntax
    }
  };

  const wtConservation = useMemo(() => {
    const rows = draftObj?.formulation ?? [];
    const wtRows = rows.filter((row) => {
      const unit = (row.amount_unit ?? "wt%").trim().toLowerCase();
      return unit === "wt%" || unit === "%";
    });
    if (wtRows.length === 0) return { hasWt: false, sum: 0, conserved: true };
    const sum = wtRows.reduce(
      (acc, row) => acc + (Number.isFinite(row.amount_value) ? row.amount_value : 0),
      0,
    );
    return { hasWt: true, sum, conserved: Math.abs(sum - 100) <= 0.5 };
  }, [draftObj]);

  const handleDownloadTemplate = async () => {
    if (downloadingTpl) return;
    tplAbortRef.current?.abort();
    const ctrl = new AbortController();
    tplAbortRef.current = ctrl;
    const epoch = scopeEpochRef.current;

    setDownloadingTpl(true);
    setTplStatus(null);
    setImportError(null);
    try {
      const blob = await apiClient.downloadTemplateXlsx(ctrl.signal);
      if (epoch !== scopeEpochRef.current || ctrl.signal.aborted) return;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "polymer_kb_experiment_template.xlsx";
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      window.setTimeout(() => {
        if (typeof URL.revokeObjectURL === "function") {
          URL.revokeObjectURL(url);
        }
      }, 1000);
      setTplStatus("已触发 7-Sheet Excel 模板下载 (polymer_kb_experiment_template.xlsx)。");
    } catch (err) {
      if (epoch !== scopeEpochRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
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
      if (epoch === scopeEpochRef.current && !ctrl.signal.aborted) {
        setDownloadingTpl(false);
      }
    }
  };

  const handleRunImport = async (dryRun: boolean) => {
    if (!importFile || importing) return;
    importAbortRef.current?.abort();
    const ctrl = new AbortController();
    importAbortRef.current = ctrl;
    const epoch = scopeEpochRef.current;

    setLastImportWasDryRun(dryRun);
    setImporting(true);
    setImportError(null);
    try {
      const res = await apiClient.postImportProject(
        importFile,
        {
          dry_run: dryRun,
          sync: !dryRun && importSync,
        },
        ctrl.signal,
      );
      if (epoch !== scopeEpochRef.current || ctrl.signal.aborted) return;
      setImportResult(res.data);
      if (!dryRun && res.data.valid) {
        onProjectMutated(res.data.project_code);
      }
    } catch (err) {
      if (epoch !== scopeEpochRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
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
      if (epoch === scopeEpochRef.current && !ctrl.signal.aborted) {
        setImporting(false);
      }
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

    extractAbortRef.current?.abort();
    const ctrl = new AbortController();
    extractAbortRef.current = ctrl;
    const epoch = scopeEpochRef.current;

    setExtracting(true);
    setExtractError(null);
    setConfirmResult(null);
    setConfirmError(null);
    try {
      const res = await apiClient.postExtractReportDraft(
        targetProject,
        reportFile,
        {
          use_llm: useLlm,
        },
        ctrl.signal,
      );
      if (epoch !== scopeEpochRef.current || ctrl.signal.aborted) return;
      const initialDraft: ExperimentRunInput = {
        ...res.data.draft,
        formulation: res.data.draft.formulation ?? [],
        process_params: res.data.draft.process_params ?? [],
        test_results: res.data.draft.test_results ?? [],
        outcomes: res.data.draft.outcomes ?? [],
      };
      setExtractResult(res.data);
      draftObjRef.current = initialDraft;
      setDraftObj(initialDraft);
      setDraftJsonText(JSON.stringify(res.data.draft, null, 2));
      setDraftViewMode("form");
    } catch (err) {
      if (epoch !== scopeEpochRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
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
      if (epoch === scopeEpochRef.current && !ctrl.signal.aborted) {
        setExtracting(false);
      }
    }
  };

  const handleConfirmDraft = async () => {
    if (!extractResult || !jsonValidation.ok || confirming) return;
    confirmAbortRef.current?.abort();
    const ctrl = new AbortController();
    confirmAbortRef.current = ctrl;
    const epoch = scopeEpochRef.current;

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
        ctrl.signal,
      );
      if (epoch !== scopeEpochRef.current || ctrl.signal.aborted) return;
      setConfirmResult(res.data);
      onProjectMutated(extractResult.project_code);
    } catch (err) {
      if (epoch !== scopeEpochRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      if (err instanceof ApiClientError) {
        setConfirmError(err.structured);
      } else {
        setConfirmError({
          kind: "network",
          step: "人工确认写入失败",
          reason: "无法连接网关提交草案确认",
          impact: "你的编辑内容已保留在当前视图内",
          nextStep: "请检查服务状态后重试。",
          retryable: true,
        });
      }
    } finally {
      if (epoch === scopeEpochRef.current && !ctrl.signal.aborted) {
        setConfirming(false);
      }
    }
  };

  const formulationRows: FormulationComponentInput[] = draftObj?.formulation ?? [];
  const processRows: ProcessParamInput[] = draftObj?.process_params ?? [];
  const testResultRows: TestResultInput[] = draftObj?.test_results ?? [];
  const outcomeRows: OutcomeNoteInput[] = draftObj?.outcomes ?? [];

  return (
    <div className="wb-stack">
      {!authMeLoading && !canWrite ? (
        <div className="callout callout-warn" role="status">
          <div className="callout-title">
            <IconAlert size={14} />
            <span>当前账号为只读权限（reader），已禁用实验导入、周报抽取与确认写入操作。</span>
          </div>
        </div>
      ) : null}
      {isFrozenV1 ? (
        <div className="frozen-v1-banner" role="status">
          <IconAlert size={15} />
          <span>
            当前连接为冻结基准库 <strong>polymer_kb (v1)</strong>，在线 PDF 入库、批次克隆/湿实验回填与周报导入写操作默认会被服务端护栏拦截（HTTP 409）。请以活库（如 <code className="mono">polymer_kb_stress100</code>）启动网关后再执行写入。
          </span>
        </div>
      ) : null}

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
              disabled={!canWrite || !importFile || importing}
              title={!canWrite ? "只读角色 (reader) 无法执行导入" : undefined}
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

      {/* Card 2: Unstructured Weekly Report Extract & Structured Form Review */}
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
              disabled={!canWrite || !reportFile || extracting}
              title={!canWrite ? "只读角色 (reader) 无法抽取周报草案" : undefined}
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
            <div className="wb-toolbar" style={{ marginBottom: 12 }}>
              <div className="wb-telemetry-pills">
                <span className="pill pill-hybrid mono">review_id #{extractResult.review_id}</span>
                <span className="pill pill-subtle mono">
                  抽取模式: {extractResult.extractor_mode}
                </span>
                <span className={`pill ${extractResult.valid ? "pill-ok" : "pill-warn"}`}>
                  {extractResult.valid ? "草案校验通过" : "草案需人工修订"}
                </span>
                <span className="cond-tag mono">{extractResult.source_name}</span>
                <span className={`pill ${jsonValidation.ok ? "pill-ok" : "pill-err"}`}>
                  {jsonValidation.ok ? "JSON 格式有效 ✓" : `JSON 语法错误：${jsonValidation.error}`}
                </span>
              </div>

              <div className="filter-pill-group" role="tablist" aria-label="草案校对视图切换">
                <button
                  type="button"
                  role="tab"
                  aria-selected={draftViewMode === "form"}
                  className={`filter-pill${draftViewMode === "form" ? " is-active" : ""}`}
                  onClick={() => setDraftViewMode("form")}
                >
                  结构化表单
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={draftViewMode === "json"}
                  className={`filter-pill${draftViewMode === "json" ? " is-active" : ""}`}
                  onClick={() => setDraftViewMode("json")}
                >
                  高级 JSON 视图
                </button>
              </div>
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

            {draftViewMode === "form" ? (
              <div className="wb-stack">
                <div className="form-grid-top">
                  <div className="form-inline-field" style={{ flex: "1 1 160px" }}>
                    <label htmlFor="draft-run-code">批次编号 (run_code)</label>
                    <input
                      id="draft-run-code"
                      className="input mono"
                      value={draftObj?.run_code ?? ""}
                      onChange={(e) =>
                        syncFormToJson((prev) => ({ ...prev, run_code: e.target.value }))
                      }
                    />
                  </div>
                  <div className="form-inline-field" style={{ flex: "1 1 160px" }}>
                    <label htmlFor="draft-parent-code">父批次（可选）</label>
                    <input
                      id="draft-parent-code"
                      className="input mono"
                      value={draftObj?.parent_run_code ?? ""}
                      onChange={(e) =>
                        syncFormToJson((prev) => ({
                          ...prev,
                          parent_run_code: e.target.value || null,
                        }))
                      }
                    />
                  </div>
                  <div className="form-inline-field">
                    <label htmlFor="draft-status">批次状态 (overall_status)</label>
                    <select
                      id="draft-status"
                      className="select"
                      value={draftObj?.overall_status ?? "pending_test"}
                      onChange={(e) =>
                        syncFormToJson((prev) => ({ ...prev, overall_status: e.target.value }))
                      }
                    >
                      {STATUS_OPTIONS.map((opt) => (
                        <option key={opt.value} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </select>
                  </div>
                </div>

                <div className="form-inline-field">
                  <label htmlFor="draft-summary-notes">实验假设 / 摘要备注 (hypothesis_text)</label>
                  <input
                    id="draft-summary-notes"
                    className="input"
                    placeholder="填写本周实验结论摘要或假设说明…"
                    value={draftObj?.hypothesis_text ?? ""}
                    onChange={(e) =>
                      syncFormToJson((prev) => ({
                        ...prev,
                        hypothesis_text: e.target.value,
                      }))
                    }
                  />
                </div>

                {/* Formulation Table + wt% Conservation */}
                <div className="wb-editor-section">
                  <div className="section-head" style={{ marginBottom: 8 }}>
                    <div className="section-title">
                      <span>配方组分表 (formulation)</span>
                      {wtConservation.hasWt ? (
                        <span
                          className={`pill ${wtConservation.conserved ? "pill-ok" : "pill-err"}`}
                          role="status"
                        >
                          <span
                            className={`dot ${wtConservation.conserved ? "dot-ok" : "dot-err"}`}
                            aria-hidden="true"
                          />
                          <span>
                            {wtConservation.conserved
                              ? `质量分数守恒：${wtConservation.sum.toFixed(2)} wt% ✓`
                              : `wt% 总和：${wtConservation.sum.toFixed(2)}%（偏离 100%）`}
                          </span>
                        </span>
                      ) : null}
                    </div>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() =>
                        syncFormToJson((prev) => ({
                          ...prev,
                          formulation: [
                            ...(prev.formulation ?? []),
                            {
                              component_role: "other",
                              material_name: "",
                              amount_value: 0,
                              amount_unit: "wt%",
                            },
                          ],
                        }))
                      }
                    >
                      <IconPlus size={12} />
                      <span>添加组分</span>
                    </button>
                  </div>

                  {wtConservation.hasWt ? (
                    <div className="wb-wt-bar-wrap" aria-hidden="true">
                      <div
                        className={`wb-wt-bar-fill${wtConservation.conserved ? " is-ok" : " is-err"}`}
                        style={{ width: `${Math.min(100, Math.max(0, wtConservation.sum))}%` }}
                      />
                    </div>
                  ) : null}

                  <div className="table-frame">
                    <table>
                      <thead>
                        <tr>
                          <th>角色</th>
                          <th>原料名称</th>
                          <th style={{ width: 120 }}>用量</th>
                          <th style={{ width: 96 }}>单位</th>
                          <th className="num" style={{ width: 56 }}>移除</th>
                        </tr>
                      </thead>
                      <tbody>
                        {formulationRows.length === 0 ? (
                          <tr>
                            <td colSpan={5} className="section-note" style={{ textAlign: "center" }}>
                              暂无配方组分
                            </td>
                          </tr>
                        ) : (
                          formulationRows.map((row, idx) => (
                            <tr key={`df-${idx}`}>
                              <td>
                                <select
                                  className="select select-sm"
                                  aria-label={`草案配方第 ${idx + 1} 行角色`}
                                  value={row.component_role}
                                  onChange={(e) =>
                                    syncFormToJson((prev) => ({
                                      ...prev,
                                      formulation: (prev.formulation ?? []).map((item, i) =>
                                        i === idx ? { ...item, component_role: e.target.value } : item,
                                      ),
                                    }))
                                  }
                                >
                                  {COMPONENT_ROLES.map((r) => (
                                    <option key={r} value={r}>{r}</option>
                                  ))}
                                </select>
                              </td>
                              <td>
                                <input
                                  className="input input-sm"
                                  style={{ width: "100%" }}
                                  aria-label={`草案配方第 ${idx + 1} 行原料`}
                                  value={row.material_name}
                                  onChange={(e) =>
                                    syncFormToJson((prev) => ({
                                      ...prev,
                                      formulation: (prev.formulation ?? []).map((item, i) =>
                                        i === idx ? { ...item, material_name: e.target.value } : item,
                                      ),
                                    }))
                                  }
                                />
                              </td>
                              <td>
                                <input
                                  type="number"
                                  step="any"
                                  className="input input-sm mono"
                                  style={{ width: "100%" }}
                                  aria-label={`草案配方第 ${idx + 1} 行用量`}
                                  value={Number.isFinite(row.amount_value) ? row.amount_value : ""}
                                  onChange={(e) => {
                                    const num = Number.parseFloat(e.target.value);
                                    syncFormToJson((prev) => ({
                                      ...prev,
                                      formulation: (prev.formulation ?? []).map((item, i) =>
                                        i === idx
                                          ? { ...item, amount_value: Number.isFinite(num) ? num : 0 }
                                          : item,
                                      ),
                                    }));
                                  }}
                                />
                              </td>
                              <td>
                                <input
                                  className="input input-sm mono"
                                  style={{ width: "100%" }}
                                  aria-label={`草案配方第 ${idx + 1} 行单位`}
                                  value={row.amount_unit ?? "wt%"}
                                  onChange={(e) =>
                                    syncFormToJson((prev) => ({
                                      ...prev,
                                      formulation: (prev.formulation ?? []).map((item, i) =>
                                        i === idx ? { ...item, amount_unit: e.target.value } : item,
                                      ),
                                    }))
                                  }
                                />
                              </td>
                              <td className="num">
                                <button
                                  type="button"
                                  className="btn btn-sm btn-ghost"
                                  aria-label={`移除草案配方第 ${idx + 1} 行`}
                                  onClick={() =>
                                    syncFormToJson((prev) => ({
                                      ...prev,
                                      formulation: (prev.formulation ?? []).filter((_, i) => i !== idx),
                                    }))
                                  }
                                >
                                  <IconX size={12} />
                                </button>
                              </td>
                            </tr>
                          ))
                        )}
                      </tbody>
                    </table>
                  </div>
                </div>

                {/* Process Params Rows */}
                <div className="wb-editor-section">
                  <div className="section-head" style={{ marginBottom: 8 }}>
                    <span className="section-micro">工艺参数行 (process_params)</span>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() =>
                        syncFormToJson((prev) => ({
                          ...prev,
                          process_params: [
                            ...(prev.process_params ?? []),
                            { stage: "compounding", param_name_std: "", raw_value_str: "", si_unit: "" },
                          ],
                        }))
                      }
                    >
                      <IconPlus size={12} />
                      <span>添加工艺</span>
                    </button>
                  </div>
                  {processRows.map((p, idx) => (
                    <div key={`dp-${idx}`} className="wb-inline-row">
                      <select
                        className="select select-sm"
                        aria-label={`草案工艺第 ${idx + 1} 行阶段`}
                        value={p.stage}
                        onChange={(e) =>
                          syncFormToJson((prev) => ({
                            ...prev,
                            process_params: (prev.process_params ?? []).map((item, i) =>
                              i === idx ? { ...item, stage: e.target.value } : item,
                            ),
                          }))
                        }
                      >
                        {PROCESS_STAGES.map((st) => (
                          <option key={st} value={st}>{st}</option>
                        ))}
                      </select>
                      <input
                        className="input input-sm mono"
                        placeholder="参数名 (如 melt_temp_c)"
                        value={p.param_name_std}
                        onChange={(e) =>
                          syncFormToJson((prev) => ({
                            ...prev,
                            process_params: (prev.process_params ?? []).map((item, i) =>
                              i === idx ? { ...item, param_name_std: e.target.value } : item,
                            ),
                          }))
                        }
                      />
                      <input
                        className="input input-sm mono"
                        placeholder="数值"
                        value={p.raw_value_str}
                        onChange={(e) =>
                          syncFormToJson((prev) => ({
                            ...prev,
                            process_params: (prev.process_params ?? []).map((item, i) =>
                              i === idx ? { ...item, raw_value_str: e.target.value } : item,
                            ),
                          }))
                        }
                      />
                      <input
                        className="input input-sm mono"
                        style={{ width: 90 }}
                        placeholder="单位"
                        value={p.si_unit ?? ""}
                        onChange={(e) =>
                          syncFormToJson((prev) => ({
                            ...prev,
                            process_params: (prev.process_params ?? []).map((item, i) =>
                              i === idx ? { ...item, si_unit: e.target.value || null } : item,
                            ),
                          }))
                        }
                      />
                      <button
                        type="button"
                        className="btn btn-sm btn-ghost"
                        onClick={() =>
                          syncFormToJson((prev) => ({
                            ...prev,
                            process_params: (prev.process_params ?? []).filter((_, i) => i !== idx),
                          }))
                        }
                      >
                        <IconX size={12} />
                      </button>
                    </div>
                  ))}
                </div>

                {/* Test Results Rows */}
                <div className="wb-editor-section">
                  <div className="section-head" style={{ marginBottom: 8 }}>
                    <span className="section-micro">实测物性行 (test_results)</span>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() =>
                        syncFormToJson((prev) => ({
                          ...prev,
                          test_results: [
                            ...(prev.test_results ?? []),
                            {
                              property_name_std: "tensile_strength",
                              raw_value_str: "",
                              raw_unit: "MPa",
                              condition_state: "dry",
                            },
                          ],
                        }))
                      }
                    >
                      <IconPlus size={12} />
                      <span>添加物性</span>
                    </button>
                  </div>
                  {testResultRows.map((tr, idx) => (
                    <div key={`dt-${idx}`} className="wb-inline-row">
                      <select
                        className="select select-sm"
                        aria-label={`草案物性第 ${idx + 1} 行指标`}
                        value={tr.property_name_std}
                        onChange={(e) => {
                          const nextProp = e.target.value;
                          const spec = effectivePropVocab.find((v) => v.property_name_std === nextProp);
                          const unit = spec && !spec.is_enum
                            ? formatDisplayUnit(spec.si_unit) || spec.si_unit
                            : "";
                          syncFormToJson((prev) => ({
                            ...prev,
                            test_results: (prev.test_results ?? []).map((item, i) =>
                              i === idx
                                ? { ...item, property_name_std: nextProp, raw_unit: unit || null }
                                : item,
                            ),
                          }));
                        }}
                      >
                        {effectivePropVocab.map((spec) => (
                          <option key={spec.property_name_std} value={spec.property_name_std}>
                            {formatPropertyOptionLabel(spec)}
                          </option>
                        ))}
                        {!effectivePropVocab.some((v) => v.property_name_std === tr.property_name_std) ? (
                          <option value={tr.property_name_std}>
                            {formatPropertyLabel(tr.property_name_std)}
                          </option>
                        ) : null}
                      </select>
                      <input
                        className="input input-sm mono"
                        placeholder="实测值"
                        value={tr.raw_value_str}
                        onChange={(e) =>
                          syncFormToJson((prev) => ({
                            ...prev,
                            test_results: (prev.test_results ?? []).map((item, i) =>
                              i === idx ? { ...item, raw_value_str: e.target.value } : item,
                            ),
                          }))
                        }
                      />
                      <input
                        className="input input-sm mono"
                        style={{ width: 90 }}
                        placeholder="单位"
                        value={tr.raw_unit ?? ""}
                        onChange={(e) =>
                          syncFormToJson((prev) => ({
                            ...prev,
                            test_results: (prev.test_results ?? []).map((item, i) =>
                              i === idx ? { ...item, raw_unit: e.target.value || null } : item,
                            ),
                          }))
                        }
                      />
                      <select
                        className="select select-sm"
                        value={tr.condition_state ?? "dry"}
                        onChange={(e) =>
                          syncFormToJson((prev) => ({
                            ...prev,
                            test_results: (prev.test_results ?? []).map((item, i) =>
                              i === idx
                                ? { ...item, condition_state: e.target.value as ConditionState }
                                : item,
                            ),
                          }))
                        }
                      >
                        <option value="dry">dry</option>
                        <option value="conditioned">conditioned</option>
                        <option value="unspecified">unspecified</option>
                      </select>
                      <button
                        type="button"
                        className="btn btn-sm btn-ghost"
                        onClick={() =>
                          syncFormToJson((prev) => ({
                            ...prev,
                            test_results: (prev.test_results ?? []).filter((_, i) => i !== idx),
                          }))
                        }
                      >
                        <IconX size={12} />
                      </button>
                    </div>
                  ))}
                </div>

                {/* Outcome Notes Rows */}
                <div className="wb-editor-section">
                  <div className="section-head" style={{ marginBottom: 8 }}>
                    <span className="section-micro">结果备注行 (outcomes)</span>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() =>
                        syncFormToJson((prev) => ({
                          ...prev,
                          outcomes: [
                            ...(prev.outcomes ?? []),
                            { outcome_type: "observation", severity: "info", summary_text: "" },
                          ],
                        }))
                      }
                    >
                      <IconPlus size={12} />
                      <span>添加备注</span>
                    </button>
                  </div>
                  {outcomeRows.map((o, idx) => (
                    <div key={`do-${idx}`} className="wb-inline-row">
                      <select
                        className="select select-sm"
                        value={o.severity ?? "info"}
                        onChange={(e) =>
                          syncFormToJson((prev) => ({
                            ...prev,
                            outcomes: (prev.outcomes ?? []).map((item, i) =>
                              i === idx
                                ? { ...item, severity: e.target.value as "info" | "warning" | "blocker" }
                                : item,
                            ),
                          }))
                        }
                      >
                        <option value="info">info</option>
                        <option value="warning">warning</option>
                        <option value="blocker">blocker</option>
                      </select>
                      <input
                        className="input input-sm"
                        style={{ flex: 1 }}
                        placeholder="现象或结论说明…"
                        value={o.summary_text}
                        onChange={(e) =>
                          syncFormToJson((prev) => ({
                            ...prev,
                            outcomes: (prev.outcomes ?? []).map((item, i) =>
                              i === idx ? { ...item, summary_text: e.target.value } : item,
                            ),
                          }))
                        }
                      />
                      <button
                        type="button"
                        className="btn btn-sm btn-ghost"
                        onClick={() =>
                          syncFormToJson((prev) => ({
                            ...prev,
                            outcomes: (prev.outcomes ?? []).filter((_, i) => i !== idx),
                          }))
                        }
                      >
                        <IconX size={12} />
                      </button>
                    </div>
                  ))}
                </div>
              </div>
            ) : (
              <div>
                <div className="section-head" style={{ marginBottom: 6 }}>
                  <label htmlFor="wb-draft-json" className="section-micro">
                    可编辑实验草案 JSON（与结构化表单双向同步）
                  </label>
                </div>
                <textarea
                  id="wb-draft-json"
                  aria-label="草案 JSON 编辑区"
                  className={`wb-json-editor mono${jsonValidation.ok ? "" : " input-error"}`}
                  rows={12}
                  value={draftJsonText}
                  onChange={(e) => handleJsonChange(e.target.value)}
                />
              </div>
            )}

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
                disabled={!canWrite || !jsonValidation.ok || confirming}
                title={!canWrite ? "只读角色 (reader) 无法确认写入草案" : undefined}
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

      {/* Card 3: Online TDS / Literature PDF Upload */}
      <PdfUploadPanel
        title="03 · TDS / 文献 PDF 在线解析入库"
        hideFrozenBanner
        onCompleted={() => {
          onProjectMutated();
        }}
      />
    </div>
  );
};
