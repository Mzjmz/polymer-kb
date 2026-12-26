import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiClientError, apiClient, makeCancelledWaitError } from "../../api/client";
import type {
  AdviseStageEvent,
  AnswerCitationPayload,
  DoeCandidateRun,
  DoeRecommendation,
  ExperimentAdviseResult,
  ExternalLiteratureRef,
  ProjectAnalysisSnapshot,
  ProjectListEntry,
  ProposalGuardrailWarning,
  StructuredError,
} from "../../api/types";
import type { ClonePrefill } from "../../pages/WorkbenchPage";
import { usePortal } from "../../state/PortalContext";
import { formatPropertyLabel, shortenFileName } from "../../utils/format";
import { extractCitationKeys, makeCitationKey, renderSafeMarkdown } from "../../utils/safeMarkdown";
import { FourElementCallout } from "../FourElementCallout";
import { IconAlert, IconRefresh, IconX } from "../Icons";

const DOE_METHODS: Array<{ value: string; label: string }> = [
  { value: "", label: "自动推荐" },
  { value: "orthogonal_l4", label: "正交表 L4 (orthogonal_l4)" },
  { value: "orthogonal_l8", label: "正交表 L8 (orthogonal_l8)" },
  { value: "orthogonal_l9", label: "正交表 L9 (orthogonal_l9)" },
  { value: "rsm_ccd", label: "响应面中心复合 (rsm_ccd)" },
  { value: "steepest_ascent", label: "最速上升 (steepest_ascent)" },
];

const MODE_D_EXAMPLES = [
  "基于当前目标差距和红线约束，给出下一轮最优配方与工艺参数推荐",
  "如何提升缺口冲击强度同时保持阻燃 UL94 V-0 且避免加工红线？",
  "分析历史批次的关键敏感因子，并给出 2 组高增益验证实验方案",
];

interface ModeDTabProps {
  isActive?: boolean;
  projects: ProjectListEntry[];
  projectsLoading: boolean;
  projectsError: StructuredError | null;
  selectedProjectCode: string;
  projectScope: string;
  onSelectProject: (code: string) => void;
  snapshot: ProjectAnalysisSnapshot | null;
  snapshotLoading: boolean;
  snapshotError: StructuredError | null;
  onRefresh: () => void;
  onJumpToImport: () => void;
  onPrefillClone: (prefill: ClonePrefill) => void;
  canWrite?: boolean;
  onOpenCreateProject?: () => void;
  onOpenEditProject?: () => void;
}

function severityPillClass(severity: string): string {
  if (severity === "blocker" || severity === "error") return "pill-err";
  if (severity === "warning") return "pill-warn";
  return "pill-subtle";
}

function confidencePillClass(level: string | null | undefined): string {
  if (level === "high" || level === "low_uncertainty") return "pill-ok";
  if (level === "medium") return "pill-hybrid";
  return "pill-warn";
}

