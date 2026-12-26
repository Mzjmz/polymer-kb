import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { ApiClientError, apiClient } from "../api/client";
import type {
  DoeCandidateRun,
  ProjectAnalysisSnapshot,
  ProjectListEntry,
  StructuredError,
} from "../api/types";
import { FourElementCallout } from "../components/FourElementCallout";
import { IconAlert, IconX } from "../components/Icons";
import { CloneRunTab } from "../components/workbench/CloneRunTab";
import { FeedbackAuditTab } from "../components/workbench/FeedbackAuditTab";
import { ImportDraftTab } from "../components/workbench/ImportDraftTab";
import { ModeDTab } from "../components/workbench/ModeDTab";
import { ReviewQueueTab } from "../components/workbench/ReviewQueueTab";
import { usePortal } from "../state/PortalContext";
import { EXTENDED_POLYMER_FAMILIES, formatPolymerFamilyLabel } from "../utils/format";

export type WorkbenchTabId = "advise" | "clone" | "import" | "review" | "feedback";

export interface ClonePrefill {
  parentRunCode?: string;
  candidate?: DoeCandidateRun;
}

const VALID_TABS: readonly WorkbenchTabId[] = ["advise", "clone", "import", "review", "feedback"];

const PROJECT_STATUS_OPTIONS: Array<{ value: "active" | "completed" | "archived"; label: string }> = [
  { value: "active", label: "进行中 (active)" },
  { value: "completed", label: "已完成 (completed)" },
  { value: "archived", label: "已归档 (archived)" },
];

function parseTabParam(raw: string | null): WorkbenchTabId {
  if (raw && (VALID_TABS as readonly string[]).includes(raw)) {
    return raw as WorkbenchTabId;
  }
  return "advise";
}

