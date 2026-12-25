import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { ApiClientError, apiClient } from "../api/client";
import type {
  DoeCandidateRun,
  ProjectAnalysisSnapshot,
  ProjectListEntry,
  StructuredError,
} from "../api/types";
import { CloneRunTab } from "../components/workbench/CloneRunTab";
import { FeedbackAuditTab } from "../components/workbench/FeedbackAuditTab";
import { ImportDraftTab } from "../components/workbench/ImportDraftTab";
import { ModeDTab } from "../components/workbench/ModeDTab";
import { ReviewQueueTab } from "../components/workbench/ReviewQueueTab";
import { usePortal } from "../state/PortalContext";

export type WorkbenchTabId = "advise" | "clone" | "import" | "review" | "feedback";

export interface ClonePrefill {
  parentRunCode?: string;
  candidate?: DoeCandidateRun;
}

const VALID_TABS: readonly WorkbenchTabId[] = ["advise", "clone", "import", "review", "feedback"];

function parseTabParam(raw: string | null): WorkbenchTabId {
  if (raw && (VALID_TABS as readonly string[]).includes(raw)) {
    return raw as WorkbenchTabId;
  }
  return "advise";
}

export const WorkbenchPage: React.FC = () => {
  const { scope, credVersion, catalogOverview, refreshCatalogOverview } = usePortal();
  const [searchParams, setSearchParams] = useSearchParams();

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

  const projectsAbortRef = useRef<AbortController | null>(null);
  const projectsSeqRef = useRef(0);
  const snapshotAbortRef = useRef<AbortController | null>(null);
  const snapshotSeqRef = useRef(0);
  const selectedProjectRef = useRef<string>("");
  const urlProjectRef = useRef<string>(urlProject);

  useEffect(() => {
    urlProjectRef.current = urlProject;
  }, [urlProject]);

  useEffect(() => {
    selectedProjectRef.current = selectedProjectCode;
  }, [selectedProjectCode]);

  const setActiveTab = useCallback(
    (nextTab: WorkbenchTabId) => {
      setSearchParams(
        (prev) => {
          const next = new URLSearchParams(prev);
          next.set("tab", nextTab);
          return next;
        },
        { replace: false },
      );
    },
    [setSearchParams],
  );

  const handleSelectProject = useCallback(
    (code: string) => {
      setSelectedProjectCode(code);
      setSearchParams(
        (prev) => {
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
    },
    [setSearchParams],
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
        const res = await apiClient.listProjects(listParams, ctrl.signal);
        if (seq !== projectsSeqRef.current || ctrl.signal.aborted) return;
        const list = res.data.projects ?? [];
        setProjects(list);
        const desired = preferredCode || selectedProjectRef.current || urlProjectRef.current;
        if (desired && list.some((p) => p.project_code === desired)) {
          setSelectedProjectCode(desired);
        } else if (list.length > 0) {
          setSelectedProjectCode(list[0].project_code);
        } else {
          setSelectedProjectCode("");
          setSnapshot(null);
        }
      } catch (err) {
        if (seq !== projectsSeqRef.current || ctrl.signal.aborted) return;
        if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
        setProjects([]);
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
    [scope, credVersion],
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
    </main>
  );
};
