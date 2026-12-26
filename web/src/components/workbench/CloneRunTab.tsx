import React, { useEffect, useMemo, useRef, useState } from "react";
import { ApiClientError, apiClient } from "../../api/client";
import type {
  CloneRunRequest,
  CloneRunResponse,
  ConditionState,
  FormulationComponentInput,
  OutcomeNoteInput,
  PatchRunResultsRequest,
  PatchRunResultsResponse,
  ProcessParamInput,
  ProjectAnalysisSnapshot,
  ProjectListEntry,
  RunOverallStatus,
  RunPropertySummary,
  RunSummary,
  StructuredError,
  TestResultInput,
} from "../../api/types";
import type { ClonePrefill } from "../../pages/WorkbenchPage";
import { usePortal } from "../../state/PortalContext";
import {
  EXTENDED_PROPERTY_VOCABULARY,
  formatDisplayUnit,
  formatPropertyLabel,
  formatPropertyOptionLabel,
} from "../../utils/format";
import { FourElementCallout } from "../FourElementCallout";
import { IconAlert, IconCheck, IconPlus, IconX } from "../Icons";

interface CloneRunTabProps {
  projects: ProjectListEntry[];
  selectedProjectCode: string;
  onSelectProject: (code: string) => void;
  snapshot: ProjectAnalysisSnapshot | null;
  snapshotLoading: boolean;
  clonePrefill: ClonePrefill | null;
  onClearPrefill: () => void;
  onProjectMutated: (projectCode?: string) => void;
  onJumpToImport: () => void;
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

const STATUS_OPTIONS: Array<{ value: RunOverallStatus; label: string }> = [
  { value: "pending_test", label: "待测试" },
  { value: "passed", label: "通过" },
  { value: "partial", label: "部分达标" },
  { value: "failed", label: "未通过" },
  { value: "aborted", label: "中止" },
  { value: "completed", label: "已完成" },
];

const SEVERITY_OPTIONS: Array<{ value: "info" | "warning" | "blocker"; label: string }> = [
  { value: "info", label: "提示 (info)" },
  { value: "warning", label: "警告 (warning)" },
  { value: "blocker", label: "红线阻断 (blocker)" },
];

type KeyedRow<T> = { rowKey: string; data: T };

function formatRunStatusLabel(status: string): string {
  const found = STATUS_OPTIONS.find((opt) => opt.value === status);
  return found ? found.label : status;
}

function suggestNextRunCode(parentCode: string, existingCodes: string[]): string {
  const existing = new Set(existingCodes);
  const match = /^(.*?)(\d+)$/.exec(parentCode.trim());
  if (match) {
    const prefix = match[1];
    const width = match[2].length;
    let num = Number.parseInt(match[2], 10) + 1;
    while (num < 9999) {
      const cand = `${prefix}${String(num).padStart(width, "0")}`;
      if (!existing.has(cand)) return cand;
      num += 1;
    }
  }
  let suffix = 2;
  while (existing.has(`${parentCode}-v${suffix}`)) {
    suffix += 1;
  }
  return `${parentCode}-v${suffix}`;
}

function normalizeValueRole(
  raw: string | null | undefined,
): TestResultInput["value_role"] {
  if (raw === "typical" || raw === "nominal" || raw === "min" || raw === "max") {
    return raw;
  }
  return undefined;
}

function mapPropertyToTestResult(prop: RunPropertySummary): TestResultInput {
  const result: TestResultInput = {
    property_name_std: prop.property_name_std,
    raw_value_str: prop.raw_value_str ?? prop.enum_value_std ?? "",
    raw_unit: prop.raw_unit ?? prop.si_unit ?? null,
    condition_state: (prop.condition_state as ConditionState) || "dry",
    test_standard_raw: prop.test_standard_raw ?? null,
  };
  const role = normalizeValueRole(prop.value_role);
  if (role !== undefined) result.value_role = role;
  if (prop.specimen_code !== undefined) result.specimen_code = prop.specimen_code;
  if (prop.condition_temp_c !== undefined) result.condition_temp_c = prop.condition_temp_c;
  if (prop.condition_humidity_pct !== undefined) {
    result.condition_humidity_pct = prop.condition_humidity_pct;
  }
  if (prop.condition_load_mpa !== undefined) result.condition_load_mpa = prop.condition_load_mpa;
  if (prop.condition_thickness_mm !== undefined) {
    result.condition_thickness_mm = prop.condition_thickness_mm;
  }
  if (prop.condition_frequency_hz !== undefined) {
    result.condition_frequency_hz = prop.condition_frequency_hz;
  }
  return result;
}

interface PatchTestResultRow {
  rowKey: string;
  isNew: boolean;
  dirty: boolean;
  data: TestResultInput;
}

function makePatchRowFromProp(prop: RunPropertySummary, idx: number): PatchTestResultRow {
  return {
    rowKey: `existing-${prop.prop_id || idx}`,
    isNew: false,
    dirty: false,
    data: mapPropertyToTestResult(prop),
  };
}

function mapRunToForm(run: RunSummary): {
  formulation: FormulationComponentInput[];
  processParams: ProcessParamInput[];
  testResults: TestResultInput[];
  outcomes: OutcomeNoteInput[];
} {
  return {
    formulation: run.formulation.map((f) => ({
      component_role: f.component_role || "matrix",
      material_name: f.material_name || "",
      amount_value: Number.isFinite(f.amount_value) ? f.amount_value : 0,
      amount_unit: f.amount_unit || "wt%",
      grade_ref: f.grade_ref ?? null,
      lot_no: f.lot_no ?? null,
      notes: f.notes ?? null,
    })),
    processParams: run.process_params.map((p) => ({
      stage: p.stage || "compounding",
      param_name_std: p.param_name_std || "",
      raw_value_str: p.raw_value_str || "",
      si_value: p.si_value ?? null,
      si_unit: p.si_unit ?? null,
    })),
    testResults: run.properties.map((prop) => mapPropertyToTestResult(prop)),
    outcomes: run.outcomes.map((o) => ({
      outcome_type: o.outcome_type || "observation",
      severity: o.severity || "info",
      failure_category: o.failure_category ?? null,
      summary_text: o.summary_text || "",
    })),
  };
}

function applyDoeOverlay(
  baseFormulation: FormulationComponentInput[],
  baseProcess: ProcessParamInput[],
  prefill: ClonePrefill,
): { formulation: FormulationComponentInput[]; processParams: ProcessParamInput[] } {
  const cand = prefill.candidate;
  if (!cand) {
    return { formulation: baseFormulation, processParams: baseProcess };
  }

  const nextFormulation = baseFormulation.map((item) => ({ ...item }));
  for (const [matName, pct] of Object.entries(cand.formulation_wt_pct)) {
    const idx = nextFormulation.findIndex(
      (f) => f.material_name.trim().toLowerCase() === matName.trim().toLowerCase(),
    );
    if (idx >= 0) {
      nextFormulation[idx] = {
        ...nextFormulation[idx],
        amount_value: pct,
        amount_unit: "wt%",
      };
    } else {
      nextFormulation.push({
        component_role: "other",
        material_name: matName,
        amount_value: pct,
        amount_unit: "wt%",
      });
    }
  }

  const nextProcess = baseProcess.map((item) => ({ ...item }));
  for (const [paramKey, val] of Object.entries(cand.process_settings)) {
    const idx = nextProcess.findIndex(
      (p) => p.param_name_std.trim().toLowerCase() === paramKey.trim().toLowerCase(),
    );
    if (idx >= 0) {
      nextProcess[idx] = {
        ...nextProcess[idx],
        raw_value_str: String(val),
        si_value: val,
      };
    } else {
      nextProcess.push({
        stage: "other",
        param_name_std: paramKey,
        raw_value_str: String(val),
        si_value: val,
        si_unit: null,
      });
    }
  }

  return { formulation: nextFormulation, processParams: nextProcess };
}

export const CloneRunTab: React.FC<CloneRunTabProps> = ({
  projects,
  selectedProjectCode,
  onSelectProject,
  snapshot,
  snapshotLoading,
  clonePrefill,
  onClearPrefill,
  onProjectMutated,
  onJumpToImport,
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

  const rowKeySeqRef = useRef(0);
  const nextRowKey = (prefix: string) => {
    rowKeySeqRef.current += 1;
    return `${prefix}-${rowKeySeqRef.current}`;
  };
  const wrapKeyed = <T,>(prefix: string, items: T[]): Array<KeyedRow<T>> =>
    items.map((data) => ({ rowKey: nextRowKey(prefix), data }));

  const readonlyBanner = !authMeLoading && !canWrite ? (
    <div className="callout callout-warn" role="status">
      <div className="callout-title">
        <IconAlert size={14} />
        <span>当前账号为只读权限（reader），已禁用批次克隆与实测结果回填写入。</span>
      </div>
    </div>
  ) : null;

  const isFrozenV1 =
    catalogOverview != null &&
    (catalogOverview.db_name?.toLowerCase() === "polymer_kb" ||
      catalogOverview.profile?.toLowerCase() === "v1");

  const frozenBanner = isFrozenV1 ? (
    <div className="frozen-v1-banner" role="status">
      <IconAlert size={15} />
      <span>
        当前连接为冻结基准库 <strong>polymer_kb (v1)</strong>，在线 PDF 入库、批次克隆/湿实验回填与周报导入写操作默认会被服务端护栏拦截（HTTP 409）。请以活库（如 <code className="mono">polymer_kb_stress100</code>）启动网关后再执行写入。
      </span>
    </div>
  ) : null;

  const effectivePropVocab = useMemo(() => {
    const byName = new Map(EXTENDED_PROPERTY_VOCABULARY.map((item) => [item.property_name_std, item]));
    for (const item of propertyVocabulary) {
      byName.set(item.property_name_std, item);
    }
    return Array.from(byName.values());
  }, [propertyVocabulary]);

  const [panelMode, setPanelMode] = useState<"clone" | "patch">("clone");

  const runs = useMemo(
    () => (snapshot && (!selectedProjectCode || snapshot.project_code === selectedProjectCode) ? snapshot.runs : []),
    [snapshot, selectedProjectCode],
  );
  const sortedRunsForPatch = useMemo(() => {
    return [...runs].sort((a, b) => {
      const aPending = a.overall_status === "pending_test" ? 0 : 1;
      const bPending = b.overall_status === "pending_test" ? 0 : 1;
      if (aPending !== bPending) return aPending - bPending;
      return a.run_code.localeCompare(b.run_code);
    });
  }, [runs]);

  const [parentRunCode, setParentRunCode] = useState<string>("");
  const [newRunCode, setNewRunCode] = useState<string>("");
  const [runDate, setRunDate] = useState<string>(() => new Date().toISOString().slice(0, 10));
  const [operator, setOperator] = useState<string>("");
  const [overallStatus, setOverallStatus] = useState<RunOverallStatus>("pending_test");
  const [hypothesisText, setHypothesisText] = useState<string>("");
  const [syncAfterWrite, setSyncAfterWrite] = useState<boolean>(false);

  const [formulationRows, setFormulationRows] = useState<Array<KeyedRow<FormulationComponentInput>>>([]);
  const [processParamRows, setProcessParamRows] = useState<Array<KeyedRow<ProcessParamInput>>>([]);
  const [testResultRows, setTestResultRows] = useState<Array<KeyedRow<TestResultInput>>>([]);
  const [outcomeRows, setOutcomeRows] = useState<Array<KeyedRow<OutcomeNoteInput>>>([]);

  const formulation = useMemo(() => formulationRows.map((r) => r.data), [formulationRows]);
  const processParams = useMemo(() => processParamRows.map((r) => r.data), [processParamRows]);
  const testResults = useMemo(() => testResultRows.map((r) => r.data), [testResultRows]);
  const outcomes = useMemo(() => outcomeRows.map((r) => r.data), [outcomeRows]);

  const setFormulation = (items: FormulationComponentInput[]) =>
    setFormulationRows(wrapKeyed("form", items));
  const setProcessParams = (items: ProcessParamInput[]) =>
    setProcessParamRows(wrapKeyed("proc", items));
  const setTestResults = (items: TestResultInput[]) =>
    setTestResultRows(wrapKeyed("tr", items));
  const setOutcomes = (items: OutcomeNoteInput[]) =>
    setOutcomeRows(wrapKeyed("out", items));

  const [submitting, setSubmitting] = useState(false);
  const [result, setResult] = useState<CloneRunResponse | null>(null);
  const [error, setError] = useState<StructuredError | null>(null);

  // PATCH mode (wet-lab in-place backfill) state
  const [patchRunCode, setPatchRunCode] = useState<string>("");
  const [patchStatus, setPatchStatus] = useState<RunOverallStatus>("passed");
  const [patchSummaryNotes, setPatchSummaryNotes] = useState<string>("");
  const [patchReplaceResults, setPatchReplaceResults] = useState<boolean>(false);
  const [patchSync, setPatchSync] = useState<boolean>(false);
  const [patchTestResults, setPatchTestResults] = useState<PatchTestResultRow[]>([]);
  const [patchInitialExistingKeys, setPatchInitialExistingKeys] = useState<string[]>([]);
  const [confirmReplaceOpen, setConfirmReplaceOpen] = useState<boolean>(false);
  const [patchOutcomes, setPatchOutcomes] = useState<Array<KeyedRow<OutcomeNoteInput>>>([]);
  const [patchSubmitting, setPatchSubmitting] = useState<boolean>(false);
  const [patchResult, setPatchResult] = useState<PatchRunResultsResponse | null>(null);
  const [patchError, setPatchError] = useState<StructuredError | null>(null);

  const loadedPatchKeyRef = useRef<string>("");
  const cloneAbortRef = useRef<AbortController | null>(null);
  const cloneEpochRef = useRef(0);
  const patchAbortRef = useRef<AbortController | null>(null);
  const patchEpochRef = useRef(0);

  const abortInFlight = () => {
    cloneEpochRef.current += 1;
    cloneAbortRef.current?.abort();
    cloneAbortRef.current = null;
    patchEpochRef.current += 1;
    patchAbortRef.current?.abort();
    patchAbortRef.current = null;
  };

  useEffect(() => {
    return () => {
      abortInFlight();
    };
  }, []);

  // Reset form state synchronously when scope or credentials change
  useEffect(() => {
    abortInFlight();
    loadedPatchKeyRef.current = "";
    setSubmitting(false);
    setPatchSubmitting(false);
    setParentRunCode("");
    setNewRunCode("");
    setFormulation([]);
    setProcessParams([]);
    setTestResults([]);
    setOutcomes([]);
    setHypothesisText("");
    setOperator("");
    setResult(null);
    setError(null);
    setPatchRunCode("");
    setPatchSummaryNotes("");
    setPatchReplaceResults(false);
    setPatchTestResults([]);
    setPatchInitialExistingKeys([]);
    setConfirmReplaceOpen(false);
    setPatchOutcomes([]);
    setPatchResult(null);
    setPatchError(null);
  }, [scope, credVersion]);

  useEffect(() => {
    if (clonePrefill?.candidate) {
      setPanelMode("clone");
    }
  }, [clonePrefill]);

  // Populate PATCH target run keyed by `${selectedProjectCode}::${runCode}`
  // so switching across projects with identical run_codes (e.g. both having R01)
  // always resets every PATCH field including patchReplaceResults.
  useEffect(() => {
    if (!selectedProjectCode || sortedRunsForPatch.length === 0) {
      if (loadedPatchKeyRef.current !== "") {
        patchEpochRef.current += 1;
        patchAbortRef.current?.abort();
        patchAbortRef.current = null;
        loadedPatchKeyRef.current = "";
        setPatchSubmitting(false);
        setPatchRunCode("");
        setPatchTestResults([]);
        setPatchInitialExistingKeys([]);
        setConfirmReplaceOpen(false);
        setPatchOutcomes([]);
        setPatchSummaryNotes("");
        setPatchReplaceResults(false);
        setPatchResult(null);
        setPatchError(null);
      }
      return;
    }

    const sameProjectRun =
      loadedPatchKeyRef.current.startsWith(`${selectedProjectCode}::`)
        ? sortedRunsForPatch.find((r) => r.run_code === patchRunCode)
        : undefined;
    const chosen = sameProjectRun ?? sortedRunsForPatch[0];
    const nextKey = `${selectedProjectCode}::${chosen.run_code}`;

    if (nextKey !== loadedPatchKeyRef.current) {
      patchEpochRef.current += 1;
      patchAbortRef.current?.abort();
      patchAbortRef.current = null;
      loadedPatchKeyRef.current = nextKey;
      setPatchSubmitting(false);
      setPatchRunCode(chosen.run_code);
      const validStatuses: RunOverallStatus[] = [
        "pending_test",
        "passed",
        "partial",
        "failed",
        "aborted",
        "completed",
      ];
      const nextSt = validStatuses.includes(chosen.overall_status as RunOverallStatus)
        ? (chosen.overall_status as RunOverallStatus)
        : "completed";
      setPatchStatus(nextSt === "pending_test" ? "passed" : nextSt);
      const initialRows = chosen.properties.map((prop, idx) => makePatchRowFromProp(prop, idx));
      setPatchTestResults(initialRows);
      setPatchInitialExistingKeys(initialRows.map((r) => r.rowKey));
      setConfirmReplaceOpen(false);
      setPatchOutcomes([]);
      setPatchSummaryNotes("");
      setPatchReplaceResults(false);
      setPatchResult(null);
      setPatchError(null);
    }
  }, [selectedProjectCode, sortedRunsForPatch, patchRunCode]);

  // Sync parentRunCode & populate rows when snapshot or clonePrefill updates
  useEffect(() => {
    if (runs.length === 0) {
      setParentRunCode("");
      setNewRunCode("");
      setFormulation([]);
      setProcessParams([]);
      setTestResults([]);
      setOutcomes([]);
      setHypothesisText("");
      setOperator("");
      setResult(null);
      setError(null);
      return;
    }
    const desiredParent =
      (clonePrefill?.parentRunCode &&
        runs.some((r) => r.run_code === clonePrefill.parentRunCode) &&
        clonePrefill.parentRunCode) ||
      (snapshot?.joint_best_run_code &&
        runs.some((r) => r.run_code === snapshot.joint_best_run_code) &&
        snapshot.joint_best_run_code) ||
      runs[0].run_code;

    setParentRunCode(desiredParent);
    const parentRun = runs.find((r) => r.run_code === desiredParent) ?? runs[0];
    const mapped = mapRunToForm(parentRun);
    const existingCodes = runs.map((r) => r.run_code);

    if (clonePrefill?.candidate) {
      const overlaid = applyDoeOverlay(mapped.formulation, mapped.processParams, clonePrefill);
      setFormulation(overlaid.formulation);
      setProcessParams(overlaid.processParams);
      setTestResults([]);
      setOutcomes([]);
      setNewRunCode(suggestNextRunCode(parentRun.run_code, existingCodes));
      setHypothesisText(
        `[DoE ${clonePrefill.candidate.candidate_code}] ${clonePrefill.candidate.rationale}`,
      );
      setOverallStatus("pending_test");
    } else {
      setFormulation(mapped.formulation);
      setProcessParams(mapped.processParams);
      setTestResults(mapped.testResults);
      setOutcomes(mapped.outcomes);
      setNewRunCode(suggestNextRunCode(parentRun.run_code, existingCodes));
      setHypothesisText(parentRun.hypothesis_text ?? "");
      setOperator(parentRun.operator ?? "");
    }
    setResult(null);
    setError(null);
  }, [snapshot, clonePrefill, runs]);

  const handlePatchRunSelect = (nextCode: string) => {
    patchEpochRef.current += 1;
    patchAbortRef.current?.abort();
    patchAbortRef.current = null;
    setPatchSubmitting(false);
    setPatchRunCode(nextCode);
    const chosen = sortedRunsForPatch.find((r) => r.run_code === nextCode);
    if (!chosen) {
      loadedPatchKeyRef.current = "";
      return;
    }
    loadedPatchKeyRef.current = `${selectedProjectCode}::${chosen.run_code}`;
    const validStatuses: RunOverallStatus[] = [
      "pending_test",
      "passed",
      "partial",
      "failed",
      "aborted",
      "completed",
    ];
    const nextSt = validStatuses.includes(chosen.overall_status as RunOverallStatus)
      ? (chosen.overall_status as RunOverallStatus)
      : "completed";
    setPatchStatus(nextSt === "pending_test" ? "passed" : nextSt);
    const initialRows = chosen.properties.map((prop, idx) => makePatchRowFromProp(prop, idx));
    setPatchTestResults(initialRows);
    setPatchInitialExistingKeys(initialRows.map((r) => r.rowKey));
    setConfirmReplaceOpen(false);
    setPatchOutcomes([]);
    setPatchSummaryNotes("");
    setPatchReplaceResults(false);
    setPatchResult(null);
    setPatchError(null);
  };

  const removedPatchRowsCount = useMemo(() => {
    if (patchInitialExistingKeys.length === 0) return 0;
    const currentKeys = new Set(patchTestResults.map((r) => r.rowKey));
    return patchInitialExistingKeys.filter((k) => !currentKeys.has(k)).length;
  }, [patchInitialExistingKeys, patchTestResults]);

  const effectivePatchSubmitRows = useMemo(() => {
    const rowsToSubmit = patchReplaceResults
      ? patchTestResults
      : patchTestResults.filter((row) => row.isNew || row.dirty);
    return rowsToSubmit.filter(
      (row) => row.data.property_name_std.trim() !== "" && row.data.raw_value_str.trim() !== "",
    );
  }, [patchReplaceResults, patchTestResults]);

  const effectivePatchSubmitResults = useMemo(
    () => effectivePatchSubmitRows.map((row) => row.data),
    [effectivePatchSubmitRows],
  );

  // Under replace_test_results=true, clearing an existing row's value causes it to be filtered
  // out of submittedRows and permanently deleted on the server — include those in the count.
  const deletedPatchExistingCount = useMemo(() => {
    if (patchInitialExistingKeys.length === 0) return 0;
    if (!patchReplaceResults) return removedPatchRowsCount;
    const submittedKeySet = new Set(effectivePatchSubmitRows.map((r) => r.rowKey));
    return patchInitialExistingKeys.filter((k) => !submittedKeySet.has(k)).length;
  }, [patchInitialExistingKeys, patchReplaceResults, removedPatchRowsCount, effectivePatchSubmitRows]);

  const dirtyPatchCount = useMemo(
    () => patchTestResults.filter((row) => row.isNew || row.dirty).length,
    [patchTestResults],
  );

  const runPatchAction = async (dryRun: boolean, confirmedReplace = false) => {
    if (!selectedProjectCode || !patchRunCode || patchSubmitting) return;
    if (!dryRun && !canWrite) return;
    const rowsToSubmit = patchReplaceResults
      ? patchTestResults
      : patchTestResults.filter((row) => row.isNew || row.dirty);
    const submittedRows = rowsToSubmit.filter(
      (row) => row.data.property_name_std.trim() !== "" && row.data.raw_value_str.trim() !== "",
    );
    const submittedKeySet = new Set(submittedRows.map((row) => row.rowKey));
    const cleanResults = submittedRows
      .map((row) => row.data)
      .map((t) => ({
        ...t,
        property_name_std: t.property_name_std.trim(),
        raw_value_str: t.raw_value_str.trim(),
        raw_unit: t.raw_unit?.trim() || null,
        condition_state: t.condition_state || "dry",
      }));

    const willDeleteExistingCount = patchInitialExistingKeys.filter(
      (k) => !submittedKeySet.has(k),
    ).length;

    if (
      !dryRun &&
      patchReplaceResults &&
      (cleanResults.length === 0 || willDeleteExistingCount > 0) &&
      !confirmedReplace
    ) {
      setConfirmReplaceOpen(true);
      return;
    }
    setConfirmReplaceOpen(false);

    const cleanOutcomes = patchOutcomes
      .map((row) => row.data)
      .filter((o) => o.summary_text.trim() !== "")
      .map((o) => ({
        ...o,
        outcome_type: o.outcome_type || "observation",
        severity: o.severity || "info",
        summary_text: o.summary_text.trim(),
      }));

    const payload: PatchRunResultsRequest = {
      overall_status: patchStatus,
      summary_notes: patchSummaryNotes.trim() || null,
      test_results: cleanResults,
      replace_test_results: patchReplaceResults,
      outcomes: cleanOutcomes,
      dry_run: dryRun,
      sync: !dryRun && patchSync,
      enqueue_outbox: true,
      allow_v1_write: false,
    };

    patchAbortRef.current?.abort();
    const ctrl = new AbortController();
    patchAbortRef.current = ctrl;
    const epoch = ++patchEpochRef.current;

    setPatchSubmitting(true);
    setPatchError(null);
    try {
      const res = await apiClient.patchRunResults(
        selectedProjectCode,
        patchRunCode,
        payload,
        ctrl.signal,
      );
      if (epoch !== patchEpochRef.current || ctrl.signal.aborted) return;
      setPatchResult(res.data);
      if (!dryRun && res.data.valid) {
        setPatchTestResults((prev) =>
          prev.map((row) =>
            submittedKeySet.has(row.rowKey) ? { ...row, isNew: false, dirty: false } : row,
          ),
        );
        setPatchInitialExistingKeys((prev) => {
          if (patchReplaceResults) {
            return Array.from(submittedKeySet);
          }
          const merged = new Set(prev);
          for (const key of submittedKeySet) merged.add(key);
          return Array.from(merged);
        });
        onProjectMutated(selectedProjectCode);
      }
    } catch (err) {
      if (epoch !== patchEpochRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      if (err instanceof ApiClientError) {
        setPatchError(err.structured);
      } else {
        setPatchError({
          kind: "network",
          step: dryRun ? "回填预检失败" : "实测回填失败",
          reason: "无法连接网关提交湿实验结果 PATCH 请求",
          impact: "页面内录入的实测数据已保留",
          nextStep: "请检查服务状态后重试。",
          retryable: true,
        });
      }
    } finally {
      if (epoch === patchEpochRef.current && !ctrl.signal.aborted) {
        setPatchSubmitting(false);
      }
    }
  };

  const handleParentChange = (nextParentCode: string) => {
    setParentRunCode(nextParentCode);
    const found = runs.find((r) => r.run_code === nextParentCode);
    if (!found) return;
    const mapped = mapRunToForm(found);
    setFormulation(mapped.formulation);
    setProcessParams(mapped.processParams);
    setTestResults(mapped.testResults);
    setOutcomes(mapped.outcomes);
    setNewRunCode(suggestNextRunCode(found.run_code, runs.map((r) => r.run_code)));
    setHypothesisText(found.hypothesis_text ?? "");
    setOperator(found.operator ?? "");
    if (clonePrefill) onClearPrefill();
    setResult(null);
    setError(null);
  };

  // Real-time wt% conservation calculation
  const wtConservation = useMemo(() => {
    const wtRows = formulation.filter((row) => {
      const unit = (row.amount_unit ?? "wt%").trim().toLowerCase();
      return unit === "wt%" || unit === "%";
    });
    if (wtRows.length === 0) {
      return { hasWt: false, sum: 0, conserved: true };
    }
    const sum = wtRows.reduce(
      (acc, row) => acc + (Number.isFinite(row.amount_value) ? row.amount_value : 0),
      0,
    );
    const conserved = Math.abs(sum - 100) <= 0.5;
    return { hasWt: true, sum, conserved };
  }, [formulation]);

  const runCloneAction = async (dryRun: boolean) => {
    if (!selectedProjectCode || !parentRunCode || submitting) return;
    const cleanNewCode = newRunCode.trim();
    if (!cleanNewCode) {
      setError({
        kind: "validation",
        step: "克隆未发起",
        reason: "新批次编号 (new_run_code) 不能为空",
        impact: "当前表单内容已保留",
        nextStep: "请填写新的实验批次编号后重试。",
        retryable: false,
      });
      return;
    }

    const payload: CloneRunRequest = {
      parent_run_code: parentRunCode,
      new_run_code: cleanNewCode,
      run_date: runDate.trim() || null,
      operator: operator.trim() || null,
      hypothesis_text: hypothesisText.trim() || null,
      overall_status: overallStatus,
      formulation: formulation
        .filter((f) => f.material_name.trim() !== "")
        .map((f) => ({
          ...f,
          component_role: f.component_role.trim() || "other",
          material_name: f.material_name.trim(),
          amount_unit: (f.amount_unit || "wt%").trim(),
        })),
      process_params: processParams
        .filter((p) => p.param_name_std.trim() !== "")
        .map((p) => ({
          ...p,
          stage: p.stage.trim() || "other",
          param_name_std: p.param_name_std.trim(),
          raw_value_str: p.raw_value_str.trim(),
        })),
      test_results: testResults.filter(
        (t) => t.property_name_std.trim() !== "" && t.raw_value_str.trim() !== "",
      ),
      outcomes: outcomes.filter((o) => o.summary_text.trim() !== ""),
      dry_run: dryRun,
      sync: !dryRun && syncAfterWrite,
    };

    cloneAbortRef.current?.abort();
    const ctrl = new AbortController();
    cloneAbortRef.current = ctrl;
    const epoch = ++cloneEpochRef.current;

    setSubmitting(true);
    setError(null);
    try {
      const res = await apiClient.postCloneRun(selectedProjectCode, payload, ctrl.signal);
      if (epoch !== cloneEpochRef.current || ctrl.signal.aborted) return;
      setResult(res.data);
      if (!dryRun && res.data.valid) {
        onProjectMutated(selectedProjectCode);
      }
    } catch (err) {
      if (epoch !== cloneEpochRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      if (err instanceof ApiClientError) {
        setError(err.structured);
      } else {
        setError({
          kind: "network",
          step: dryRun ? "预检 Diff 失败" : "批次写入失败",
          reason: "无法连接网关完成批次克隆请求",
          impact: "表单数据已保留，未确认写入状态",
          nextStep: "请检查服务就绪状态后重试。",
          retryable: true,
        });
      }
    } finally {
      if (epoch === cloneEpochRef.current && !ctrl.signal.aborted) {
        setSubmitting(false);
      }
    }
  };

  if (projects.length === 0) {
    return (
      <div className="wb-stack">
        {readonlyBanner}
        {frozenBanner}
        <section className="surface-panel">
          <div className="empty-state" role="status">
            <div className="empty-state-title">暂无可克隆的实验课题</div>
            <div className="empty-state-desc">
              请先在「周报与表格导入」标签页导入课题实验记录后再执行批次克隆微调。
            </div>
            <button type="button" className="btn btn-primary btn-sm" onClick={onJumpToImport}>
              前往周报与表格导入 →
            </button>
          </div>
        </section>
      </div>
    );
  }

  return (
    <div className="wb-stack">
      {readonlyBanner}
      {frozenBanner}
      <section className="surface-panel" aria-label={panelMode === "clone" ? "批次克隆微调表单" : "湿实验实测结果回填"}>
        <div className="section-head">
          <div className="section-title">
            <span className={`dot ${panelMode === "clone" ? "dot-ok" : "dot-hybrid"}`} aria-hidden="true" />
            <span>
              {panelMode === "clone"
                ? "从已有批次克隆微调 (Clone Run)"
                : "湿实验实测结果回填 (PATCH)"}
            </span>
            <span className="section-note mono">
              {panelMode === "clone"
                ? `POST /api/v1/projects/${selectedProjectCode || "{project}"}/runs/clone`
                : `PATCH /api/v1/projects/${selectedProjectCode || "{project}"}/runs/${patchRunCode || "{run}"}`}
            </span>
          </div>
          <div className="filter-pill-group" role="tablist" aria-label="批次操作模式">
            <button
              type="button"
              role="tab"
              aria-selected={panelMode === "clone"}
              className={`filter-pill${panelMode === "clone" ? " is-active" : ""}`}
              onClick={() => setPanelMode("clone")}
            >
              克隆新批次
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={panelMode === "patch"}
              className={`filter-pill${panelMode === "patch" ? " is-active" : ""}`}
              onClick={() => setPanelMode("patch")}
            >
              实测结果回填 (PATCH)
            </button>
          </div>
        </div>

        {panelMode === "patch" ? (
          <div>
            <div className="form-grid-top">
              <div className="form-inline-field" style={{ flex: "1 1 220px" }}>
                <label htmlFor="patch-project-select">实验课题</label>
                <select
                  id="patch-project-select"
                  className="select"
                  value={selectedProjectCode}
                  onChange={(e) => onSelectProject(e.target.value)}
                >
                  {projects.map((p) => (
                    <option key={p.project_code} value={p.project_code}>
                      {p.project_code} · {p.title}
                    </option>
                  ))}
                </select>
              </div>

              <div className="form-inline-field" style={{ flex: "1 1 220px" }}>
                <label htmlFor="patch-run-select">目标实验批次（pending_test 置顶）</label>
                <select
                  id="patch-run-select"
                  className="select mono"
                  disabled={snapshotLoading || sortedRunsForPatch.length === 0}
                  value={patchRunCode}
                  onChange={(e) => handlePatchRunSelect(e.target.value)}
                >
                  {sortedRunsForPatch.length === 0 ? (
                    <option value="">{snapshotLoading ? "加载批次中…" : "暂无可回填批次"}</option>
                  ) : (
                    sortedRunsForPatch.map((r) => (
                      <option key={r.run_id} value={r.run_code}>
                        {r.overall_status === "pending_test"
                          ? `[待测试] ${r.run_code}`
                          : `${r.run_code} (${formatRunStatusLabel(r.overall_status)})`}
                      </option>
                    ))
                  )}
                </select>
              </div>

              <div className="form-inline-field">
                <label htmlFor="patch-status-select">更新批次状态</label>
                <select
                  id="patch-status-select"
                  className="select"
                  value={patchStatus}
                  onChange={(e) => setPatchStatus(e.target.value as RunOverallStatus)}
                >
                  {STATUS_OPTIONS.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </div>
            </div>

            <div className="form-inline-field" style={{ marginBottom: 14 }}>
              <label htmlFor="patch-summary-notes">回填说明与结论摘要 (summary_notes)</label>
              <input
                id="patch-summary-notes"
                className="input"
                placeholder="例如：本周完成 ISO 527 拉伸与 UL94 1.6mm 垂直燃烧实测…"
                value={patchSummaryNotes}
                onChange={(e) => setPatchSummaryNotes(e.target.value)}
              />
            </div>

            <div className="wb-editor-section">
              <div className="section-head" style={{ marginBottom: 8 }}>
                <div className="section-title">
                  <span>实测物性结果 (test_results · {effectivePropVocab.length} 项标准词表)</span>
                  <span className="pill pill-subtle mono">
                    {patchReplaceResults
                      ? `整体替换：${patchTestResults.length} 条`
                      : `待提交变更：${dirtyPatchCount} / ${patchTestResults.length} 条`}
                  </span>
                </div>
                <div style={{ display: "flex", gap: 10, alignItems: "center", flexWrap: "wrap" }}>
                  <label className="switch-inline" title="replace_test_results">
                    <input
                      type="checkbox"
                      checked={patchReplaceResults}
                      onChange={(e) => {
                        setPatchReplaceResults(e.target.checked);
                        if (!e.target.checked) setConfirmReplaceOpen(false);
                      }}
                    />
                    <span>整体替换已有测试结果</span>
                  </label>
                  <button
                    type="button"
                    className="btn btn-sm"
                    disabled={!canWrite}
                    title={!canWrite ? "只读角色 (reader) 无法修改实测草稿" : undefined}
                    onClick={() =>
                      setPatchTestResults((prev) => [
                        ...prev,
                        {
                          rowKey: `new-${Date.now()}-${Math.random().toString(36).slice(2, 6)}`,
                          isNew: true,
                          dirty: true,
                          data: {
                            property_name_std: "tensile_strength",
                            raw_value_str: "",
                            raw_unit: "MPa",
                            condition_state: "dry",
                          },
                        },
                      ])
                    }
                  >
                    <IconPlus size={12} />
                    <span>添加实测物性</span>
                  </button>
                </div>
              </div>

              {removedPatchRowsCount > 0 && !patchReplaceResults ? (
                <div className="frozen-v1-banner" role="alert" style={{ marginBottom: 10 }}>
                  <IconAlert size={15} />
                  <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 10, flex: 1 }}>
                    <span>
                      你已从列表中移除了 <strong>{removedPatchRowsCount}</strong> 条已有实测行。PATCH 默认采用增量合并模式，<strong>不会删除省略的行</strong>；如需真正删除，请勾选「整体替换已有测试结果 (replace_test_results)」。
                    </span>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => setPatchReplaceResults(true)}
                    >
                      一键勾选整体替换
                    </button>
                  </div>
                </div>
              ) : null}

              <div className="table-frame">
                <table>
                  <thead>
                    <tr>
                      <th>标准物性</th>
                      <th style={{ width: 140 }}>实测值</th>
                      <th style={{ width: 110 }}>单位</th>
                      <th style={{ width: 130 }}>测试状态</th>
                      <th style={{ width: 150 }}>测试标准（可选）</th>
                      <th className="num" style={{ width: 64 }}>
                        移除
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {patchTestResults.length === 0 ? (
                      <tr>
                        <td colSpan={6} className="section-note" style={{ textAlign: "center" }}>
                          暂无待回填的实测物性，点击「添加实测物性」新增。
                        </td>
                      </tr>
                    ) : (
                      patchTestResults.map((row, idx) => {
                        const tr = row.data;
                        return (
                        <tr key={row.rowKey}>
                          <td>
                            <select
                              className="select select-sm"
                              aria-label={`回填第 ${idx + 1} 行标准物性`}
                              value={tr.property_name_std}
                              onChange={(e) => {
                                const nextProp = e.target.value;
                                const spec = effectivePropVocab.find(
                                  (v) => v.property_name_std === nextProp,
                                );
                                const defaultUnit = spec && !spec.is_enum
                                  ? formatDisplayUnit(spec.si_unit) || spec.si_unit
                                  : "";
                                setPatchTestResults((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? {
                                          ...item,
                                          dirty: true,
                                          data: {
                                            ...item.data,
                                            property_name_std: nextProp,
                                            raw_unit: defaultUnit || null,
                                          },
                                        }
                                      : item,
                                  ),
                                );
                              }}
                            >
                              {effectivePropVocab.map((spec) => (
                                <option key={spec.property_name_std} value={spec.property_name_std}>
                                  {formatPropertyOptionLabel(spec)}
                                </option>
                              ))}
                              {!effectivePropVocab.some(
                                (v) => v.property_name_std === tr.property_name_std,
                              ) ? (
                                <option value={tr.property_name_std}>
                                  {formatPropertyLabel(tr.property_name_std)}
                                </option>
                              ) : null}
                            </select>
                          </td>
                          <td>
                            <input
                              className="input input-sm mono"
                              style={{ width: "100%" }}
                              aria-label={`回填第 ${idx + 1} 行实测值`}
                              placeholder="如 88.5 / V-0"
                              value={tr.raw_value_str}
                              onChange={(e) =>
                                setPatchTestResults((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? { ...item, dirty: true, data: { ...item.data, raw_value_str: e.target.value } }
                                      : item,
                                  ),
                                )
                              }
                            />
                          </td>
                          <td>
                            <input
                              className="input input-sm mono"
                              style={{ width: "100%" }}
                              aria-label={`回填第 ${idx + 1} 行单位`}
                              placeholder="MPa / %"
                              value={tr.raw_unit ?? ""}
                              onChange={(e) =>
                                setPatchTestResults((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? { ...item, dirty: true, data: { ...item.data, raw_unit: e.target.value || null } }
                                      : item,
                                  ),
                                )
                              }
                            />
                          </td>
                          <td>
                            <select
                              className="select select-sm"
                              aria-label={`回填第 ${idx + 1} 行测试状态`}
                              value={tr.condition_state ?? "dry"}
                              onChange={(e) =>
                                setPatchTestResults((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? {
                                          ...item,
                                          dirty: true,
                                          data: {
                                            ...item.data,
                                            condition_state: e.target.value as ConditionState,
                                          },
                                        }
                                      : item,
                                  ),
                                )
                              }
                            >
                              <option value="dry">干态</option>
                              <option value="conditioned">调湿态</option>
                              <option value="unspecified">未标注</option>
                            </select>
                          </td>
                          <td>
                            <input
                              className="input input-sm mono"
                              style={{ width: "100%" }}
                              aria-label={`回填第 ${idx + 1} 行测试标准`}
                              placeholder="ISO 527"
                              value={tr.test_standard_raw ?? ""}
                              onChange={(e) =>
                                setPatchTestResults((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? {
                                          ...item,
                                          dirty: true,
                                          data: { ...item.data, test_standard_raw: e.target.value || null },
                                        }
                                      : item,
                                  ),
                                )
                              }
                            />
                          </td>
                          <td className="num">
                            <button
                              type="button"
                              className="btn btn-sm btn-ghost"
                              disabled={!canWrite}
                              title={!canWrite ? "只读角色 (reader) 无法删除实测行" : undefined}
                              aria-label={`删除回填第 ${idx + 1} 行物性`}
                              onClick={() =>
                                setPatchTestResults((prev) => prev.filter((_, i) => i !== idx))
                              }
                            >
                              <IconX size={12} />
                            </button>
                          </td>
                        </tr>
                        );
                      })
                    )}
                  </tbody>
                </table>
              </div>
            </div>

            <div className="wb-editor-section" style={{ marginTop: 14 }}>
              <div className="section-head" style={{ marginBottom: 8 }}>
                <span className="section-micro">追加实验现象与结论 (outcomes)</span>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={!canWrite}
                  title={!canWrite ? "只读角色 (reader) 无法添加现象备注" : undefined}
                  onClick={() =>
                    setPatchOutcomes((prev) => [
                      ...prev,
                      {
                        rowKey: nextRowKey("pout"),
                        data: { outcome_type: "observation", severity: "info", summary_text: "" },
                      },
                    ])
                  }
                >
                  <IconPlus size={12} />
                  <span>添加现象备注</span>
                </button>
              </div>
              {patchOutcomes.map((row, idx) => {
                const o = row.data;
                return (
                <div key={row.rowKey} className="wb-inline-row">
                  <select
                    className="select select-sm"
                    aria-label={`回填第 ${idx + 1} 行结论级别`}
                    value={o.severity ?? "info"}
                    onChange={(e) =>
                      setPatchOutcomes((prev) =>
                        prev.map((item, i) =>
                          i === idx
                            ? {
                                ...item,
                                data: {
                                  ...item.data,
                                  severity: e.target.value as "info" | "warning" | "blocker",
                                },
                              }
                            : item,
                        ),
                      )
                    }
                  >
                    {SEVERITY_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                  <input
                    className="input input-sm"
                    style={{ flex: 1 }}
                    aria-label={`回填第 ${idx + 1} 行现象描述`}
                    placeholder="填写实验现象、失效模式或结论…"
                    value={o.summary_text}
                    onChange={(e) =>
                      setPatchOutcomes((prev) =>
                        prev.map((item, i) =>
                          i === idx
                            ? { ...item, data: { ...item.data, summary_text: e.target.value } }
                            : item,
                        ),
                      )
                    }
                  />
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    disabled={!canWrite}
                    aria-label={`删除回填第 ${idx + 1} 行现象`}
                    onClick={() => setPatchOutcomes((prev) => prev.filter((_, i) => i !== idx))}
                  >
                    <IconX size={12} />
                  </button>
                </div>
                );
              })}
            </div>

            <div className="wb-action-bar">
              <label className="switch-inline">
                <input
                  type="checkbox"
                  checked={patchSync}
                  onChange={(e) => setPatchSync(e.target.checked)}
                />
                <span>回填写入后同步向量库 (sync)</span>
              </label>
              <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                <button
                  type="button"
                  className="btn"
                  disabled={patchSubmitting || !patchRunCode}
                  onClick={() => void runPatchAction(true)}
                >
                  {patchSubmitting ? "预检中…" : "预检回填 (Dry-Run)"}
                </button>
                <button
                  type="button"
                  className="btn btn-primary"
                  disabled={!canWrite || patchSubmitting || !patchRunCode}
                  title={!canWrite ? "只读角色 (reader) 无法提交回填" : undefined}
                  onClick={() => void runPatchAction(false)}
                >
                  {patchSubmitting ? "提交中…" : "提交回填 (PATCH)"}
                </button>
              </div>
            </div>

            {confirmReplaceOpen &&
            patchReplaceResults &&
            (effectivePatchSubmitResults.length === 0 || deletedPatchExistingCount > 0) ? (
              <div
                className="callout callout-err"
                role="alertdialog"
                aria-label={
                  effectivePatchSubmitResults.length === 0
                    ? "确认清空全部实测结果"
                    : "确认替换并删除已有实测结果"
                }
                style={{ marginTop: 12 }}
              >
                <div className="callout-title">
                  <IconAlert size={14} />
                  <span>
                    {effectivePatchSubmitResults.length === 0
                      ? "确认清空该批次全部已有实测结果？"
                      : `确认整体替换并删除 ${deletedPatchExistingCount} 条已有实测结果？`}
                  </span>
                </div>
                <div className="callout-body">
                  <p style={{ margin: "6px 0 10px" }}>
                    {effectivePatchSubmitResults.length === 0 ? (
                      <>
                        你已启用 <code>replace_test_results=true</code>，且即将提交的有效实测行列表为空。继续提交将<strong>永久清空</strong>批次 <strong className="mono">{patchRunCode}</strong> 原有的全部实测物性数据（共 {deletedPatchExistingCount || patchInitialExistingKeys.length} 条）。
                      </>
                    ) : (
                      <>
                        你已启用 <code>replace_test_results=true</code>，相对基准快照共删减了 <strong>{deletedPatchExistingCount}</strong> 条已有实测行。继续提交将永久删除这 <strong>{deletedPatchExistingCount}</strong> 条记录并以当前列表整体替换批次 <strong className="mono">{patchRunCode}</strong>。
                      </>
                    )}
                  </p>
                  <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
                    <button
                      type="button"
                      className="btn btn-sm btn-danger"
                      disabled={patchSubmitting}
                      onClick={() => void runPatchAction(false, true)}
                    >
                      {effectivePatchSubmitResults.length === 0 ? "确认清空并保存" : "确认替换并保存"}
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm"
                      disabled={patchSubmitting}
                      onClick={() => setConfirmReplaceOpen(false)}
                    >
                      取消
                    </button>
                  </div>
                </div>
              </div>
            ) : null}

            {patchError ? (
              <div style={{ marginTop: 12 }}>
                <FourElementCallout
                  error={patchError}
                  retryLabel="重试预检"
                  onRetry={() => void runPatchAction(true)}
                  onOpenCredentials={openCredentialModal}
                />
              </div>
            ) : null}

            {patchResult ? (
              <div
                className={`callout ${patchResult.valid ? "callout-ok" : "callout-warn"}`}
                role="status"
                style={{ marginTop: 12 }}
              >
                <div className="callout-head">
                  <div className="callout-title">
                    {patchResult.valid ? <IconCheck size={14} /> : <IconAlert size={14} />}
                    <span>
                      {patchResult.dry_run ? "实测回填预检完成 (Dry-Run)" : "实测结果已原位回填"}：
                      <strong className="mono">{patchResult.run_code}</strong>
                    </span>
                    <span className={`pill ${patchResult.valid ? "pill-ok" : "pill-err"}`}>
                      {patchResult.valid ? "校验通过" : "存在校验错误"}
                    </span>
                  </div>
                </div>
                <div className="callout-body">
                  <div className="section-note mono">
                    更新物性: {patchResult.updated_properties} · 新增物性:{" "}
                    {patchResult.inserted_properties} · 新增现象:{" "}
                    {patchResult.inserted_outcomes} · Outbox: {patchResult.outbox_enqueued}
                  </div>
                  {patchResult.changed_fields.length > 0 ? (
                    <div className="cond-line" style={{ marginTop: 6 }}>
                      <span className="section-note">变更字段：</span>
                      {patchResult.changed_fields.map((f) => (
                        <span key={f} className="cond-tag mono">
                          {f}
                        </span>
                      ))}
                    </div>
                  ) : null}
                  {patchResult.errors.length > 0 ? (
                    <div className="warnings-strip" style={{ marginTop: 8 }}>
                      {patchResult.errors.map((msg, idx) => (
                        <div key={idx} className="warning-item">
                          <IconAlert size={14} />
                          <span>{msg}</span>
                        </div>
                      ))}
                    </div>
                  ) : null}
                  {patchResult.warnings.length > 0 ? (
                    <div className="section-note" style={{ marginTop: 6 }}>
                      提示：{patchResult.warnings.join("；")}
                    </div>
                  ) : null}
                </div>
              </div>
            ) : null}
          </div>
        ) : (
          <>

        {clonePrefill?.candidate ? (
          <div className="callout callout-accent" style={{ marginTop: 0, marginBottom: 14 }} role="status">
            <div className="callout-head">
              <div className="callout-title">
                <span className="dot dot-hybrid" aria-hidden="true" />
                <span>
                  已载入 DoE 候选方案 <strong className="mono">{clonePrefill.candidate.candidate_code}</strong>
                  （策略：{clonePrefill.candidate.strategy}，满意度{" "}
                  {(clonePrefill.candidate.desirability_score * 100).toFixed(1)}%）
                </span>
              </div>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={onClearPrefill}
                aria-label="清除 DoE 预填提示"
              >
                <IconX size={12} />
                <span>清除标记</span>
              </button>
            </div>
          </div>
        ) : null}

        {/* Project & Parent selector */}
        <div className="form-grid-top">
          <div className="form-inline-field" style={{ flex: "1 1 220px" }}>
            <label htmlFor="clone-project-select">实验课题</label>
            <select
              id="clone-project-select"
              className="select"
              value={selectedProjectCode}
              onChange={(e) => onSelectProject(e.target.value)}
            >
              {projects.map((p) => (
                <option key={p.project_code} value={p.project_code}>
                  {p.project_code} · {p.title}
                </option>
              ))}
            </select>
          </div>

          <div className="form-inline-field" style={{ flex: "1 1 200px" }}>
            <label htmlFor="clone-parent-select">基准父批次 (parent_run_code)</label>
            <select
              id="clone-parent-select"
              className="select mono"
              disabled={snapshotLoading || runs.length === 0}
              value={parentRunCode}
              onChange={(e) => handleParentChange(e.target.value)}
            >
              {runs.length === 0 ? (
                <option value="">{snapshotLoading ? "加载批次中…" : "该课题暂无父批次"}</option>
              ) : (
                runs.map((r) => (
                  <option key={r.run_id} value={r.run_code}>
                    {r.run_code} ({formatRunStatusLabel(r.overall_status)})
                  </option>
                ))
              )}
            </select>
          </div>

          <div className="form-inline-field" style={{ flex: "1 1 160px" }}>
            <label htmlFor="clone-new-code">新批次编号 (new_run_code)</label>
            <input
              id="clone-new-code"
              className="input mono"
              value={newRunCode}
              onChange={(e) => setNewRunCode(e.target.value)}
              placeholder="如 R05"
            />
          </div>

          <div className="form-inline-field">
            <label htmlFor="clone-run-date">实验日期</label>
            <input
              id="clone-run-date"
              type="date"
              className="input mono"
              value={runDate}
              onChange={(e) => setRunDate(e.target.value)}
            />
          </div>

          <div className="form-inline-field">
            <label htmlFor="clone-operator">实验员</label>
            <input
              id="clone-operator"
              className="input"
              placeholder="姓名 / 工号"
              value={operator}
              onChange={(e) => setOperator(e.target.value)}
            />
          </div>

          <div className="form-inline-field">
            <label htmlFor="clone-status">批次状态</label>
            <select
              id="clone-status"
              className="select"
              value={overallStatus}
              onChange={(e) => setOverallStatus(e.target.value as RunOverallStatus)}
            >
              {STATUS_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="form-inline-field" style={{ marginBottom: 16 }}>
          <label htmlFor="clone-hypothesis">实验假设与变更说明 (hypothesis_text)</label>
          <input
            id="clone-hypothesis"
            className="input"
            placeholder="说明本批次配方或工艺微调的科学假设…"
            value={hypothesisText}
            onChange={(e) => setHypothesisText(e.target.value)}
          />
        </div>

        {/* Formulation Editor + Real-time wt% conservation bar */}
        <div className="wb-editor-section">
          <div className="section-head" style={{ marginBottom: 10 }}>
            <div className="section-title">
              <span>配方组分表 (Formulation)</span>
              {wtConservation.hasWt ? (
                <span
                  className={`pill ${wtConservation.conserved ? "pill-ok" : "pill-err"}`}
                  role="status"
                  aria-live="polite"
                >
                  <span
                    className={`dot ${wtConservation.conserved ? "dot-ok" : "dot-err"}`}
                    aria-hidden="true"
                  />
                  <span>
                    {wtConservation.conserved
                      ? `配方质量分数守恒：${wtConservation.sum.toFixed(2)} wt% ✓`
                      : `当前 wt% 总和：${wtConservation.sum.toFixed(2)}%（偏离 100% ± 0.5%）`}
                  </span>
                </span>
              ) : null}
            </div>
            <button
              type="button"
              className="btn btn-sm"
              disabled={!canWrite}
              title={!canWrite ? "只读角色 (reader) 无法添加组分" : undefined}
              onClick={() =>
                setFormulationRows((prev) => [
                  ...prev,
                  {
                    rowKey: nextRowKey("form"),
                    data: {
                      component_role: prev.length === 0 ? "matrix" : "other",
                      material_name: "",
                      amount_value: 0,
                      amount_unit: "wt%",
                    },
                  },
                ])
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
                  <th>组分角色</th>
                  <th>原料名称</th>
                  <th style={{ width: 130 }}>用量数值</th>
                  <th style={{ width: 110 }}>单位</th>
                  <th className="num" style={{ width: 64 }}>
                    移除
                  </th>
                </tr>
              </thead>
              <tbody>
                {formulation.length === 0 ? (
                  <tr>
                    <td colSpan={5} className="section-note" style={{ textAlign: "center" }}>
                      暂无配方组分，点击右上角「添加组分」新增。
                    </td>
                  </tr>
                ) : (
                  formulationRows.map((entry, idx) => {
                    const row = entry.data;
                    return (
                    <tr key={entry.rowKey}>
                      <td>
                        <select
                          className="select select-sm"
                          aria-label={`第 ${idx + 1} 行组分角色`}
                          value={row.component_role}
                          onChange={(e) =>
                            setFormulationRows((prev) =>
                              prev.map((item, i) =>
                                i === idx
                                  ? { ...item, data: { ...item.data, component_role: e.target.value } }
                                  : item,
                              ),
                            )
                          }
                        >
                          {COMPONENT_ROLES.map((role) => (
                            <option key={role} value={role}>
                              {role}
                            </option>
                          ))}
                          {row.component_role &&
                          !(COMPONENT_ROLES as readonly string[]).includes(row.component_role) ? (
                            <option value={row.component_role}>{row.component_role}</option>
                          ) : null}
                        </select>
                      </td>
                      <td>
                        <input
                          className="input input-sm"
                          style={{ width: "100%" }}
                          aria-label={`第 ${idx + 1} 行原料名称`}
                          value={row.material_name}
                          onChange={(e) =>
                            setFormulationRows((prev) =>
                              prev.map((item, i) =>
                                i === idx
                                  ? { ...item, data: { ...item.data, material_name: e.target.value } }
                                  : item,
                              ),
                            )
                          }
                        />
                      </td>
                      <td>
                        <input
                          type="number"
                          step="any"
                          className="input input-sm mono"
                          style={{ width: "100%" }}
                          aria-label={`第 ${idx + 1} 行用量数值`}
                          value={Number.isFinite(row.amount_value) ? row.amount_value : ""}
                          onChange={(e) => {
                            const num = Number.parseFloat(e.target.value);
                            setFormulationRows((prev) =>
                              prev.map((item, i) =>
                                i === idx
                                  ? {
                                      ...item,
                                      data: {
                                        ...item.data,
                                        amount_value: Number.isFinite(num) ? num : 0,
                                      },
                                    }
                                  : item,
                              ),
                            );
                          }}
                        />
                      </td>
                      <td>
                        <input
                          className="input input-sm mono"
                          style={{ width: "100%" }}
                          aria-label={`第 ${idx + 1} 行用量单位`}
                          value={row.amount_unit ?? "wt%"}
                          onChange={(e) =>
                            setFormulationRows((prev) =>
                              prev.map((item, i) =>
                                i === idx
                                  ? { ...item, data: { ...item.data, amount_unit: e.target.value } }
                                  : item,
                              ),
                            )
                          }
                        />
                      </td>
                      <td className="num">
                        <button
                          type="button"
                          className="btn btn-sm btn-ghost"
                          disabled={!canWrite}
                          aria-label={`删除第 ${idx + 1} 行配方组分`}
                          onClick={() =>
                            setFormulationRows((prev) => prev.filter((_, i) => i !== idx))
                          }
                        >
                          <IconX size={12} />
                        </button>
                      </td>
                    </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Process Params Editor */}
        <div className="wb-editor-section" style={{ marginTop: 18 }}>
          <div className="section-head" style={{ marginBottom: 10 }}>
            <div className="section-title">
              <span>工艺参数表 (Process Params)</span>
            </div>
            <button
              type="button"
              className="btn btn-sm"
              disabled={!canWrite}
              title={!canWrite ? "只读角色 (reader) 无法添加工艺参数" : undefined}
              onClick={() =>
                setProcessParamRows((prev) => [
                  ...prev,
                  {
                    rowKey: nextRowKey("proc"),
                    data: {
                      stage: "compounding",
                      param_name_std: "",
                      raw_value_str: "",
                      si_value: null,
                      si_unit: "",
                    },
                  },
                ])
              }
            >
              <IconPlus size={12} />
              <span>添加工艺参数</span>
            </button>
          </div>
          <div className="table-frame">
            <table>
              <thead>
                <tr>
                  <th>工序阶段</th>
                  <th>标准参数名</th>
                  <th>原始值</th>
                  <th style={{ width: 120 }}>SI 数值</th>
                  <th style={{ width: 100 }}>SI 单位</th>
                  <th className="num" style={{ width: 64 }}>
                    移除
                  </th>
                </tr>
              </thead>
              <tbody>
                {processParams.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="section-note" style={{ textAlign: "center" }}>
                      暂无工艺参数，点击「添加工艺参数」新增。
                    </td>
                  </tr>
                ) : (
                  processParamRows.map((entry, idx) => {
                    const row = entry.data;
                    return (
                    <tr key={entry.rowKey}>
                      <td>
                        <select
                          className="select select-sm"
                          aria-label={`第 ${idx + 1} 行工序阶段`}
                          value={row.stage}
                          onChange={(e) =>
                            setProcessParamRows((prev) =>
                              prev.map((item, i) =>
                                i === idx
                                  ? { ...item, data: { ...item.data, stage: e.target.value } }
                                  : item,
                              ),
                            )
                          }
                        >
                          {PROCESS_STAGES.map((stage) => (
                            <option key={stage} value={stage}>
                              {stage}
                            </option>
                          ))}
                          {row.stage &&
                          !(PROCESS_STAGES as readonly string[]).includes(row.stage) ? (
                            <option value={row.stage}>{row.stage}</option>
                          ) : null}
                        </select>
                      </td>
                      <td>
                        <input
                          className="input input-sm mono"
                          aria-label={`第 ${idx + 1} 行工艺参数名`}
                          value={row.param_name_std}
                          onChange={(e) =>
                            setProcessParamRows((prev) =>
                              prev.map((item, i) =>
                                i === idx
                                  ? { ...item, data: { ...item.data, param_name_std: e.target.value } }
                                  : item,
                              ),
                            )
                          }
                        />
                      </td>
                      <td>
                        <input
                          className="input input-sm mono"
                          aria-label={`第 ${idx + 1} 行工艺原始值`}
                          value={row.raw_value_str}
                          onChange={(e) =>
                            setProcessParamRows((prev) =>
                              prev.map((item, i) =>
                                i === idx
                                  ? { ...item, data: { ...item.data, raw_value_str: e.target.value } }
                                  : item,
                              ),
                            )
                          }
                        />
                      </td>
                      <td>
                        <input
                          type="number"
                          step="any"
                          className="input input-sm mono"
                          style={{ width: "100%" }}
                          aria-label={`第 ${idx + 1} 行工艺 SI 数值`}
                          value={row.si_value ?? ""}
                          onChange={(e) => {
                            const raw = e.target.value.trim();
                            const num = raw ? Number.parseFloat(raw) : null;
                            setProcessParamRows((prev) =>
                              prev.map((item, i) =>
                                i === idx
                                  ? {
                                      ...item,
                                      data: {
                                        ...item.data,
                                        si_value: num !== null && Number.isFinite(num) ? num : null,
                                      },
                                    }
                                  : item,
                              ),
                            );
                          }}
                        />
                      </td>
                      <td>
                        <input
                          className="input input-sm mono"
                          style={{ width: "100%" }}
                          aria-label={`第 ${idx + 1} 行工艺 SI 单位`}
                          value={row.si_unit ?? ""}
                          onChange={(e) =>
                            setProcessParamRows((prev) =>
                              prev.map((item, i) =>
                                i === idx
                                  ? { ...item, data: { ...item.data, si_unit: e.target.value || null } }
                                  : item,
                              ),
                            )
                          }
                        />
                      </td>
                      <td className="num">
                        <button
                          type="button"
                          className="btn btn-sm btn-ghost"
                          disabled={!canWrite}
                          aria-label={`删除第 ${idx + 1} 行工艺参数`}
                          onClick={() =>
                            setProcessParamRows((prev) => prev.filter((_, i) => i !== idx))
                          }
                        >
                          <IconX size={12} />
                        </button>
                      </td>
                    </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Collapsible Test Results & Outcomes */}
        <details className="raw-echo-details" style={{ marginTop: 16 }}>
          <summary className="raw-echo-summary">
            可选：实测性能与实验结论记录（物性 {testResults.length} 条 · 结论 {outcomes.length} 条）
          </summary>
          <div className="raw-echo-body wb-stack">
            <div>
              <div className="section-head" style={{ marginBottom: 8 }}>
                <span className="section-micro">
                  实测物性结果 (test_results · {effectivePropVocab.length} 项标准词表)
                </span>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={!canWrite}
                  title={!canWrite ? "只读角色 (reader) 无法添加实测项" : undefined}
                  onClick={() =>
                    setTestResultRows((prev) => [
                      ...prev,
                      {
                        rowKey: nextRowKey("tr"),
                        data: {
                          property_name_std: "tensile_strength",
                          raw_value_str: "",
                          raw_unit: "MPa",
                          condition_state: "dry",
                        },
                      },
                    ])
                  }
                >
                  <IconPlus size={12} />
                  <span>添加实测项</span>
                </button>
              </div>
              {testResults.length === 0 ? (
                <div className="section-note" style={{ marginBottom: 8 }}>
                  暂无预填实测物性，点击「添加实测项」新增。
                </div>
              ) : (
                <div className="table-frame">
                  <table>
                    <thead>
                      <tr>
                        <th>标准物性</th>
                        <th style={{ width: 120 }}>实测值</th>
                        <th style={{ width: 96 }}>单位</th>
                        <th style={{ width: 118 }}>测试状态</th>
                        <th style={{ width: 130 }}>测试标准</th>
                        <th style={{ width: 82 }}>温度 °C</th>
                        <th style={{ width: 82 }}>厚度 mm</th>
                        <th style={{ width: 82 }}>频率 Hz</th>
                        <th style={{ width: 86 }}>载荷 MPa</th>
                        <th className="num" style={{ width: 52 }}>移除</th>
                      </tr>
                    </thead>
                    <tbody>
                      {testResultRows.map((entry, idx) => {
                        const tr = entry.data;
                        return (
                        <tr key={entry.rowKey}>
                          <td>
                            <select
                              className="select select-sm"
                              aria-label={`克隆第 ${idx + 1} 行标准物性`}
                              value={tr.property_name_std}
                              onChange={(e) => {
                                const nextProp = e.target.value;
                                const spec = effectivePropVocab.find(
                                  (v) => v.property_name_std === nextProp,
                                );
                                const defaultUnit =
                                  spec && !spec.is_enum
                                    ? formatDisplayUnit(spec.si_unit) || spec.si_unit
                                    : "";
                                setTestResultRows((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? {
                                          ...item,
                                          data: {
                                            ...item.data,
                                            property_name_std: nextProp,
                                            raw_unit: defaultUnit || null,
                                          },
                                        }
                                      : item,
                                  ),
                                );
                              }}
                            >
                              {effectivePropVocab.map((spec) => (
                                <option key={spec.property_name_std} value={spec.property_name_std}>
                                  {formatPropertyOptionLabel(spec)}
                                </option>
                              ))}
                              {!effectivePropVocab.some(
                                (v) => v.property_name_std === tr.property_name_std,
                              ) ? (
                                <option value={tr.property_name_std}>
                                  {formatPropertyLabel(tr.property_name_std)}
                                </option>
                              ) : null}
                            </select>
                          </td>
                          <td>
                            <input
                              className="input input-sm mono"
                              style={{ width: "100%" }}
                              aria-label={`克隆第 ${idx + 1} 行实测值`}
                              placeholder="实测值"
                              value={tr.raw_value_str}
                              onChange={(e) =>
                                setTestResultRows((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? { ...item, data: { ...item.data, raw_value_str: e.target.value } }
                                      : item,
                                  ),
                                )
                              }
                            />
                          </td>
                          <td>
                            <input
                              className="input input-sm mono"
                              style={{ width: "100%" }}
                              aria-label={`克隆第 ${idx + 1} 行单位`}
                              placeholder="单位"
                              value={tr.raw_unit ?? ""}
                              onChange={(e) =>
                                setTestResultRows((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? { ...item, data: { ...item.data, raw_unit: e.target.value || null } }
                                      : item,
                                  ),
                                )
                              }
                            />
                          </td>
                          <td>
                            <select
                              className="select select-sm"
                              aria-label={`克隆第 ${idx + 1} 行测试状态`}
                              value={tr.condition_state ?? "unspecified"}
                              onChange={(e) =>
                                setTestResultRows((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? {
                                          ...item,
                                          data: {
                                            ...item.data,
                                            condition_state: e.target.value as ConditionState,
                                          },
                                        }
                                      : item,
                                  ),
                                )
                              }
                            >
                              <option value="dry">干态</option>
                              <option value="conditioned">调湿态</option>
                              <option value="unspecified">未标注</option>
                            </select>
                          </td>
                          <td>
                            <input
                              className="input input-sm mono"
                              style={{ width: "100%" }}
                              aria-label={`克隆第 ${idx + 1} 行测试标准`}
                              placeholder="ISO 527"
                              value={tr.test_standard_raw ?? ""}
                              onChange={(e) =>
                                setTestResultRows((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? {
                                          ...item,
                                          data: {
                                            ...item.data,
                                            test_standard_raw: e.target.value || null,
                                          },
                                        }
                                      : item,
                                  ),
                                )
                              }
                            />
                          </td>
                          <td>
                            <input
                              type="number"
                              step="any"
                              className="input input-sm mono"
                              style={{ width: "100%" }}
                              aria-label={`克隆第 ${idx + 1} 行温度`}
                              placeholder="23"
                              value={tr.condition_temp_c ?? ""}
                              onChange={(e) => {
                                const raw = e.target.value.trim();
                                const num = raw ? Number.parseFloat(raw) : null;
                                setTestResultRows((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? {
                                          ...item,
                                          data: {
                                            ...item.data,
                                            condition_temp_c:
                                              num !== null && Number.isFinite(num) ? num : null,
                                          },
                                        }
                                      : item,
                                  ),
                                );
                              }}
                            />
                          </td>
                          <td>
                            <input
                              type="number"
                              step="any"
                              className="input input-sm mono"
                              style={{ width: "100%" }}
                              aria-label={`克隆第 ${idx + 1} 行厚度`}
                              placeholder="1.6"
                              value={tr.condition_thickness_mm ?? ""}
                              onChange={(e) => {
                                const raw = e.target.value.trim();
                                const num = raw ? Number.parseFloat(raw) : null;
                                setTestResultRows((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? {
                                          ...item,
                                          data: {
                                            ...item.data,
                                            condition_thickness_mm:
                                              num !== null && Number.isFinite(num) ? num : null,
                                          },
                                        }
                                      : item,
                                  ),
                                );
                              }}
                            />
                          </td>
                          <td>
                            <input
                              type="number"
                              step="any"
                              className="input input-sm mono"
                              style={{ width: "100%" }}
                              aria-label={`克隆第 ${idx + 1} 行频率`}
                              placeholder="1000"
                              value={tr.condition_frequency_hz ?? ""}
                              onChange={(e) => {
                                const raw = e.target.value.trim();
                                const num = raw ? Number.parseFloat(raw) : null;
                                setTestResultRows((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? {
                                          ...item,
                                          data: {
                                            ...item.data,
                                            condition_frequency_hz:
                                              num !== null && Number.isFinite(num) ? num : null,
                                          },
                                        }
                                      : item,
                                  ),
                                );
                              }}
                            />
                          </td>
                          <td>
                            <input
                              type="number"
                              step="any"
                              className="input input-sm mono"
                              style={{ width: "100%" }}
                              aria-label={`克隆第 ${idx + 1} 行载荷`}
                              placeholder="1.8"
                              value={tr.condition_load_mpa ?? ""}
                              onChange={(e) => {
                                const raw = e.target.value.trim();
                                const num = raw ? Number.parseFloat(raw) : null;
                                setTestResultRows((prev) =>
                                  prev.map((item, i) =>
                                    i === idx
                                      ? {
                                          ...item,
                                          data: {
                                            ...item.data,
                                            condition_load_mpa:
                                              num !== null && Number.isFinite(num) ? num : null,
                                          },
                                        }
                                      : item,
                                  ),
                                );
                              }}
                            />
                          </td>
                          <td className="num">
                            <button
                              type="button"
                              className="btn btn-sm btn-ghost"
                              disabled={!canWrite}
                              aria-label={`删除克隆第 ${idx + 1} 行物性`}
                              onClick={() =>
                                setTestResultRows((prev) => prev.filter((_, i) => i !== idx))
                              }
                            >
                              <IconX size={12} />
                            </button>
                          </td>
                        </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </div>

            <div>
              <div className="section-head" style={{ marginBottom: 8 }}>
                <span className="section-micro">实验现象与结论备注 (outcomes)</span>
                <button
                  type="button"
                  className="btn btn-sm"
                  disabled={!canWrite}
                  title={!canWrite ? "只读角色 (reader) 无法添加结论" : undefined}
                  onClick={() =>
                    setOutcomeRows((prev) => [
                      ...prev,
                      {
                        rowKey: nextRowKey("out"),
                        data: { outcome_type: "observation", severity: "info", summary_text: "" },
                      },
                    ])
                  }
                >
                  <IconPlus size={12} />
                  <span>添加结论</span>
                </button>
              </div>
              {outcomeRows.map((entry, idx) => {
                const o = entry.data;
                return (
                <div key={entry.rowKey} className="wb-inline-row">
                  <select
                    className="select select-sm"
                    value={o.severity ?? "info"}
                    onChange={(e) =>
                      setOutcomeRows((prev) =>
                        prev.map((item, i) =>
                          i === idx
                            ? {
                                ...item,
                                data: {
                                  ...item.data,
                                  severity: e.target.value as "info" | "warning" | "blocker",
                                },
                              }
                            : item,
                        ),
                      )
                    }
                  >
                    {SEVERITY_OPTIONS.map((opt) => (
                      <option key={opt.value} value={opt.value}>
                        {opt.label}
                      </option>
                    ))}
                  </select>
                  <input
                    className="input input-sm"
                    style={{ flex: 1 }}
                    placeholder="现象或失败原因描述…"
                    value={o.summary_text}
                    onChange={(e) =>
                      setOutcomeRows((prev) =>
                        prev.map((item, i) =>
                          i === idx
                            ? { ...item, data: { ...item.data, summary_text: e.target.value } }
                            : item,
                        ),
                      )
                    }
                  />
                  <button
                    type="button"
                    className="btn btn-sm btn-ghost"
                    disabled={!canWrite}
                    aria-label={`删除克隆第 ${idx + 1} 行结论`}
                    onClick={() => setOutcomeRows((prev) => prev.filter((_, i) => i !== idx))}
                  >
                    <IconX size={12} />
                  </button>
                </div>
                );
              })}
            </div>
          </div>
        </details>

        {/* Action Bar */}
        <div className="wb-action-bar">
          <label className="switch-inline">
            <input
              type="checkbox"
              checked={syncAfterWrite}
              onChange={(e) => setSyncAfterWrite(e.target.checked)}
            />
            <span>提交写入后立即触发向量同步 (sync)</span>
          </label>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap" }}>
            <button
              type="button"
              className="btn"
              disabled={submitting || !parentRunCode}
              onClick={() => void runCloneAction(true)}
            >
              {submitting ? "校验中…" : "预检 Diff (Dry-Run)"}
            </button>
            <button
              type="button"
              className="btn btn-primary"
              disabled={!canWrite || submitting || !parentRunCode}
              title={!canWrite ? "只读角色 (reader) 无法提交写入" : undefined}
              onClick={() => void runCloneAction(false)}
            >
              {submitting ? "写入中…" : "确认提交写入"}
            </button>
          </div>
        </div>

        {error ? (
          <FourElementCallout
            error={error}
            retryLabel="重试预检"
            onRetry={() => void runCloneAction(true)}
            onOpenCredentials={openCredentialModal}
          />
        ) : null}

        {result ? (
          <div
            className={`callout ${result.valid ? "callout-ok" : "callout-warn"}`}
            role="status"
          >
            <div className="callout-head">
              <div className="callout-title">
                {result.valid ? <IconCheck size={14} /> : <IconAlert size={14} />}
                <span>
                  {result.dry_run ? "预检 Diff 完成 (Dry-Run)" : "新批次已写入知识库"}：
                  <strong className="mono">{result.new_run_code}</strong>
                </span>
                <span className={`pill ${result.valid ? "pill-ok" : "pill-err"}`}>
                  {result.valid ? "校验通过" : "存在校验错误"}
                </span>
                {result.wt_sum !== null ? (
                  <span className="pill pill-subtle mono">wt% 总和: {result.wt_sum.toFixed(2)}%</span>
                ) : null}
              </div>
            </div>

            <div className="callout-body">
              {result.changed_variables.length > 0 ? (
                <div className="cond-line" style={{ marginBottom: 8 }}>
                  <span className="section-note">相对父批次变更变量：</span>
                  {result.changed_variables.map((v) => (
                    <span key={v} className="cond-tag mono">
                      {v}
                    </span>
                  ))}
                </div>
              ) : (
                <div className="section-note" style={{ marginBottom: 8 }}>
                  相对父批次未检测到变量差异。
                </div>
              )}

              {!result.dry_run ? (
                <div className="section-note mono">
                  写入统计：批次 {result.runs_imported} · 物性 {result.properties_imported} · 结论{" "}
                  {result.outcomes_imported} · Outbox 入队 {result.outbox_enqueued}
                </div>
              ) : null}

              {result.issues.length > 0 ? (
                <div className="warnings-strip" style={{ marginTop: 10 }}>
                  {result.issues.map((iss, idx) => (
                    <div key={idx} className="warning-item">
                      <IconAlert size={14} />
                      <span>
                        <strong className="mono">[{iss.severity}]</strong> {iss.field}: {iss.message}
                      </span>
                    </div>
                  ))}
                </div>
              ) : null}

              {result.warnings.length > 0 ? (
                <div className="section-note" style={{ marginTop: 8 }}>
                  提示：{result.warnings.join("；")}
                </div>
              ) : null}

              {result.sync_summary ? (
                <details className="raw-echo-details" style={{ marginTop: 8 }}>
                  <summary className="raw-echo-summary">查看向量同步摘要 (sync_summary)</summary>
                  <pre className="code-pre mono" style={{ marginTop: 6 }}>
                    {JSON.stringify(result.sync_summary, null, 2)}
                  </pre>
                </details>
              ) : null}
            </div>
          </div>
        ) : null}
          </>
        )}
      </section>
    </div>
  );
};