export const WorkbenchPage: React.FC = () => {
  const {
    scope,
    credVersion,
    canWrite,
    authMeLoading,
    catalogOverview,
    polymerFamilies,
    refreshCatalogOverview,
    openCredentialModal,
  } = usePortal();
  const [searchParams, setSearchParams] = useSearchParams();

  const familyOptions = useMemo(() => {
    return Array.from(new Set([...EXTENDED_POLYMER_FAMILIES, ...polymerFamilies]));
  }, [polymerFamilies]);

  const activeTab = parseTabParam(searchParams.get("tab"));
  const urlProject = searchParams.get("project")?.trim() || "";
  const [projects, setProjects] = useState<ProjectListEntry[]>([]);
  const [projectsLoading, setProjectsLoading] = useState(false);
  const [projectsError, setProjectsError] = useState<StructuredError | null>(null);
  const [selectedProjectCode, setSelectedProjectCode] = useState<string>("");

  const [snapshot, setSnapshot] = useState<ProjectAnalysisSnapshot | null>(null);
  const [snapshotLoading, setSnapshotLoading] = useState(false);
  const [snapshotError, setSnapshotError] = useState<StructuredError | null>(null);
  const [snapshotVersion, setSnapshotVersion] = useState(0);

  const [clonePrefill, setClonePrefill] = useState<ClonePrefill | null>(null);

  // Project create / edit / archive modal state
  const [projectModalMode, setProjectModalMode] = useState<"create" | "edit" | null>(null);
  const [projCodeInput, setProjCodeInput] = useState("");
  const [projTitleInput, setProjTitleInput] = useState("");
  const [projFamilyInput, setProjFamilyInput] = useState("PA66");
  const [projStatusInput, setProjStatusInput] = useState<"active" | "completed" | "archived">("active");
  const [projNotesInput, setProjNotesInput] = useState("");
  const [projSubmitting, setProjSubmitting] = useState(false);
  const [projModalError, setProjModalError] = useState<StructuredError | null>(null);
  const [projNotice, setProjNotice] = useState<string | null>(null);

  const projectsAbortRef = useRef<AbortController | null>(null);
  const projectsSeqRef = useRef(0);
  const snapshotAbortRef = useRef<AbortController | null>(null);
  const snapshotSeqRef = useRef(0);
  const selectedProjectRef = useRef<string>("");
  const urlProjectRef = useRef<string>(urlProject);
  const setSearchParamsRef = useRef(setSearchParams);

  useEffect(() => {
    setSearchParamsRef.current = setSearchParams;
  }, [setSearchParams]);

  useEffect(() => {
    urlProjectRef.current = urlProject;
  }, [urlProject]);

  useEffect(() => {
    selectedProjectRef.current = selectedProjectCode;
  }, [selectedProjectCode]);

  const setActiveTab = useCallback((nextTab: WorkbenchTabId) => {
    setSearchParamsRef.current(
      (prev) => {
        const next = new URLSearchParams(prev);
        next.set("tab", nextTab);
        return next;
      },
      { replace: false },
    );
  }, []);

  const syncProjectInUrl = useCallback((code: string) => {
    setSearchParamsRef.current(
      (prev) => {
        const current = prev.get("project") ?? "";
        if (current === code) return prev;
        const next = new URLSearchParams(prev);
        if (code) {
          next.set("project", code);
        } else {
          next.delete("project");
        }
        return next;
      },
      { replace: true },
    );
  }, []);

  const handleSelectProject = useCallback(
    (code: string) => {
      setSelectedProjectCode(code);
      syncProjectInUrl(code);
    },
    [syncProjectInUrl],
  );

  const loadProjects = useCallback(
    async (preferredCode?: string) => {
      projectsAbortRef.current?.abort();
      const ctrl = new AbortController();
      projectsAbortRef.current = ctrl;
      const seq = ++projectsSeqRef.current;

      setProjectsLoading(true);
      setProjectsError(null);
      void credVersion;
      try {
        const listParams = scope.startsWith("project:")
          ? { caller_scope_filter: scope }
          : { discover: true };
        let res = await apiClient.listProjects(listParams, ctrl.signal);
        if (seq !== projectsSeqRef.current || ctrl.signal.aborted) return;
        let list = res.data.projects ?? [];
        // When a multi-scope user creates/updates a project outside the current project:* scope,
        // fall back to discover=true so the newly created project stays visible and selected.
        if (
          preferredCode &&
          scope.startsWith("project:") &&
          !list.some((p) => p.project_code === preferredCode)
        ) {
          try {
            const discRes = await apiClient.listProjects({ discover: true }, ctrl.signal);
            if (seq !== projectsSeqRef.current || ctrl.signal.aborted) return;
            const discList = discRes.data.projects ?? [];
            if (discList.some((p) => p.project_code === preferredCode)) {
              list = discList;
            }
          } catch {
            // Keep original list on fallback failure
          }
        }
        setProjects(list);
        const desired = preferredCode || selectedProjectRef.current || urlProjectRef.current;
        if (desired && list.some((p) => p.project_code === desired)) {
          setSelectedProjectCode(desired);
          if (preferredCode || urlProjectRef.current !== desired) {
            syncProjectInUrl(desired);
          }
        } else if (list.length > 0) {
          const fallbackCode = list[0].project_code;
          setSelectedProjectCode(fallbackCode);
          if (urlProjectRef.current && urlProjectRef.current !== fallbackCode) {
            syncProjectInUrl(fallbackCode);
          }
        } else {
          setSelectedProjectCode("");
          setSnapshot(null);
          if (urlProjectRef.current) {
            syncProjectInUrl("");
          }
        }
      } catch (err) {
        if (seq !== projectsSeqRef.current || ctrl.signal.aborted) return;
        if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
        setProjects([]);
        if (urlProjectRef.current) {
          syncProjectInUrl("");
        }
        if (err instanceof ApiClientError) {
          setProjectsError(err.structured);
        } else {
          setProjectsError({
            kind: "network",
            step: "课题列表加载失败",
            reason: "无法连接网关读取课题清单",
            impact: "知识库底层数据未受影响",
            nextStep: "请检查服务状态后点击刷新。",
            retryable: true,
          });
        }
      } finally {
        if (seq === projectsSeqRef.current && !ctrl.signal.aborted) {
          setProjectsLoading(false);
        }
      }
    },
    [scope, credVersion, syncProjectInUrl],
  );

  useEffect(() => {
    projectsAbortRef.current?.abort();
    snapshotAbortRef.current?.abort();
    selectedProjectRef.current = "";
    setSelectedProjectCode("");
    setClonePrefill(null);
    setProjects([]);
    setSnapshot(null);
    setProjectsError(null);
    setSnapshotError(null);
    setProjectModalMode(null);
    setProjModalError(null);
    setProjNotice(null);
    setProjSubmitting(false);
  }, [scope, credVersion]);

  useEffect(() => {
    void loadProjects();
    return () => {
      projectsAbortRef.current?.abort();
    };
  }, [loadProjects]);

  const selectedProject = useMemo(
    () => projects.find((p) => p.project_code === selectedProjectCode) ?? null,
    [projects, selectedProjectCode],
  );

  const activeProjectScope = useMemo(() => {
    if (selectedProject?.scope_tag) return selectedProject.scope_tag;
    if (selectedProjectCode) return `project:${selectedProjectCode}`;
    return scope;
  }, [selectedProject, selectedProjectCode, scope]);

  const loadSnapshot = useCallback(async () => {
    if (!selectedProjectCode || selectedProjectRef.current !== selectedProjectCode) {
      setSnapshot(null);
      setSnapshotError(null);
      return;
    }
    snapshotAbortRef.current?.abort();
    const ctrl = new AbortController();
    snapshotAbortRef.current = ctrl;
    const seq = ++snapshotSeqRef.current;

    setSnapshotLoading(true);
    setSnapshotError(null);
    void credVersion;
    try {
      const res = await apiClient.getProjectSnapshot(
        selectedProjectCode,
        activeProjectScope,
        ctrl.signal,
      );
      if (seq !== snapshotSeqRef.current || ctrl.signal.aborted) return;
      setSnapshot(res.data);
    } catch (err) {
      if (seq !== snapshotSeqRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      setSnapshot(null);
      if (err instanceof ApiClientError) {
        setSnapshotError(err.structured);
      } else {
        setSnapshotError({
          kind: "network",
          step: "课题快照加载失败",
          reason: `无法加载课题 ${selectedProjectCode} 的实验快照`,
          impact: "其余工作台标签页不受影响",
          nextStep: "请检查服务连通性后点击刷新。",
          retryable: true,
        });
      }
    } finally {
      if (seq === snapshotSeqRef.current && !ctrl.signal.aborted) {
        setSnapshotLoading(false);
      }
    }
  }, [selectedProjectCode, activeProjectScope, credVersion]);

  useEffect(() => {
    void loadSnapshot();
    return () => {
      snapshotAbortRef.current?.abort();
    };
  }, [loadSnapshot, snapshotVersion]);

  useEffect(() => {
    if (!projectModalMode) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !projSubmitting) {
        e.preventDefault();
        setProjectModalMode(null);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [projectModalMode, projSubmitting]);

  const openCreateProjectModal = useCallback(() => {
    if (!canWrite) return;
    setProjCodeInput("");
    setProjTitleInput("");
    setProjFamilyInput("PA66");
    setProjStatusInput("active");
    setProjNotesInput("");
    setProjModalError(null);
    setProjectModalMode("create");
  }, [canWrite]);

  const openEditProjectModal = useCallback(() => {
    if (!canWrite || !selectedProject) return;
    setProjCodeInput(selectedProject.project_code);
    setProjTitleInput(selectedProject.title);
    setProjFamilyInput(selectedProject.polymer_family || "PA66");
    const st = selectedProject.status;
    setProjStatusInput(
      st === "completed" || st === "archived" ? st : "active",
    );
    setProjNotesInput(selectedProject.notes ?? "");
    setProjModalError(null);
    setProjectModalMode("edit");
  }, [canWrite, selectedProject]);

  const handleSubmitProjectModal = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!canWrite || projSubmitting || !projectModalMode) return;
    const cleanCode = projCodeInput.trim();
    const cleanTitle = projTitleInput.trim();
    if (projectModalMode === "create" && !cleanCode) {
      setProjModalError({
        kind: "validation",
        step: "创建未提交",
        reason: "课题编号 (project_code) 不能为空",
        impact: "未创建任何课题记录",
        nextStep: "请填写唯一的课题编号（如 PA66-FR-2026）后重试。",
        retryable: false,
      });
      return;
    }
    if (!cleanTitle) {
      setProjModalError({
        kind: "validation",
        step: projectModalMode === "create" ? "创建未提交" : "更新未提交",
        reason: "课题名称 (title) 不能为空",
        impact: "课题数据未发生变更",
        nextStep: "请填写课题名称后重试。",
        retryable: false,
      });
      return;
    }

    setProjSubmitting(true);
    setProjModalError(null);
    try {
      if (projectModalMode === "create") {
        const res = await apiClient.createProject({
          project_code: cleanCode,
          title: cleanTitle,
          polymer_family: projFamilyInput,
          status: projStatusInput,
          notes: projNotesInput.trim() || null,
          allow_v1_write: false,
        });
        const createdCode = res.data.project_code || cleanCode;
        setProjectModalMode(null);
        setProjNotice(`已新建课题 ${createdCode}（${res.data.polymer_family}）`);
        setProjects((prev) => {
          if (prev.some((p) => p.project_code === createdCode)) return prev;
          return [
            ...prev,
            {
              project_id: res.data.project_id,
              project_code: createdCode,
              scope_tag: res.data.scope_tag,
              title: res.data.title,
              polymer_family: res.data.polymer_family,
              status: res.data.status,
              run_count: 0,
              notes: res.data.notes,
            },
          ];
        });
        handleSelectProject(createdCode);
        await loadProjects(createdCode);
        setSnapshotVersion((v) => v + 1);
        void refreshCatalogOverview();
      } else {
        const targetCode = selectedProjectCode || cleanCode;
        const trimmedNotes = projNotesInput.trim();
        const res = await apiClient.updateProject(targetCode, {
          title: cleanTitle,
          polymer_family: projFamilyInput,
          status: projStatusInput,
          notes: trimmedNotes === "" ? null : trimmedNotes,
          allow_v1_write: false,
        });
        setProjectModalMode(null);
        setProjNotice(
          `已更新课题 ${res.data.project_code}（状态：${
            PROJECT_STATUS_OPTIONS.find((o) => o.value === res.data.status)?.label ?? res.data.status
          }）`,
        );
        await loadProjects(targetCode);
        setSnapshotVersion((v) => v + 1);
        void refreshCatalogOverview();
      }
    } catch (err) {
      if (err instanceof ApiClientError) {
        setProjModalError(err.structured);
      } else {
        setProjModalError({
          kind: "network",
          step: projectModalMode === "create" ? "课题创建失败" : "课题更新失败",
          reason: "无法连接网关保存课题变更",
          impact: "表单内容已保留",
          nextStep: "请检查服务状态后重试。",
          retryable: true,
        });
      }
    } finally {
      setProjSubmitting(false);
    }
  };

  const handlePrefillClone = useCallback(
    (prefill: ClonePrefill) => {
      setClonePrefill(prefill);
      setActiveTab("clone");
    },
    [setActiveTab],
  );

  const handleProjectMutated = useCallback(
    (mutatedProjectCode?: string) => {
      void loadProjects(mutatedProjectCode || selectedProjectRef.current || undefined);
      setSnapshotVersion((v) => v + 1);
      void refreshCatalogOverview();
    },
    [loadProjects, refreshCatalogOverview],
  );

  const handleRefreshAll = useCallback(() => {
    void loadProjects(selectedProjectRef.current || undefined);
    setSnapshotVersion((v) => v + 1);
  }, [loadProjects]);

  const openReviewsCount = catalogOverview?.counts.open_reviews ?? 0;

  return (
    <main className="canvas-wide" aria-label="实验与审核工作台">
      <div className="page-lead">
        <div className="lead-kicker mono">
          <span className="dot dot-hybrid" aria-hidden="true" />
          <span>EXPERIMENT &amp; GOVERNANCE WORKBENCH // MODE D · DOE · REVIEW</span>
        </div>
        <h2 className="page-h1">实验与审核工作台</h2>
        <p className="page-desc">
          面向课题研发迭代（Mode D 方案推理、确定性 DoE 代理模型、配方批次克隆、Excel/周报导入）与物性人工复核放行。
        </p>
      </div>

      {!authMeLoading && !canWrite ? (
        <div className="callout callout-warn" role="status" style={{ marginBottom: 14 }}>
          <div className="callout-title">
            <IconAlert size={14} />
            <span>当前账号为只读权限（reader），已禁用新建/编辑课题与所有写入操作，仅可浏览快照与推理结果。</span>
          </div>
        </div>
      ) : null}

      {projNotice ? (
        <div className="callout callout-ok" role="status" style={{ marginBottom: 14 }}>
          <div className="callout-head">
            <div className="callout-title">
              <span>{projNotice}</span>
            </div>
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => setProjNotice(null)}
              aria-label="关闭课题提示"
            >
              <IconX size={12} />
            </button>
          </div>
        </div>
      ) : null}

      <div className="wb-subnav" role="tablist" aria-label="实验与审核子模块">
        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "advise"}
          className={`wb-subtab${activeTab === "advise" ? " is-active" : ""}`}
          onClick={() => setActiveTab("advise")}
        >
          <span>实验方案助手 (Mode D &amp; DoE)</span>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "clone"}
          className={`wb-subtab${activeTab === "clone" ? " is-active" : ""}`}
          onClick={() => setActiveTab("clone")}
        >
          <span>批次克隆微调 (Clone Run)</span>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "import"}
          className={`wb-subtab${activeTab === "import" ? " is-active" : ""}`}
          onClick={() => setActiveTab("import")}
        >
          <span>周报与表格导入</span>
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "review"}
          className={`wb-subtab${activeTab === "review" ? " is-active" : ""}`}
          onClick={() => setActiveTab("review")}
        >
          <span>人工审核工作台</span>
          {openReviewsCount > 0 ? (
            <span className="wb-tab-badge mono" aria-label={`待复核 ${openReviewsCount} 条`}>
              {openReviewsCount}
            </span>
          ) : null}
        </button>

        <button
          type="button"
          role="tab"
          aria-selected={activeTab === "feedback"}
          className={`wb-subtab${activeTab === "feedback" ? " is-active" : ""}`}
          onClick={() => setActiveTab("feedback")}
        >
          <span>问答反馈审计</span>
        </button>
      </div>

      <div
        className="wb-tab-panel"
        hidden={activeTab !== "advise"}
        aria-hidden={activeTab !== "advise"}
      >
        <ModeDTab
          isActive={activeTab === "advise"}
          projects={projects}
          projectsLoading={projectsLoading}
          projectsError={projectsError}
          selectedProjectCode={selectedProjectCode}
          projectScope={activeProjectScope}
          onSelectProject={handleSelectProject}
          snapshot={snapshot}
          snapshotLoading={snapshotLoading}
          snapshotError={snapshotError}
          onRefresh={handleRefreshAll}
          onJumpToImport={() => setActiveTab("import")}
          onPrefillClone={handlePrefillClone}
          canWrite={canWrite}
          onOpenCreateProject={openCreateProjectModal}
          onOpenEditProject={openEditProjectModal}
        />
      </div>

      {activeTab === "clone" ? (
        <CloneRunTab
          projects={projects}
          selectedProjectCode={selectedProjectCode}
          onSelectProject={handleSelectProject}
          snapshot={snapshot}
          snapshotLoading={snapshotLoading}
          clonePrefill={clonePrefill}
          onClearPrefill={() => setClonePrefill(null)}
          onProjectMutated={handleProjectMutated}
          onJumpToImport={() => setActiveTab("import")}
        />
      ) : null}

      {activeTab === "import" ? (
        <ImportDraftTab
          projects={projects}
          selectedProjectCode={selectedProjectCode}
          onSelectProject={handleSelectProject}
          onProjectMutated={handleProjectMutated}
        />
      ) : null}

      {activeTab === "review" ? <ReviewQueueTab /> : null}

      {activeTab === "feedback" ? <FeedbackAuditTab /> : null}

      {projectModalMode ? (
        <div
          className="modal-scrim"
          onClick={(e) => {
            if (e.target === e.currentTarget && !projSubmitting) setProjectModalMode(null);
          }}
        >
          <form
            className="modal-box"
            role="dialog"
            aria-modal="true"
            aria-labelledby="proj-modal-title"
            onSubmit={(e) => void handleSubmitProjectModal(e)}
          >
            <div className="modal-head">
              <div>
                <h2 className="modal-title" id="proj-modal-title">
                  {projectModalMode === "create" ? "新建实验课题" : "编辑 / 归档课题"}
                </h2>
                <p className="section-note" style={{ margin: "6px 0 0" }}>
                  {projectModalMode === "create"
                    ? "创建新的独立课题作用域（project:<project_code>），支持 34 种标准聚合物家族。"
                    : `更新课题 ${selectedProjectCode} 的元数据或切换生命周期状态（active / completed / archived）。`}
                </p>
              </div>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                disabled={projSubmitting}
                onClick={() => setProjectModalMode(null)}
                aria-label="关闭课题弹窗"
              >
                <IconX size={13} />
              </button>
            </div>

            <div className="field">
              <label htmlFor="proj-code-input">课题编号 (project_code)</label>
              <input
                id="proj-code-input"
                type="text"
                className="input mono"
                placeholder="如 PA66-FR-2026"
                value={projCodeInput}
                disabled={projectModalMode === "edit"}
                onChange={(e) => setProjCodeInput(e.target.value)}
              />
            </div>

            <div className="field">
              <label htmlFor="proj-title-input">课题名称 (title)</label>
              <input
                id="proj-title-input"
                type="text"
                className="input"
                placeholder="如 无卤阻燃 PA66 抗冲击改性课题"
                value={projTitleInput}
                onChange={(e) => setProjTitleInput(e.target.value)}
              />
            </div>

            <div className="field">
              <label htmlFor="proj-family-select">材料家族（{familyOptions.length} 族）</label>
              <select
                id="proj-family-select"
                className="select"
                value={projFamilyInput}
                onChange={(e) => setProjFamilyInput(e.target.value)}
              >
                {familyOptions.map((code) => (
                  <option key={code} value={code}>
                    {code} · {formatPolymerFamilyLabel(code)}
                  </option>
                ))}
              </select>
            </div>

            <div className="field">
              <label htmlFor="proj-status-select">课题状态 (status)</label>
              <select
                id="proj-status-select"
                className="select"
                value={projStatusInput}
                onChange={(e) =>
                  setProjStatusInput(e.target.value as "active" | "completed" | "archived")
                }
              >
                {PROJECT_STATUS_OPTIONS.map((opt) => (
                  <option key={opt.value} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </select>
            </div>

            <div className="field">
              <label htmlFor="proj-notes-input">课题备注 (notes，可选)</label>
              <textarea
                id="proj-notes-input"
                className="input"
                rows={3}
                placeholder="补充课题背景、目标说明或归档原因…"
                value={projNotesInput}
                onChange={(e) => setProjNotesInput(e.target.value)}
              />
            </div>

            {projModalError ? (
              <div style={{ marginBottom: 12 }}>
                <FourElementCallout
                  error={projModalError}
                  compact
                  onOpenCredentials={openCredentialModal}
                />
              </div>
            ) : null}

            <div className="modal-foot">
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                disabled={projSubmitting}
                onClick={() => setProjectModalMode(null)}
              >
                取消
              </button>
              <button
                type="submit"
                className="btn btn-primary btn-sm"
                disabled={projSubmitting}
              >
                {projSubmitting
                  ? "保存中…"
                  : projectModalMode === "create"
                    ? "确认创建课题"
                    : "保存课题变更"}
              </button>
            </div>
          </form>
        </div>
      ) : null}
    </main>
  );
};