export const ModeDTab: React.FC<ModeDTabProps> = ({
  isActive = true,
  projects,
  projectsLoading,
  projectsError,
  selectedProjectCode,
  projectScope,
  onSelectProject,
  snapshot,
  snapshotLoading,
  snapshotError,
  onRefresh,
  onJumpToImport,
  onPrefillClone,
  canWrite = true,
  onOpenCreateProject,
  onOpenEditProject,
}) => {
  const { scope, credVersion, openEvidence, openCredentialModal } = usePortal();

  // DoE state
  const [doeMethod, setDoeMethod] = useState<string>("");
  const [doeData, setDoeData] = useState<DoeRecommendation | null>(null);
  const [doeLoading, setDoeLoading] = useState(false);
  const [doeError, setDoeError] = useState<StructuredError | null>(null);
  const doeAbortRef = useRef<AbortController | null>(null);
  const doeSeqRef = useRef(0);
  const doeLoadedKeyRef = useRef<string>("");

  // Mode D streaming state
  const [query, setQuery] = useState("");
  const [includeLit, setIncludeLit] = useState(true);
  const [topKInput, setTopKInput] = useState("5");
  const [adviseRunning, setAdviseRunning] = useState(false);
  const [adviseStage, setAdviseStage] = useState<AdviseStageEvent | null>(null);
  const [streamText, setStreamText] = useState("");
  const [revisedNotice, setRevisedNotice] = useState<string | null>(null);
  const [liveLiterature, setLiveLiterature] = useState<ExternalLiteratureRef[]>([]);
  const [liveWarnings, setLiveWarnings] = useState<ProposalGuardrailWarning[]>([]);
  const [liveBlocked, setLiveBlocked] = useState(false);
  const [liveRepairAttempted, setLiveRepairAttempted] = useState(false);
  const [liveRepairSucceeded, setLiveRepairSucceeded] = useState(false);
  const [adviseResult, setAdviseResult] = useState<ExperimentAdviseResult | null>(null);
  const [adviseError, setAdviseError] = useState<StructuredError | null>(null);
  const adviseAbortRef = useRef<AbortController | null>(null);

  const clearLiveAdviseState = useCallback(() => {
    setStreamText("");
    setRevisedNotice(null);
    setLiveLiterature([]);
    setLiveWarnings([]);
    setLiveBlocked(false);
    setLiveRepairAttempted(false);
    setLiveRepairSucceeded(false);
  }, []);

  const loadDoe = useCallback(async (requestKey?: string) => {
    if (!selectedProjectCode) {
      setDoeData(null);
      setDoeError(null);
      return;
    }
    doeAbortRef.current?.abort();
    const ctrl = new AbortController();
    doeAbortRef.current = ctrl;
    const seq = ++doeSeqRef.current;

    const resetLoadedKeyIfMatch = () => {
      if (requestKey && doeLoadedKeyRef.current === requestKey) {
        doeLoadedKeyRef.current = "";
      }
    };

    setDoeLoading(true);
    setDoeError(null);
    void scope;
    void credVersion;
    try {
      const res = await apiClient.getProjectDoe(
        selectedProjectCode,
        {
          caller_scope_filter: projectScope,
          method: doeMethod || undefined,
        },
        ctrl.signal,
      );
      if (seq !== doeSeqRef.current || ctrl.signal.aborted) {
        resetLoadedKeyIfMatch();
        return;
      }
      setDoeData(res.data);
    } catch (err) {
      if (seq !== doeSeqRef.current || ctrl.signal.aborted) {
        resetLoadedKeyIfMatch();
        return;
      }
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") {
        resetLoadedKeyIfMatch();
        return;
      }
      setDoeData(null);
      if (err instanceof ApiClientError) {
        setDoeError(err.structured);
      } else {
        setDoeError({
          kind: "network",
          step: "DoE 代理模型加载失败",
          reason: "无法获取确定性 DoE 候选方案",
          impact: "课题快照与方案推理仍可使用",
          nextStep: "请点击重试或切换 DoE 方法。",
          retryable: true,
        });
      }
    } finally {
      if (seq === doeSeqRef.current && !ctrl.signal.aborted) {
        setDoeLoading(false);
      }
    }
  }, [selectedProjectCode, projectScope, doeMethod, scope, credVersion]);

  const snapshotRunCount =
    snapshot && snapshot.project_code === selectedProjectCode ? (snapshot.run_count ?? 0) : null;
  const snapshotRedlines = Array.isArray(snapshot?.redlines) ? snapshot.redlines : [];
  const snapshotTargetGaps = Array.isArray(snapshot?.target_gaps) ? snapshot.target_gaps : [];

  const doeRequestKey = selectedProjectCode
    ? `${selectedProjectCode}|${projectScope}|${doeMethod}|${scope}|${credVersion}|${snapshotRunCount ?? ""}`
    : "";

  const handleManualDoeRefresh = useCallback(() => {
    doeLoadedKeyRef.current = doeRequestKey;
    void loadDoe(doeRequestKey);
  }, [doeRequestKey, loadDoe]);

  useEffect(() => {
    // Reset DoE and Mode D state when project, scope, or credentials change
    doeAbortRef.current?.abort();
    doeAbortRef.current = null;
    doeLoadedKeyRef.current = "";
    adviseAbortRef.current?.abort();
    adviseAbortRef.current = null;
    setDoeData(null);
    setDoeError(null);
    setAdviseRunning(false);
    setAdviseStage(null);
    clearLiveAdviseState();
    setAdviseResult(null);
    setAdviseError(null);
  }, [selectedProjectCode, scope, credVersion, clearLiveAdviseState]);

  useEffect(() => {
    if (!isActive || !selectedProjectCode || snapshotRunCount === null) {
      return;
    }
    if (doeLoadedKeyRef.current === doeRequestKey) {
      return;
    }
    doeLoadedKeyRef.current = doeRequestKey;
    void loadDoe(doeRequestKey);
  }, [isActive, loadDoe, selectedProjectCode, snapshotRunCount, doeRequestKey]);

  useEffect(() => {
    return () => {
      doeAbortRef.current?.abort();
      doeLoadedKeyRef.current = "";
      adviseAbortRef.current?.abort();
    };
  }, []);

  const handleCancelAdvise = () => {
    if (!adviseAbortRef.current) return;
    const ctrl = adviseAbortRef.current;
    adviseAbortRef.current = null;
    setAdviseRunning(false);
    setAdviseStage(null);
    clearLiveAdviseState();
    setAdviseError(makeCancelledWaitError());
    ctrl.abort();
  };

  const commitTopK = (): number => {
    const parsed = Number.parseInt(topKInput.trim(), 10);
    const clamped = Number.isNaN(parsed) ? 5 : Math.max(1, Math.min(20, Math.round(parsed)));
    setTopKInput(String(clamped));
    return clamped;
  };

  const handleSubmitAdvise = async (e?: React.FormEvent) => {
    e?.preventDefault();
    if (!selectedProjectCode || adviseRunning) return;
    const trimmed = query.trim();
    if (!trimmed) {
      setAdviseError({
        kind: "validation",
        step: "推理未发起",
        reason: "请输入课题实验方案咨询问题",
        impact: "当前课题数据未受影响",
        nextStep: "填写问题或点击示例芯片后重试。",
        retryable: false,
      });
      return;
    }

    const effectiveTopK = commitTopK();

    const ctrl = new AbortController();
    adviseAbortRef.current = ctrl;
    setAdviseRunning(true);
    setAdviseError(null);
    setAdviseResult(null);
    setAdviseStage({ stage: "init", label: "正在连接实验方案推理流…" });
    setStreamText("");
    setRevisedNotice(null);
    setLiveLiterature([]);
    setLiveWarnings([]);
    setLiveBlocked(false);
    setLiveRepairAttempted(false);
    setLiveRepairSucceeded(false);

    try {
      const res = await apiClient.postProjectAdviseStream(
        selectedProjectCode,
        {
          query: trimmed,
          caller_scope_filter: projectScope,
          include_literature: includeLit,
          top_k: effectiveTopK,
        },
        {
          signal: ctrl.signal,
          onStage: (evt) => {
            if (adviseAbortRef.current !== ctrl || ctrl.signal.aborted) return;
            setAdviseStage(evt);
          },
          onSnapshot: (evt) => {
            if (adviseAbortRef.current !== ctrl || ctrl.signal.aborted) return;
            if (evt.doe_recommendation) {
              setDoeData(evt.doe_recommendation);
            }
          },
          onLiterature: (evt) => {
            if (adviseAbortRef.current !== ctrl || ctrl.signal.aborted) return;
            setLiveLiterature(evt.literature_refs ?? []);
          },
          onToken: (evt) => {
            if (adviseAbortRef.current !== ctrl || ctrl.signal.aborted) return;
            if (evt.delta) {
              setStreamText((prev) => prev + evt.delta);
            }
          },
          onProposalRevised: (evt) => {
            if (adviseAbortRef.current !== ctrl || ctrl.signal.aborted) return;
            setStreamText(evt.proposal_text);
            setLiveBlocked(evt.blocked_by_guardrail);
            setLiveRepairAttempted(evt.self_repair_attempted);
            setLiveRepairSucceeded(evt.self_repair_succeeded);
            setLiveWarnings(evt.guardrail_warnings ?? []);
            if (evt.blocked_by_guardrail) {
              setRevisedNotice("物理/红线护栏已阻断高风险建议，输出已切换为受护栏约束的安全方案。");
            } else if (evt.self_repair_attempted && evt.self_repair_succeeded) {
              setRevisedNotice("物理护栏已触发自动自修复，建议正文已平滑替换为合规方案。");
            } else {
              setRevisedNotice("护栏校验已修订流式草稿，请核对下方警示项。");
            }
          },
        },
      );
      if (adviseAbortRef.current !== ctrl || ctrl.signal.aborted) return;
      setAdviseResult(res.data);
      setStreamText(res.data.proposal_text);
      setLiveLiterature(res.data.literature_refs ?? []);
      setLiveWarnings(res.data.guardrail_warnings ?? []);
      setLiveBlocked(res.data.blocked_by_guardrail);
      setLiveRepairAttempted(res.data.self_repair_attempted);
      setLiveRepairSucceeded(res.data.self_repair_succeeded);
      if (res.data.doe_recommendation) {
        setDoeData(res.data.doe_recommendation);
      }
    } catch (err) {
      if (adviseAbortRef.current !== ctrl || ctrl.signal.aborted) return;
      clearLiveAdviseState();
      if (err instanceof ApiClientError) {
        setAdviseError(err.structured);
      } else {
        setAdviseError({
          kind: "network",
          step: "实验方案推理失败",
          reason: "流式连接中断或服务端响应异常",
          impact: "你的输入已保留，课题实验数据未受影响",
          nextStep: "请检查服务状态后重试。",
          retryable: true,
        });
      }
    } finally {
      if (adviseAbortRef.current === ctrl) {
        adviseAbortRef.current = null;
        setAdviseRunning(false);
        setAdviseStage(null);
      }
    }
  };

  const handlePrefillCandidate = (candidate: DoeCandidateRun) => {
    const parentRunCode =
      snapshot?.joint_best_run_code || snapshot?.runs?.[0]?.run_code || undefined;
    onPrefillClone({ parentRunCode, candidate });
  };

  const displayedProposal = adviseResult?.proposal_text ?? streamText;
  const displayedWarnings = adviseResult?.guardrail_warnings ?? liveWarnings;
  const displayedLitRefs = adviseResult?.literature_refs ?? liveLiterature;
  const litCitationMeta = useMemo(() => {
    const citations: AnswerCitationPayload[] = [];
    const availableKeys = new Set<string>();
    displayedLitRefs.forEach((ref) => {
      const pageNo = Number.isFinite(ref.page_no) ? ref.page_no : 1;
      const key = makeCitationKey(ref.doc_id, ref.block_id, pageNo);
      availableKeys.add(key);
      citations.push({
        doc_id: ref.doc_id,
        block_id: ref.block_id,
        page_no: pageNo,
        evidence_role: "literature_text",
        verified: true,
        file_name: ref.file_name,
      });
    });

    const indexMap = new Map<string, number>();
    // Match QaStudioPage ordering: assign badge indices by first appearance in proposal text
    if (displayedProposal) {
      for (const key of extractCitationKeys(displayedProposal)) {
        if (!indexMap.has(key) && availableKeys.has(key)) {
          indexMap.set(key, indexMap.size + 1);
        }
      }
    }
    displayedLitRefs.forEach((ref) => {
      const pageNo = Number.isFinite(ref.page_no) ? ref.page_no : 1;
      const key = makeCitationKey(ref.doc_id, ref.block_id, pageNo);
      if (!indexMap.has(key)) {
        indexMap.set(key, indexMap.size + 1);
      }
    });
    return { citations, indexMap };
  }, [displayedLitRefs, displayedProposal]);
  const isBlocked = adviseResult?.blocked_by_guardrail ?? liveBlocked;
  const isRepairAttempted = adviseResult?.self_repair_attempted ?? liveRepairAttempted;
  const isRepairSucceeded = adviseResult?.self_repair_succeeded ?? liveRepairSucceeded;

  return (
    <div className="wb-stack">
      {/* Project Selector Bar */}
      <section className="surface-panel" aria-label="实验课题选择">
        <div className="wb-toolbar">
          <div className="wb-toolbar-left">
            <label htmlFor="wb-project-select" className="wb-inline-label">
              当前实验课题
            </label>
            <select
              id="wb-project-select"
              className="select"
              style={{ minWidth: 280 }}
              disabled={projectsLoading || projects.length === 0}
              value={selectedProjectCode}
              onChange={(e) => onSelectProject(e.target.value)}
            >
              {projects.length === 0 ? (
                <option value="">{projectsLoading ? "加载课题中…" : "暂无可用课题"}</option>
              ) : (
                projects.map((p) => (
                  <option key={p.project_code} value={p.project_code}>
                    {p.project_code} · {p.title} ({p.polymer_family} · {p.run_count} 批次)
                  </option>
                ))
              )}
            </select>
            {selectedProjectCode ? (
              <span className="cond-tag mono">{projectScope}</span>
            ) : null}
          </div>
          <div className="wb-toolbar-right">
            {onOpenCreateProject ? (
              <button
                type="button"
                className="btn btn-sm btn-primary"
                disabled={!canWrite}
                title={!canWrite ? "当前为只读角色 (reader)，无权新建课题" : "新建实验课题"}
                onClick={onOpenCreateProject}
              >
                + 新建课题
              </button>
            ) : null}
            {onOpenEditProject && selectedProjectCode ? (
              <button
                type="button"
                className="btn btn-sm"
                disabled={!canWrite}
                title={!canWrite ? "当前为只读角色 (reader)，无权编辑或归档课题" : "编辑或归档当前课题"}
                onClick={onOpenEditProject}
              >
                编辑 / 归档课题
              </button>
            ) : null}
            <button
              type="button"
              className="btn btn-sm"
              disabled={projectsLoading || snapshotLoading}
              onClick={onRefresh}
            >
              <IconRefresh size={12} />
              <span>刷新课题快照</span>
            </button>
          </div>
        </div>

        {projectsError ? (
          <FourElementCallout
            error={projectsError}
            onRetry={onRefresh}
            onOpenCredentials={openCredentialModal}
          />
        ) : null}

        {!projectsLoading && !projectsError && projects.length === 0 ? (
          <div className="empty-state" role="status" style={{ marginTop: 12 }}>
            <div className="empty-state-title">当前作用域下暂无实验课题</div>
            <div className="empty-state-desc">
              你可以先下载 7-Sheet Excel 实验模板导入结构化课题数据，或上传非标周报抽取实验草案。
            </div>
            <button type="button" className="btn btn-primary btn-sm" onClick={onJumpToImport}>
              前往周报与表格导入 →
            </button>
          </div>
        ) : null}
      </section>

      {selectedProjectCode ? (
        <>
          {/* Section 1: Snapshot Overview */}
          <section className="surface-panel" aria-label="课题实验快照概览">
            <div className="section-head">
              <div className="section-title">
                <span className="dot dot-ok" aria-hidden="true" />
                <span>课题实验快照与目标缺口</span>
                {snapshot ? (
                  <span className="pill pill-subtle mono">
                    {snapshot.project_code} · {snapshot.polymer_family}
                  </span>
                ) : null}
              </div>
              {snapshot?.joint_summary ? (
                <span className="section-note">{snapshot.joint_summary}</span>
              ) : null}
            </div>

            {snapshotLoading ? (
              <div className="loading-box" role="status">
                <span className="pulse-ring" aria-hidden="true" />
                <span>正在加载课题实验快照…</span>
              </div>
            ) : null}

            {!snapshotLoading && snapshotError ? (
              <FourElementCallout
                error={snapshotError}
                onRetry={onRefresh}
                onOpenCredentials={openCredentialModal}
              />
            ) : null}

            {!snapshotLoading && snapshot ? (
              <>
                <div className="wb-kpi-strip" aria-label="课题核心指标">
                  <div className="wb-kpi-cell">
                    <div className="metric-top">
                      <span>实验批次数</span>
                      <span className="metric-idx mono">01</span>
                    </div>
                    <div className="metric-val mono">{snapshot.run_count}</div>
                    <div className="metric-sub">已入库实验记录批次</div>
                  </div>

                  <div className="wb-kpi-cell">
                    <div className="metric-top">
                      <span>目标达标进度</span>
                      <span className="metric-idx mono">02</span>
                    </div>
                    <div className="metric-val mono">
                      {snapshot.joint_must_met_count}/{snapshot.joint_must_total}
                    </div>
                    <div className="metric-sub">
                      {snapshot.joint_feasible ? (
                        <span className="pill pill-ok">全部必达目标已满足</span>
                      ) : (
                        <span className="pill pill-warn">仍存在必达指标缺口</span>
                      )}
                    </div>
                  </div>

                  <div className="wb-kpi-cell">
                    <div className="metric-top">
                      <span>当前综合最优批次</span>
                      <span className="metric-idx mono">03</span>
                    </div>
                    <div className="metric-val mono">{snapshot.joint_best_run_code ?? "—"}</div>
                    <div className="metric-sub">基于联合必达目标排序</div>
                  </div>

                  <div className="wb-kpi-cell">
                    <div className="metric-top">
                      <span>红线阻断项数</span>
                      <span className="metric-idx mono">04</span>
                    </div>
                    <div className="metric-val mono">{snapshotRedlines.length}</div>
                    <div className="metric-sub">
                      {snapshotRedlines.length > 0 ? (
                        <span className="pill pill-err">存在工艺/性能红线</span>
                      ) : (
                        <span className="pill pill-ok">暂无红线阻断</span>
                      )}
                    </div>
                  </div>
                </div>

                {/* Target Gaps Table */}
                {snapshotTargetGaps.length > 0 ? (
                  <div style={{ marginTop: 16 }}>
                    <div className="section-micro" style={{ marginBottom: 8 }}>
                      目标指标差距矩阵（{snapshotTargetGaps.length} 项）
                    </div>
                    <div className="table-frame">
                      <table>
                        <thead>
                          <tr>
                            <th>物性指标</th>
                            <th>目标要求</th>
                            <th>最优批次</th>
                            <th className="num">最优实测</th>
                            <th>达标状态</th>
                            <th className="num">差距</th>
                            <th>状态说明</th>
                          </tr>
                        </thead>
                        <tbody>
                          {snapshotTargetGaps.map((gap, idx) => (
                            <tr key={`${gap.property_name_std}-${idx}`}>
                              <td>
                                <div style={{ fontWeight: 600 }}>
                                  {formatPropertyLabel(gap.property_name_std)}
                                </div>
                                <div className="section-note mono">{gap.property_name_std}</div>
                              </td>
                              <td>
                                <span className="mono">{gap.target_display}</span>
                                <span className="cond-tag mono" style={{ marginLeft: 6 }}>
                                  {gap.priority}
                                </span>
                              </td>
                              <td className="mono">{gap.best_run_code ?? "—"}</td>
                              <td className="num mono">{gap.best_value_display ?? "—"}</td>
                              <td>
                                <span className={`pill ${gap.met ? "pill-ok" : "pill-warn"}`}>
                                  <span
                                    className={`dot ${gap.met ? "dot-ok" : "dot-warn"}`}
                                    aria-hidden="true"
                                  />
                                  <span>{gap.met ? "已达标" : "未达标"}</span>
                                </span>
                              </td>
                              <td className="num mono">
                                {gap.gap_value !== null
                                  ? `${gap.gap_value > 0 ? "+" : ""}${gap.gap_value}${gap.gap_unit ? ` ${gap.gap_unit}` : ""}`
                                  : "—"}
                              </td>
                              <td className="section-note">{gap.status_note || "—"}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                ) : null}

                {/* Redlines Alert List */}
                {snapshotRedlines.length > 0 ? (
                  <div className="wb-redlines-box" style={{ marginTop: 16 }} aria-label="实验红线警报">
                    <div className="section-micro" style={{ marginBottom: 8 }}>
                      红线阻断与失败教训（{snapshotRedlines.length} 条）
                    </div>
                    <div className="wb-redline-list">
                      {snapshotRedlines.map((rl, idx) => (
                        <div key={`${rl.run_code}-${idx}`} className="wb-redline-item">
                          <div className="wb-redline-head">
                            <span className="cond-tag mono">{rl.run_code}</span>
                            <span className={`pill ${severityPillClass(rl.severity)}`}>
                              {rl.severity}
                            </span>
                            {rl.failure_category ? (
                              <span className="cond-tag">{rl.failure_category}</span>
                            ) : null}
                          </div>
                          <div className="wb-redline-body">{rl.summary_text}</div>
                          {(rl.formulation_hint || rl.process_hint) ? (
                            <div className="wb-redline-hints section-note mono">
                              {rl.formulation_hint ? <span>配方特征：{rl.formulation_hint}</span> : null}
                              {rl.process_hint ? <span>工艺特征：{rl.process_hint}</span> : null}
                            </div>
                          ) : null}
                        </div>
                      ))}
                    </div>
                  </div>
                ) : null}
              </>
            ) : null}
          </section>

          {/* Section 2: Deterministic DoE Panel */}
          <section className="surface-panel" aria-label="确定性 DoE 代理模型与候选方案">
            <div className="section-head">
              <div className="section-title">
                <span className="dot dot-ref" aria-hidden="true" />
                <span>确定性 DoE 实验设计与候选方案</span>
                <span className="section-note mono">GET /api/v1/projects/{selectedProjectCode}/doe</span>
              </div>
              <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                <label htmlFor="wb-doe-method" className="section-note">
                  设计方法
                </label>
                <select
                  id="wb-doe-method"
                  className="select select-sm"
                  value={doeMethod}
                  onChange={(e) => setDoeMethod(e.target.value)}
                >
                  {DOE_METHODS.map((m) => (
                    <option key={m.value || "auto"} value={m.value}>
                      {m.label}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={doeLoading}
                  onClick={handleManualDoeRefresh}
                >
                  <IconRefresh size={12} />
                  <span>刷新 DoE</span>
                </button>
              </div>
            </div>

            {doeLoading ? (
              <div className="loading-box" role="status">
                <span className="pulse-ring" aria-hidden="true" />
                <span>正在计算 DoE 代理模型与推荐候选…</span>
              </div>
            ) : null}

            {!doeLoading && doeError ? (
              <FourElementCallout
                error={doeError}
                onRetry={handleManualDoeRefresh}
                onOpenCredentials={openCredentialModal}
              />
            ) : null}

            {!doeLoading && doeData ? (
              <>
                <div className="wb-telemetry-pills" aria-label="DoE 代理模型遥测指标">
                  <span className="pill pill-hybrid mono">方法: {doeData.method}</span>
                  <span className="pill pill-subtle mono">代理模型: {doeData.surrogate_model}</span>
                  <span className={`pill ${confidencePillClass(doeData.confidence)}`}>
                    置信度: {doeData.confidence}
                  </span>
                  {doeData.loocv_r2 !== null ? (
                    <span className="pill pill-subtle mono">
                      LOOCV R²: {doeData.loocv_r2.toFixed(3)}
                    </span>
                  ) : null}
                  {doeData.loocv_rmse !== null ? (
                    <span className="pill pill-subtle mono">
                      LOOCV RMSE: {doeData.loocv_rmse.toFixed(3)}
                    </span>
                  ) : null}
                  {doeData.uncertainty_tier ? (
                    <span className="pill pill-subtle">
                      不确定度: {doeData.uncertainty_tier}
                    </span>
                  ) : null}
                  {doeData.ul94_modeling ? (
                    <span className="pill pill-ref">UL94 建模: {doeData.ul94_modeling}</span>
                  ) : null}
                  <span className="section-note mono">样本批次: {doeData.n_runs_used}</span>
                </div>

                {doeData.active_factors.length > 0 ? (
                  <div style={{ marginTop: 12 }}>
                    <div className="section-micro" style={{ marginBottom: 6 }}>
                      敏感因子分析（{doeData.active_factors.length} 项）
                    </div>
                    <div className="wb-factor-chips">
                      {doeData.active_factors.map((f) => {
                        const sensEntries = Object.entries(f.sensitivity_by_target || {});
                        return (
                          <div key={f.factor_key} className="wb-factor-chip">
                            <div className="wb-factor-head">
                              <span style={{ fontWeight: 600 }}>{f.label}</span>
                              <span className="cond-tag mono">{f.factor_kind}</span>
                            </div>
                            <div className="section-note mono">
                              区间 [{f.observed_min}, {f.observed_max}] {f.unit}
                              {f.best_run_value !== null ? ` · 最优 ${f.best_run_value}` : ""}
                            </div>
                            <div className="section-note">
                              趋势：{f.effect_direction}
                              {sensEntries.length > 0
                                ? ` · 敏感度 ${sensEntries
                                    .map(([k, v]) => `${formatPropertyLabel(k)}=${v.toFixed(2)}`)
                                    .join(" / ")}`
                                : ""}
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  </div>
                ) : null}

                {doeData.candidates.length > 0 ? (
                  <div style={{ marginTop: 14 }}>
                    <div className="section-micro" style={{ marginBottom: 8 }}>
                      推荐候选实验方案（{doeData.candidates.length} 组）
                    </div>
                    <div className="table-frame">
                      <table>
                        <thead>
                          <tr>
                            <th>候选编号 / 策略</th>
                            <th className="num">满意度</th>
                            <th>推荐配方 (wt%)</th>
                            <th>推荐工艺窗口</th>
                            <th>护栏检查</th>
                            <th>推荐理由</th>
                            <th className="num">操作</th>
                          </tr>
                        </thead>
                        <tbody>
                          {doeData.candidates.map((cand) => (
                            <tr key={cand.candidate_code}>
                              <td>
                                <div className="mono" style={{ fontWeight: 700 }}>
                                  {cand.candidate_code}
                                </div>
                                <div className="section-note">{cand.strategy}</div>
                              </td>
                              <td className="num mono">
                                <strong>{(cand.desirability_score * 100).toFixed(1)}%</strong>
                              </td>
                              <td>
                                <div className="cond-line">
                                  {Object.entries(cand.formulation_wt_pct).length > 0 ? (
                                    Object.entries(cand.formulation_wt_pct).map(([k, v]) => (
                                      <span key={k} className="cond-tag mono">
                                        {k}: {v}%
                                      </span>
                                    ))
                                  ) : (
                                    <span className="section-note">—</span>
                                  )}
                                </div>
                              </td>
                              <td>
                                <div className="cond-line">
                                  {Object.entries(cand.process_settings).length > 0 ? (
                                    Object.entries(cand.process_settings).map(([k, v]) => (
                                      <span key={k} className="cond-tag mono">
                                        {k}: {v}
                                      </span>
                                    ))
                                  ) : (
                                    <span className="section-note">—</span>
                                  )}
                                </div>
                              </td>
                              <td>
                                <div className="cond-line">
                                  <span
                                    className={`pill ${cand.avoids_blockers ? "pill-ok" : "pill-warn"}`}
                                  >
                                    {cand.avoids_blockers ? "避开红线" : "靠近红线"}
                                  </span>
                                  <span
                                    className={`pill ${cand.wt_sum_ok ? "pill-ok" : "pill-err"}`}
                                  >
                                    {cand.wt_sum_ok ? "wt% 守恒" : "wt% 偏离"}
                                  </span>
                                </div>
                              </td>
                              <td style={{ maxWidth: 260, fontSize: 12.5 }}>{cand.rationale}</td>
                              <td className="num">
                                <button
                                  type="button"
                                  className="btn btn-sm btn-primary"
                                  onClick={() => handlePrefillCandidate(cand)}
                                >
                                  一键预填至克隆表单
                                </button>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                ) : (
                  <div className="empty-state" style={{ marginTop: 12 }}>
                    <div className="empty-state-title">当前样本尚不足以生成 DoE 候选</div>
                    <div className="empty-state-desc">
                      {doeData.notes.join("；") || "请先导入或克隆更多实验批次后刷新 DoE。"}
                    </div>
                  </div>
                )}
              </>
            ) : null}
          </section>

          {/* Section 3: Live Mode D Streaming Advisor */}
          <section className="surface-panel" aria-label="Mode D 实时实验方案推理">
            <div className="section-head">
              <div className="section-title">
                <span className="dot dot-hybrid" aria-hidden="true" />
                <span>Mode D 实验方案实时推理</span>
                <span className="section-note mono">
                  POST /api/v1/projects/{selectedProjectCode}/advise/stream
                </span>
              </div>
            </div>

            <form className="composer" onSubmit={(e) => void handleSubmitAdvise(e)}>
              <textarea
                id="wb-advise-query"
                className="composer-textarea"
                aria-label="输入实验方案推理问题"
                placeholder="输入希望探索的配方/工艺目标与约束问题（Ctrl/Cmd + Enter 发起推理）…"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                onKeyDown={(e) => {
                  if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
                    e.preventDefault();
                    void handleSubmitAdvise();
                  }
                }}
              />
              <div className="composer-bar">
                <div className="composer-controls">
                  <label className="switch-inline">
                    <input
                      type="checkbox"
                      checked={includeLit}
                      onChange={(e) => setIncludeLit(e.target.checked)}
                    />
                    <span>联合外部文献机理检索 (include_literature)</span>
                  </label>
                  <label className="switch-inline">
                    <span>文献 Top-K</span>
                    <input
                      type="number"
                      className="input input-sm mono"
                      style={{ width: 60 }}
                      min={1}
                      max={20}
                      value={topKInput}
                      onChange={(e) => {
                        setTopKInput(e.target.value);
                      }}
                      onBlur={() => {
                        commitTopK();
                      }}
                    />
                  </label>
                </div>

                <div className="composer-submit-group">
                  {adviseRunning ? (
                    <button
                      type="button"
                      className="btn btn-sm btn-danger"
                      onClick={handleCancelAdvise}
                    >
                      <IconX size={13} />
                      <span>取消请求</span>
                    </button>
                  ) : (
                    <button type="submit" className="btn btn-primary btn-sm">
                      发起实验方案推理 ↵
                    </button>
                  )}
                </div>
              </div>
            </form>

            <div className="prompt-chips" aria-label="Mode D 示例问题">
              {MODE_D_EXAMPLES.map((ex) => (
                <button
                  key={ex}
                  type="button"
                  className="prompt-chip"
                  onClick={() => setQuery(ex)}
                >
                  {ex}
                </button>
              ))}
            </div>

            {adviseRunning && adviseStage ? (
              <div className="callout callout-accent" role="status" aria-live="polite">
                <div className="callout-title">
                  <span className="pulse-ring" aria-hidden="true" />
                  <span>{adviseStage.label}</span>
                  <span className="pill pill-subtle mono">{adviseStage.stage}</span>
                </div>
              </div>
            ) : null}

            {adviseError ? (
              <FourElementCallout
                error={adviseError}
                onRetry={() => void handleSubmitAdvise()}
                onOpenCredentials={openCredentialModal}
              />
            ) : null}

            {revisedNotice ? (
              <div
                className={`callout ${isBlocked ? "callout-err" : "callout-warn"}`}
                role="status"
                aria-live="polite"
              >
                <div className="callout-title">
                  <span className={`dot ${isBlocked ? "dot-err" : "dot-warn"}`} aria-hidden="true" />
                  <span>{revisedNotice}</span>
                </div>
              </div>
            ) : null}

            {(displayedProposal || adviseResult) ? (
              <div className="answer-shell answer-shell-c" style={{ marginTop: 16 }}>
                <div className="answer-meta">
                  <div className="answer-meta-left">
                    <span className="pill pill-hybrid">
                      <span className="dot dot-hybrid" aria-hidden="true" />
                      <span>Mode D · 实验方案建议</span>
                    </span>
                    {isBlocked ? (
                      <span className="pill pill-err">[护栏阻断]</span>
                    ) : null}
                    {adviseResult?.abstained ? (
                      <span className="pill pill-warn">[已拒答]</span>
                    ) : null}
                    {isRepairAttempted ? (
                      <span className={`pill ${isRepairSucceeded ? "pill-ok" : "pill-warn"}`}>
                        {isRepairSucceeded ? "护栏自修复成功" : "护栏自修复未通过"}
                      </span>
                    ) : null}
                    {adviseRunning ? (
                      <span className="stream-live-indicator">
                        <span>实时推理中</span>
                        <span className="stream-live-cursor" aria-hidden="true" />
                      </span>
                    ) : null}
                  </div>
                </div>

                {adviseRunning && streamText && !adviseResult ? (
                  <div
                    className="callout callout-warn"
                    role="status"
                    aria-live="polite"
                    style={{ marginTop: 10, marginBottom: 10 }}
                  >
                    <div className="callout-title">
                      <span className="dot dot-warn" aria-hidden="true" />
                      <span>方案生成中 · 待确定性护栏校验</span>
                    </div>
                  </div>
                ) : null}

                {adviseResult?.abstained ? (
                  <div
                    className="callout callout-warn"
                    role="status"
                    style={{ marginTop: 10, marginBottom: 10 }}
                  >
                    <div className="callout-title">
                      <IconAlert size={14} />
                      <span>
                        模型已保守拒答（证据不足或触发安全边界）
                        {adviseResult.abstention_reason
                          ? `：${adviseResult.abstention_reason}`
                          : ""}
                      </span>
                    </div>
                  </div>
                ) : null}

                {displayedWarnings.length > 0 ? (
                  <div className="warnings-strip" role="status">
                    {displayedWarnings.map((w, idx) => (
                      <div key={`${w.code}-${idx}`} className="warning-item">
                        <IconAlert size={14} />
                        <span>
                          <strong className="mono">[{w.code}]</strong> ({w.severity}) {w.message}
                        </span>
                      </div>
                    ))}
                  </div>
                ) : null}

                <div className="answer-section">
                  {renderSafeMarkdown(displayedProposal, {
                    citations: litCitationMeta.citations,
                    citationIndexMap: litCitationMeta.indexMap,
                    onOpenEvidence: openEvidence,
                  })}
                </div>

                {displayedLitRefs.length > 0 ? (
                  <div className="citations-tray">
                    <div className="section-micro" style={{ marginBottom: 8 }}>
                      引用外部文献参考（{displayedLitRefs.length} 条 · 点击溯源原文）
                    </div>
                    <div className="wb-lit-list">
                      {displayedLitRefs.map((ref, idx) => (
                        <button
                          key={`${ref.doc_id}-${ref.block_id}-${idx}`}
                          type="button"
                          className="evidence-highlight-card"
                          onClick={() =>
                            openEvidence({
                              blockId: ref.block_id,
                              titleHint: ref.file_name || ref.doc_id,
                            })
                          }
                        >
                          <div className="evidence-highlight-head">
                            <span className="dot dot-ref" aria-hidden="true" />
                            <span>
                              {ref.file_name
                                ? shortenFileName(ref.file_name, 38)
                                : shortenFileName(ref.doc_id, 24)}
                            </span>
                            <span className="pill pill-subtle mono">p.{ref.page_no}</span>
                            <span className="section-note">点击溯源 ↗</span>
                          </div>
                          <div className="evidence-highlight-excerpt">{ref.excerpt}</div>
                        </button>
                      ))}
                    </div>
                  </div>
                ) : null}
              </div>
            ) : null}
          </section>
        </>
      ) : null}
    </div>
  );
};
