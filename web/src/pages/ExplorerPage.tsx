import React, { useEffect, useMemo, useRef, useState } from "react";
import { useLocation, useSearchParams } from "react-router-dom";
import { ApiClientError, apiClient, makeRangeInvalidError } from "../api/client";
import type {
  Comparator,
  ConditionEcho,
  ConditionState,
  GatedPropertyFact,
  GatedQueryResult,
  MaterialEntityMatch,
  PropertyPredicate,
  RangeMatchPolicy,
  StructuredError,
  TrustLevelName,
  ValueRoleFilter,
} from "../api/types";
import { FourElementCallout } from "../components/FourElementCallout";
import { IconAlert, IconX } from "../components/Icons";
import { PropertyFactTable } from "../components/PropertyFactTable";
import { usePortal } from "../state/PortalContext";
import {
  analyzeMultiConditionDiffs,
  conditionsEqual,
  dedupeGatedFacts,
  formatConditionTagItems,
  formatMultiConditionWarning,
  makeConditionGroupKey,
  ownLookup,
  valueRoleBucket,
  type ConditionDimKey,
} from "../utils/conditions";
import {
  COMPARATORS,
  CONDITION_STATES,
  RANGE_MATCH_POLICIES,
  TRIGGER_REASON_LABELS,
  UL94_RATINGS,
  VALUE_ROLES,
  VALUE_ROLE_LABELS,
} from "../utils/constants";
import {
  EXTENDED_PROPERTY_CATEGORY_ORDER,
  formatDisplayUnit,
  formatMatchKind,
  formatPolymerFamilyLabel,
  formatPropertyLabel,
  formatPropertyOptionLabel,
} from "../utils/format";
import { downloadComparisonCsv, downloadComparisonXlsx } from "../utils/exportCompare";

interface PredicateDraft {
  id: string;
  property_name_std: string;
  comparator: Comparator;
  value_si: string;
  value_si_min: string;
  value_si_max: string;
  enum_value_std: string;
  detailsOpen: boolean;
  condition_state: "" | ConditionState;
  test_standard_family: string;
  condition_temp_c: string;
  condition_humidity_pct: string;
  condition_load_mpa: string;
  condition_thickness_mm: string;
  condition_frequency_hz: string;
  value_role: ValueRoleFilter;
  range_match_policy: RangeMatchPolicy;
  allow_approximate: boolean;
}

function makePredicateDraft(propertyName = "tensile_strength", initialValue = ""): PredicateDraft {
  return {
    id: `pred_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
    property_name_std: propertyName,
    comparator: "gte",
    value_si: initialValue,
    value_si_min: "",
    value_si_max: "",
    enum_value_std: "V-0",
    detailsOpen: false,
    condition_state: "",
    test_standard_family: "",
    condition_temp_c: "",
    condition_humidity_pct: "",
    condition_load_mpa: "",
    condition_thickness_mm: "",
    condition_frequency_hz: "",
    value_role: "typical_or_nominal",
    range_match_policy: "strict_guaranteed",
    allow_approximate: false,
  };
}

function parseOptionalNumber(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const num = Number(trimmed);
  return Number.isFinite(num) ? num : null;
}

type ResultViewMode = "unified" | "bucketed";
type ResultStateFilter = "all" | "dry" | "conditioned" | "unspecified";

interface ConditionBucket {
  key: string;
  propertyName: string;
  valueRole: string;
  conditions: ConditionEcho;
  facts: GatedPropertyFact[];
}

interface ExplorerLocationState {
  prefillGrade?: string;
  prefillFamily?: string;
}

export const ExplorerPage: React.FC = () => {
  const { scope, credVersion, polymerFamilies, propertyVocabulary, openEvidence, openCredentialModal } =
    usePortal();
  const location = useLocation();
  const [searchParams] = useSearchParams();

  // Top card: Entity Resolution
  const [resolveQuery, setResolveQuery] = useState("");
  const [resolveFamily, setResolveFamily] = useState("");
  const [resolveMfr, setResolveMfr] = useState("");
  const [resolveLoading, setResolveLoading] = useState(false);
  const [resolveSearched, setResolveSearched] = useState(false);
  const [resolveMatches, setResolveMatches] = useState<MaterialEntityMatch[]>([]);
  const [resolveError, setResolveError] = useState<StructuredError | null>(null);

  // Bottom card: Multi-property AND builder
  const [filterFamily, setFilterFamily] = useState("");
  const [filterMfr, setFilterMfr] = useState("");
  const [gradeInput, setGradeInput] = useState("");
  const [selectedGrades, setSelectedGrades] = useState<string[]>([]);
  const [allowCrossDoc, setAllowCrossDoc] = useState(false);
  const [minTrustLevel, setMinTrustLevel] = useState<"" | TrustLevelName>("");
  const [predicates, setPredicates] = useState<PredicateDraft[]>(() => [makePredicateDraft()]);
  const [prefillBanner, setPrefillBanner] = useState<string | null>(null);
  const [prefillQuickGrade, setPrefillQuickGrade] = useState<string | null>(null);

  const [rowErrors, setRowErrors] = useState<Record<string, string>>({});
  const [filterError, setFilterError] = useState<StructuredError | null>(null);
  const [filterLoading, setFilterLoading] = useState(false);
  const [filterResult, setFilterResult] = useState<GatedQueryResult | null>(null);
  const [resultViewMode, setResultViewMode] = useState<ResultViewMode>("unified");
  const [resultStateFilter, setResultStateFilter] = useState<ResultStateFilter>("all");

  const resolveAbortRef = useRef<AbortController | null>(null);
  const resolveSeqRef = useRef(0);
  const filterAbortRef = useRef<AbortController | null>(null);
  const filterSeqRef = useRef(0);
  const prevCredSigRef = useRef<string>(`${scope}|${credVersion}`);

  useEffect(() => {
    const nextSig = `${scope}|${credVersion}`;
    if (prevCredSigRef.current === nextSig) return;
    prevCredSigRef.current = nextSig;
    resolveAbortRef.current?.abort();
    resolveAbortRef.current = null;
    resolveSeqRef.current += 1;
    filterAbortRef.current?.abort();
    filterAbortRef.current = null;
    filterSeqRef.current += 1;
    setResolveLoading(false);
    setResolveSearched(false);
    setResolveMatches([]);
    setResolveError(null);
    setFilterLoading(false);
    setFilterResult(null);
    setFilterError(null);
    setResultStateFilter("all");
  }, [scope, credVersion]);

  useEffect(() => {
    return () => {
      resolveAbortRef.current?.abort();
      filterAbortRef.current?.abort();
    };
  }, []);

  const vocabMap = useMemo(() => {
    return new Map(propertyVocabulary.map((item) => [item.property_name_std, item]));
  }, [propertyVocabulary]);

  const groupedProperties = useMemo(() => {
    const used = new Set<string>();
    const groups: Array<{
      key: string;
      label: string;
      items: typeof propertyVocabulary;
    }> = [];

    for (const cat of EXTENDED_PROPERTY_CATEGORY_ORDER) {
      const items: typeof propertyVocabulary = [];
      for (const propName of cat.propertyOrder) {
        const found = vocabMap.get(propName);
        if (found) {
          items.push(found);
          used.add(found.property_name_std);
        }
      }
      if (items.length > 0) {
        groups.push({ key: cat.key, label: cat.label, items });
      }
    }

    const extras = propertyVocabulary.filter((item) => !used.has(item.property_name_std));
    if (extras.length > 0) {
      groups.push({ key: "other", label: "其他物性", items: extras });
    }
    return groups;
  }, [propertyVocabulary, vocabMap]);

  // Apply prefill from Catalog navigation (location.state or query params) without locking family
  const appliedPrefillRef = useRef<string>("");
  useEffect(() => {
    const state = (location.state as ExplorerLocationState | null) ?? null;
    const preGrade = (state?.prefillGrade || searchParams.get("grade") || "").trim();
    const preFamily = (state?.prefillFamily || searchParams.get("family") || "").trim();
    const sig = `${preGrade}|${preFamily}`;
    if (!preGrade && !preFamily) return;
    if (appliedPrefillRef.current === sig) return;
    appliedPrefillRef.current = sig;

    if (preGrade) {
      setSelectedGrades((prev) => (prev.includes(preGrade) ? prev : [...prev, preGrade]));
      setPrefillQuickGrade(preGrade);
      // Allow querying all published properties for this grade without forcing a dummy tensile_strength >= 0 predicate
      setPredicates([]);
    } else if (preFamily) {
      // Only lock filterFamily when ONLY prefillFamily (no prefillGrade) was passed
      setFilterFamily(preFamily);
      setPrefillQuickGrade(null);
    }

    const parts: string[] = [];
    if (preGrade) parts.push(`牌号 ${preGrade}`);
    if (!preGrade && preFamily) parts.push(`家族 ${preFamily}`);
    setPrefillBanner(
      preGrade
        ? `已带入筛选条件：${parts.join(" · ")}（未附加默认阈值，可一键查询全部物性）。`
        : `已带入筛选条件：${parts.join(" · ")}（原有物性谓词已保留）。`,
    );
  }, [location.state, searchParams]);

  const handleResolve = async (overrideQuery?: string) => {
    const q = (overrideQuery ?? resolveQuery).trim();
    if (overrideQuery !== undefined) {
      setResolveQuery(overrideQuery);
    }
    if (!q) {
      setResolveError({
        kind: "validation",
        step: "消歧未发起",
        reason: "牌号关键词不能为空",
        impact: "当前页面已有筛选条件未受影响",
        nextStep: "请输入牌号型号或词元（如 70G33L）后再执行精确消歧。",
        retryable: false,
      });
      return;
    }
    resolveAbortRef.current?.abort();
    const ctrl = new AbortController();
    resolveAbortRef.current = ctrl;
    const seq = ++resolveSeqRef.current;

    setResolveLoading(true);
    setResolveError(null);
    setResolveSearched(false);
    try {
      const res = await apiClient.resolveEntity(
        {
          query: q,
          polymer_family: resolveFamily || null,
          manufacturer: resolveMfr.trim() || null,
        },
        ctrl.signal,
      );
      if (seq !== resolveSeqRef.current || ctrl.signal.aborted) return;
      setResolveMatches(res.data.matches);
      setResolveSearched(true);
    } catch (err) {
      if (seq !== resolveSeqRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      if (err instanceof ApiClientError) {
        setResolveError(err.structured);
      } else {
        setResolveError({
          kind: "network",
          step: "牌号消歧失败",
          reason: "无法连接网关执行实体消歧",
          impact: "你的输入已保留，未修改任何数据",
          nextStep: "请检查服务状态后重试。",
          retryable: true,
        });
      }
    } finally {
      if (seq === resolveSeqRef.current && !ctrl.signal.aborted) {
        setResolveLoading(false);
      }
    }
  };

  // UX-P1-9: Adding a grade chip must NEVER silently lock filterFamily
  const addGradeChip = (grade: string) => {
    const trimmed = grade.trim();
    if (!trimmed) return;
    setSelectedGrades((prev) => (prev.includes(trimmed) ? prev : [...prev, trimmed]));
    setPrefillQuickGrade(null);
    setPrefillBanner(`已加入目标牌号“${trimmed}”至下方筛选（原有物性谓词已保留）。`);
  };

  const removeGradeChip = (grade: string) => {
    setSelectedGrades((prev) => {
      const next = prev.filter((g) => g !== grade);
      if (next.length === 0 || prefillQuickGrade === grade) {
        setPrefillQuickGrade(null);
        setPrefillBanner(null);
      }
      return next;
    });
  };

  const updatePredicate = (id: string, patch: Partial<PredicateDraft>) => {
    setPredicates((prev) => prev.map((row) => (row.id === id ? { ...row, ...patch } : row)));
    setRowErrors((prev) => {
      if (!prev[id]) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
  };

  const handleRunFilter = async (
    e?: React.FormEvent,
    overrideGrades?: string[],
    overridePredicates?: PredicateDraft[],
  ) => {
    e?.preventDefault();
    if (filterLoading) return;

    const activeGrades = overrideGrades ?? selectedGrades;
    const activePredicates = overridePredicates ?? predicates;

    if (activePredicates.length === 0 && activeGrades.length === 0) {
      setFilterError({
        kind: "validation",
        step: "筛选未提交",
        reason: "未指定目标牌号时，请至少保留 1 条物性筛选条件",
        impact: "当前页面筛选条件已保留，尚未发送至服务端",
        nextStep: "请点击“+ 添加条件”补充物性谓词，或先在上方加入目标牌号。",
        retryable: false,
      });
      return;
    }

    const nextRowErrors: Record<string, string> = {};
    const builtPredicates: PropertyPredicate[] = [];
    let firstRangeInvalidIdx: number | null = null;

    for (let i = 0; i < activePredicates.length; i += 1) {
      const row = activePredicates[i];
      const spec = vocabMap.get(row.property_name_std);
      const isEnum = spec?.is_enum || row.property_name_std === "ul94_rating";

      if (isEnum) {
        if (!row.enum_value_std) {
          nextRowErrors[row.id] = "请选择 UL94 阻燃等级枚举值。";
          continue;
        }
        builtPredicates.push({
          property_name_std: row.property_name_std,
          enum_value_std: row.enum_value_std,
          value_role: row.value_role,
          range_match_policy: row.range_match_policy,
          allow_approximate: row.allow_approximate,
          condition_state: row.condition_state || null,
          test_standard_family: row.test_standard_family.trim() || null,
          condition_temp_c: parseOptionalNumber(row.condition_temp_c),
          condition_humidity_pct: parseOptionalNumber(row.condition_humidity_pct),
          condition_load_mpa: parseOptionalNumber(row.condition_load_mpa),
          condition_thickness_mm: parseOptionalNumber(row.condition_thickness_mm),
          condition_frequency_hz: parseOptionalNumber(row.condition_frequency_hz),
        });
        continue;
      }

      if (row.comparator === "between") {
        const minVal = parseOptionalNumber(row.value_si_min);
        const maxVal = parseOptionalNumber(row.value_si_max);
        if (minVal === null || maxVal === null) {
          nextRowErrors[row.id] = "区间筛选需同时填写下限与上限数值。";
          continue;
        }
        if (minVal > maxVal) {
          nextRowErrors[row.id] = `第 ${i + 1} 行区间下限 (${minVal}) 大于上限 (${maxVal})，请修正。`;
          if (firstRangeInvalidIdx === null) firstRangeInvalidIdx = i + 1;
          continue;
        }
        builtPredicates.push({
          property_name_std: row.property_name_std,
          comparator: "between",
          value_si_min: minVal,
          value_si_max: maxVal,
          value_role: row.value_role,
          range_match_policy: row.range_match_policy,
          allow_approximate: row.allow_approximate,
          condition_state: row.condition_state || null,
          test_standard_family: row.test_standard_family.trim() || null,
          condition_temp_c: parseOptionalNumber(row.condition_temp_c),
          condition_humidity_pct: parseOptionalNumber(row.condition_humidity_pct),
          condition_load_mpa: parseOptionalNumber(row.condition_load_mpa),
          condition_thickness_mm: parseOptionalNumber(row.condition_thickness_mm),
          condition_frequency_hz: parseOptionalNumber(row.condition_frequency_hz),
        });
      } else {
        const singleVal = parseOptionalNumber(row.value_si);
        if (singleVal === null) {
          nextRowErrors[row.id] = "请输入合法的目标数值。";
          continue;
        }
        builtPredicates.push({
          property_name_std: row.property_name_std,
          comparator: row.comparator,
          value_si: singleVal,
          value_role: row.value_role,
          range_match_policy: row.range_match_policy,
          allow_approximate: row.allow_approximate,
          condition_state: row.condition_state || null,
          test_standard_family: row.test_standard_family.trim() || null,
          condition_temp_c: parseOptionalNumber(row.condition_temp_c),
          condition_humidity_pct: parseOptionalNumber(row.condition_humidity_pct),
          condition_load_mpa: parseOptionalNumber(row.condition_load_mpa),
          condition_thickness_mm: parseOptionalNumber(row.condition_thickness_mm),
          condition_frequency_hz: parseOptionalNumber(row.condition_frequency_hz),
        });
      }
    }

    if (Object.keys(nextRowErrors).length > 0) {
      setRowErrors(nextRowErrors);
      if (firstRangeInvalidIdx !== null) {
        setFilterError(makeRangeInvalidError(firstRangeInvalidIdx));
      } else {
        setFilterError({
          kind: "validation",
          step: "筛选未提交",
          reason: "部分物性谓词行数值或枚举填写不完整",
          impact: "已填写的所有筛选条件已保留在当前页面，尚未发送至服务端",
          nextStep: "请根据行内高亮提示补全参数后重新筛选。",
          retryable: false,
        });
      }
      return;
    }

    filterAbortRef.current?.abort();
    const ctrl = new AbortController();
    filterAbortRef.current = ctrl;
    const seq = ++filterSeqRef.current;

    setRowErrors({});
    setFilterError(null);
    setFilterLoading(true);
    try {
      const res = await apiClient.queryProperties(
        {
          polymer_family: filterFamily || null,
          manufacturer: filterMfr.trim() || null,
          grades: activeGrades.length > 0 ? activeGrades : null,
          allow_cross_doc_join: allowCrossDoc,
          min_trust_level: minTrustLevel || null,
          caller_scope_filter: scope,
          predicates: builtPredicates,
        },
        { signal: ctrl.signal, scope },
      );
      if (seq !== filterSeqRef.current || ctrl.signal.aborted) return;
      setFilterResult(res.data);
      setResultStateFilter("all");
    } catch (err) {
      if (seq !== filterSeqRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      if (err instanceof ApiClientError) {
        setFilterError(err.structured);
      } else {
        setFilterError({
          kind: "network",
          step: "查询结果未知",
          reason: "连接中断或超时，无法确认服务端是否已完成筛选",
          impact: "已填写的全部筛选条件已保留在当前页面",
          nextStep: "请检查服务就绪态后重试。",
          retryable: true,
        });
      }
    } finally {
      if (seq === filterSeqRef.current && !ctrl.signal.aborted) {
        setFilterLoading(false);
      }
    }
  };

  const handleQuickGradeQuery = () => {
    if (!prefillQuickGrade) return;
    const nextGrades = selectedGrades.includes(prefillQuickGrade)
      ? selectedGrades
      : [...selectedGrades, prefillQuickGrade];
    setSelectedGrades(nextGrades);
    setPrefillBanner(null);
    setPrefillQuickGrade(null);
    void handleRunFilter(undefined, nextGrades, predicates);
  };

  const dedupedRows = useMemo(() => dedupeGatedFacts(filterResult?.rows ?? []), [filterResult]);

  const multiConditionDiffs = useMemo(
    () => analyzeMultiConditionDiffs({ buckets: filterResult?.buckets, facts: dedupedRows }),
    [filterResult, dedupedRows],
  );

  const diffDimsByGroup = useMemo(
    () => new Map(multiConditionDiffs.map((d) => [d.groupKey, d.diffDimensions])),
    [multiConditionDiffs],
  );

  const hasUnspecifiedState = useMemo(() => {
    return dedupedRows.some(
      (r) => !r.conditions.condition_state || r.conditions.condition_state === "unspecified",
    );
  }, [dedupedRows]);

  const visibleRows = useMemo(() => {
    if (resultStateFilter === "all") return dedupedRows;
    if (resultStateFilter === "unspecified") {
      return dedupedRows.filter(
        (r) => !r.conditions.condition_state || r.conditions.condition_state === "unspecified",
      );
    }
    return dedupedRows.filter((r) => r.conditions.condition_state === resultStateFilter);
  }, [dedupedRows, resultStateFilter]);

  // Group visibleRows strictly using tolerance-aware conditionsEqual & valueRoleBucket
  // (mirrors backend pg_gate.py:_bucket_facts across grades for the same property/role/condition).
  const conditionBuckets = useMemo<ConditionBucket[]>(() => {
    const groups: ConditionBucket[] = [];
    for (const row of visibleRows) {
      const roleBucket = valueRoleBucket(row.value_role);
      const matched = groups.find(
        (g) =>
          g.propertyName === row.property_name_std &&
          g.valueRole === roleBucket &&
          conditionsEqual(g.conditions, row.conditions),
      );
      if (matched) {
        matched.facts.push(row);
      } else {
        groups.push({
          key: `bucket-${groups.length}-${row.property_name_std}-${roleBucket}`,
          propertyName: row.property_name_std,
          valueRole: roleBucket,
          conditions: row.conditions,
          facts: [row],
        });
      }
    }
    return groups;
  }, [visibleRows]);

  return (
    <main className="canvas-wide" aria-label="牌号与物性筛选">
      <div className="page-lead">
        <div className="lead-kicker mono">
          <span className="dot dot-ok" aria-hidden="true" />
          <span>POSTGRESQL HARD GATE // MULTI-PROPERTY AND</span>
        </div>
        <h2 className="page-h1">牌号精确消歧与硬门控筛选</h2>
        <p className="page-desc">
          直连放行视图，防相近牌号前缀误吞，支持多物性 AND 同文档交集查询与单元格级溯源。
        </p>
      </div>

      {/* Section 01: Entity Resolution */}
      <section className="surface-panel" aria-label="牌号精确消歧">
        <div className="section-head">
          <div className="section-title">
            <span>01 · 牌号精确消歧</span>
            <span className="section-note mono">GET /api/v1/entities/resolve</span>
          </div>
          <div style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => void handleResolve("70G33L")}
            >
              试：70G33L
            </button>
            <button
              type="button"
              className="btn btn-sm btn-ghost"
              onClick={() => void handleResolve("70G33")}
            >
              试：70G33（非前缀）
            </button>
          </div>
        </div>

        <form
          className="form-grid-top"
          onSubmit={(e) => {
            e.preventDefault();
            void handleResolve();
          }}
        >
          <div className="form-inline-field" style={{ flex: "1 1 240px" }}>
            <label htmlFor="resolve-query-input">牌号关键词</label>
            <input
              id="resolve-query-input"
              className="input mono"
              placeholder="如 Zytel 70G33L 或 70G33L"
              value={resolveQuery}
              onChange={(e) => setResolveQuery(e.target.value)}
            />
          </div>

          <div className="form-inline-field">
            <label htmlFor="resolve-family-select">材料家族（可选）</label>
            <select
              id="resolve-family-select"
              className="select"
              value={resolveFamily}
              onChange={(e) => setResolveFamily(e.target.value)}
            >
              <option value="">全部家族</option>
              {polymerFamilies.map((f) => (
                <option key={f} value={f}>
                  {f} · {formatPolymerFamilyLabel(f)}
                </option>
              ))}
            </select>
          </div>

          <div className="form-inline-field">
            <label htmlFor="resolve-mfr-input">厂商（可选）</label>
            <input
              id="resolve-mfr-input"
              className="input"
              placeholder="如 DuPont"
              value={resolveMfr}
              onChange={(e) => setResolveMfr(e.target.value)}
            />
          </div>

          <button type="submit" className="btn btn-primary" disabled={resolveLoading}>
            {resolveLoading ? "消歧中…" : "精确消歧"}
          </button>
        </form>

        {resolveError ? (
          <FourElementCallout
            error={resolveError}
            onRetry={() => void handleResolve()}
            onOpenCredentials={openCredentialModal}
          />
        ) : null}

        {resolveSearched && !resolveLoading && resolveMatches.length === 0 && !resolveError ? (
          <div className="empty-state" role="status">
            <div className="empty-state-title">当前条件下未找到匹配牌号</div>
            <div className="empty-state-desc">
              精确消歧采用 <span className="mono">exact_canonical → approved_alias → exact_token</span>{" "}
              集合全等匹配，不做前缀模糊吞并（例如输入 <span className="mono">70G33</span> 不会匹配{" "}
              <span className="mono">70G33L</span>）。请补全完整型号词元或放宽家族/厂商限定。
            </div>
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => {
                setResolveFamily("");
                setResolveMfr("");
                setResolveSearched(false);
              }}
            >
              重置消歧筛选条件
            </button>
          </div>
        ) : null}

        {resolveMatches.length > 0 ? (
          <div style={{ marginTop: 10 }}>
            {resolveMatches.map((m) => (
              <div className="resolve-card" key={m.grade_id}>
                <div>
                  <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                    <span style={{ fontWeight: 600, fontSize: 14 }}>{m.canonical_grade}</span>
                    <span className="pill pill-ok">
                      <span className="dot dot-ok" aria-hidden="true" />
                      <span>{formatMatchKind(m.match_kind)}</span>
                    </span>
                    <span className="cond-tag mono">{m.polymer_family}</span>
                    {m.manufacturer ? <span className="section-note">{m.manufacturer}</span> : null}
                  </div>
                  <div className="cond-line" style={{ marginTop: 6 }}>
                    <span className="section-note" title={`grade_id: ${m.grade_id}`}>
                      牌号编号：<span className="mono">{m.grade_id}</span>
                    </span>
                    {m.base_grade_code ? (
                      <span className="cond-tag">
                        基料：<span className="mono">{m.base_grade_code}</span>
                      </span>
                    ) : null}
                    {m.color_variant_code ? (
                      <span className="cond-tag">
                        色号：<span className="mono">{m.color_variant_code}</span>
                      </span>
                    ) : null}
                    <span className="cond-tag">命中词元：{m.matched_text}</span>
                  </div>
                  {m.relations.length > 0 ? (
                    <div className="cond-line" style={{ marginTop: 6 }}>
                      {m.relations.map((rel) => (
                        <span className="cond-tag mono" key={rel.relation_id}>
                          关系：{rel.relation_type} → {rel.target_canonical_grade ?? rel.target_grade_id}
                        </span>
                      ))}
                    </div>
                  ) : null}
                </div>

                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => addGradeChip(m.canonical_grade)}
                >
                  加入下方筛选
                </button>
              </div>
            ))}
          </div>
        ) : null}
      </section>

      {/* Section 02: Multi-Property AND Builder */}
      <section className="surface-panel" aria-label="多物性 AND 硬门控筛选">
        <div className="section-head">
          <div className="section-title">
            <span>02 · 多物性 AND 硬门控</span>
            <span className="section-note mono">POST /api/v1/query/properties</span>
          </div>
          <button
            type="button"
            className="btn btn-sm"
            onClick={() => setPredicates((prev) => [...prev, makePredicateDraft("tensile_modulus")])}
          >
            + 添加条件
          </button>
        </div>

        {prefillBanner ? (
          <div className="callout callout-accent" style={{ marginTop: 0, marginBottom: 14 }}>
            <div className="callout-head">
              <div className="callout-title">
                <span className="dot dot-hybrid" aria-hidden="true" />
                <span>{prefillBanner}</span>
              </div>
              <div style={{ display: "flex", alignItems: "center", gap: 6, flexShrink: 0 }}>
                {prefillQuickGrade ? (
                  <button
                    type="button"
                    className="btn btn-sm btn-primary"
                    disabled={filterLoading}
                    onClick={handleQuickGradeQuery}
                  >
                    立即查询该牌号
                  </button>
                ) : null}
                <button
                  type="button"
                  className="btn btn-sm btn-ghost"
                  aria-label="关闭提示"
                  onClick={() => {
                    setPrefillBanner(null);
                    setPrefillQuickGrade(null);
                  }}
                >
                  <IconX size={12} />
                </button>
              </div>
            </div>
          </div>
        ) : null}

        <form onSubmit={(e) => void handleRunFilter(e)}>
          <div className="form-grid-top">
            <div className="form-inline-field">
              <label htmlFor="exp-family-select">材料家族</label>
              <select
                id="exp-family-select"
                className="select"
                value={filterFamily}
                onChange={(e) => setFilterFamily(e.target.value)}
              >
                <option value="">全部家族</option>
                {polymerFamilies.map((f) => (
                  <option key={f} value={f}>
                    {f} · {formatPolymerFamilyLabel(f)}
                  </option>
                ))}
              </select>
            </div>

            <div className="form-inline-field">
              <label htmlFor="exp-mfr-input">厂商</label>
              <input
                id="exp-mfr-input"
                className="input"
                placeholder="如 DuPont / BASF"
                value={filterMfr}
                onChange={(e) => setFilterMfr(e.target.value)}
              />
            </div>

            <div className="form-inline-field">
              <label htmlFor="exp-trust-select">最低可信等级</label>
              <select
                id="exp-trust-select"
                className="select"
                value={minTrustLevel}
                onChange={(e) => setMinTrustLevel(e.target.value as "" | TrustLevelName)}
              >
                <option value="">不限（含模型抽取）</option>
                <option value="model_extracted">模型抽取及以上</option>
                <option value="expert_verified">仅专家核验</option>
              </select>
            </div>

            <div className="form-inline-field" style={{ flex: "1 1 200px" }}>
              <label htmlFor="exp-grade-add">添加目标牌号（支持多牌号对比）</label>
              <div style={{ display: "flex", gap: 6 }}>
                <input
                  id="exp-grade-add"
                  className="input mono"
                  style={{ flex: 1 }}
                  placeholder="输入牌号后回车"
                  value={gradeInput}
                  onChange={(e) => setGradeInput(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") {
                      e.preventDefault();
                      addGradeChip(gradeInput);
                      setGradeInput("");
                    }
                  }}
                />
                <button
                  type="button"
                  className="btn"
                  onClick={() => {
                    addGradeChip(gradeInput);
                    setGradeInput("");
                  }}
                >
                  加入
                </button>
              </div>
            </div>
          </div>

          {selectedGrades.length > 0 ? (
            <div className="chip-list" aria-label="已选牌号列表" style={{ marginBottom: 10 }}>
              {selectedGrades.map((g) => (
                <span className="grade-chip mono" key={g}>
                  <span>{g}</span>
                  <button
                    type="button"
                    aria-label={`移除牌号 ${g}`}
                    onClick={() => removeGradeChip(g)}
                  >
                    ×
                  </button>
                </span>
              ))}
            </div>
          ) : null}

          <label className="switch-inline" style={{ marginBottom: 8 }}>
            <input
              type="checkbox"
              checked={allowCrossDoc}
              onChange={(e) => setAllowCrossDoc(e.target.checked)}
            />
            <span title="allow_cross_doc_join">允许跨文档拼接（默认仅取同文档交集）</span>
          </label>

          <div aria-label="物性谓词列表">
            {predicates.length === 0 ? (
              <div
                className="callout callout-accent"
                role="status"
                style={{ marginTop: 4, marginBottom: 10 }}
              >
                <div className="callout-title">
                  <span className="dot dot-ok" aria-hidden="true" />
                  <span>
                    {selectedGrades.length > 0
                      ? "当前按牌号查看全部已收录物性（可按需追加筛选条件）"
                      : "当前未设置物性筛选条件，请点击右上角“+ 添加条件”或先加入目标牌号"}
                  </span>
                </div>
              </div>
            ) : null}
            {predicates.map((row, idx) => {
              const spec = vocabMap.get(row.property_name_std);
              const isEnum = spec?.is_enum || row.property_name_std === "ul94_rating";
              const unit = isEnum ? "" : formatDisplayUnit(spec?.si_unit);
              const errMsg = rowErrors[row.id];
              const activeCondCount = [
                row.condition_state,
                row.test_standard_family.trim(),
                row.condition_temp_c.trim(),
                row.condition_humidity_pct.trim(),
                row.condition_load_mpa.trim(),
                row.condition_thickness_mm.trim(),
                row.condition_frequency_hz.trim(),
                row.value_role !== "typical_or_nominal" ? row.value_role : "",
                row.range_match_policy !== "strict_guaranteed" ? row.range_match_policy : "",
                row.allow_approximate ? "1" : "",
              ].filter(Boolean).length;

              return (
                <div className={`predicate-card${errMsg ? " has-error" : ""}`} key={row.id}>
                  <div className="predicate-row">
                    <select
                      className="select"
                      aria-label={`第 ${idx + 1} 条标准物性`}
                      value={row.property_name_std}
                      onChange={(e) => {
                        const nextProp = e.target.value;
                        if (nextProp === row.property_name_std) return;
                        updatePredicate(row.id, {
                          property_name_std: nextProp,
                          condition_state: "",
                          test_standard_family: "",
                          condition_temp_c: "",
                          condition_humidity_pct: "",
                          condition_load_mpa: "",
                          condition_thickness_mm: "",
                          condition_frequency_hz: "",
                        });
                      }}
                    >
                      {groupedProperties.map((group) => (
                        <optgroup key={group.key} label={group.label}>
                          {group.items.map((item) => (
                            <option key={item.property_name_std} value={item.property_name_std}>
                              {formatPropertyOptionLabel(item)}
                            </option>
                          ))}
                        </optgroup>
                      ))}
                    </select>

                    {isEnum ? (
                      <span className="predicate-enum-badge mono">枚举等值</span>
                    ) : (
                      <select
                        className="select mono"
                        aria-label={`第 ${idx + 1} 条比较符`}
                        value={row.comparator}
                        onChange={(e) =>
                          updatePredicate(row.id, { comparator: e.target.value as Comparator })
                        }
                      >
                        {COMPARATORS.map((c) => (
                          <option key={c.value} value={c.value}>
                            {c.label}
                          </option>
                        ))}
                      </select>
                    )}

                    {isEnum ? (
                      <select
                        className="select mono"
                        aria-label={`第 ${idx + 1} 条 UL94 等级`}
                        value={row.enum_value_std}
                        onChange={(e) => updatePredicate(row.id, { enum_value_std: e.target.value })}
                      >
                        {(spec?.enum_values.length ? spec.enum_values : UL94_RATINGS).map((val) => (
                          <option key={val} value={val}>
                            {val}
                          </option>
                        ))}
                      </select>
                    ) : row.comparator === "between" ? (
                      <div className="predicate-range-inputs">
                        <input
                          type="number"
                          step="any"
                          className={`input mono${errMsg ? " input-error" : ""}`}
                          aria-label={`第 ${idx + 1} 条区间下限`}
                          placeholder="min"
                          value={row.value_si_min}
                          onChange={(e) => updatePredicate(row.id, { value_si_min: e.target.value })}
                        />
                        <span className="section-note">–</span>
                        <input
                          type="number"
                          step="any"
                          className={`input mono${errMsg ? " input-error" : ""}`}
                          aria-label={`第 ${idx + 1} 条区间上限`}
                          placeholder="max"
                          value={row.value_si_max}
                          onChange={(e) => updatePredicate(row.id, { value_si_max: e.target.value })}
                        />
                        {unit ? <span className="val-unit mono">{unit}</span> : null}
                      </div>
                    ) : (
                      <div style={{ display: "flex", alignItems: "center", gap: 6 }}>
                        <input
                          type="number"
                          step="any"
                          className={`input mono${errMsg ? " input-error" : ""}`}
                          style={{ flex: 1 }}
                          aria-label={`第 ${idx + 1} 条目标数值`}
                          placeholder={unit ? `输入数值 (${unit})` : "输入数值"}
                          value={row.value_si}
                          onChange={(e) => updatePredicate(row.id, { value_si: e.target.value })}
                        />
                        {unit ? <span className="val-unit mono">{unit}</span> : null}
                      </div>
                    )}

                    <button
                      type="button"
                      className={activeCondCount > 0 ? "btn btn-cond-active" : "btn btn-ghost"}
                      aria-expanded={row.detailsOpen}
                      onClick={() => updatePredicate(row.id, { detailsOpen: !row.detailsOpen })}
                    >
                      {activeCondCount > 0 ? `测试条件 (${activeCondCount})` : "测试条件"}{" "}
                      {row.detailsOpen ? "▴" : "▾"}
                    </button>

                    <button
                      type="button"
                      className="btn btn-ghost"
                      disabled={predicates.length <= 1 && selectedGrades.length === 0}
                      aria-label={`删除第 ${idx + 1} 条条件`}
                      onClick={() =>
                        setPredicates((prev) => prev.filter((item) => item.id !== row.id))
                      }
                    >
                      <IconX size={13} />
                    </button>
                  </div>

                  {errMsg ? (
                    <div className="predicate-err-msg" role="alert">
                      {errMsg}
                    </div>
                  ) : null}

                  {row.detailsOpen ? (
                    <div className="predicate-cond-grid">
                      <div className="form-inline-field">
                        <label>干湿态</label>
                        <select
                          className="select select-sm"
                          value={row.condition_state}
                          onChange={(e) =>
                            updatePredicate(row.id, {
                              condition_state: e.target.value as "" | ConditionState,
                            })
                          }
                        >
                          <option value="">不限</option>
                          {CONDITION_STATES.map((s) => (
                            <option key={s.value} value={s.value}>
                              {s.label}
                            </option>
                          ))}
                        </select>
                      </div>

                      <div className="form-inline-field">
                        <label>测试标准族 (ISO/ASTM)</label>
                        <input
                          className="input input-sm mono"
                          placeholder="如 ISO 527"
                          value={row.test_standard_family}
                          onChange={(e) =>
                            updatePredicate(row.id, { test_standard_family: e.target.value })
                          }
                        />
                      </div>

                      <div className="form-inline-field">
                        <label>温度 (°C)</label>
                        <input
                          type="number"
                          step="any"
                          className="input input-sm mono"
                          placeholder="如 23"
                          value={row.condition_temp_c}
                          onChange={(e) =>
                            updatePredicate(row.id, { condition_temp_c: e.target.value })
                          }
                        />
                      </div>

                      <div className="form-inline-field">
                        <label>湿度 (% RH)</label>
                        <input
                          type="number"
                          step="any"
                          className="input input-sm mono"
                          placeholder="如 50"
                          value={row.condition_humidity_pct}
                          onChange={(e) =>
                            updatePredicate(row.id, { condition_humidity_pct: e.target.value })
                          }
                        />
                      </div>

                      <div className="form-inline-field">
                        <label>载荷 (MPa)</label>
                        <input
                          type="number"
                          step="any"
                          className="input input-sm mono"
                          placeholder="如 1.8"
                          value={row.condition_load_mpa}
                          onChange={(e) =>
                            updatePredicate(row.id, { condition_load_mpa: e.target.value })
                          }
                        />
                      </div>

                      <div className="form-inline-field">
                        <label>厚度 (mm)</label>
                        <input
                          type="number"
                          step="any"
                          className="input input-sm mono"
                          placeholder="如 1.6"
                          value={row.condition_thickness_mm}
                          onChange={(e) =>
                            updatePredicate(row.id, { condition_thickness_mm: e.target.value })
                          }
                        />
                      </div>

                      <div className="form-inline-field">
                        <label>频率 (Hz)</label>
                        <input
                          type="number"
                          step="any"
                          className="input input-sm mono"
                          placeholder="如 1000"
                          value={row.condition_frequency_hz}
                          onChange={(e) =>
                            updatePredicate(row.id, { condition_frequency_hz: e.target.value })
                          }
                        />
                      </div>

                      <div className="form-inline-field">
                        <label>数值角色</label>
                        <select
                          className="select select-sm"
                          value={row.value_role}
                          onChange={(e) =>
                            updatePredicate(row.id, {
                              value_role: e.target.value as ValueRoleFilter,
                            })
                          }
                        >
                          {VALUE_ROLES.map((r) => (
                            <option key={r.value} value={r.value}>
                              {r.label}
                            </option>
                          ))}
                        </select>
                      </div>

                      <div className="form-inline-field">
                        <label>区间匹配策略</label>
                        <select
                          className="select select-sm"
                          value={row.range_match_policy}
                          onChange={(e) =>
                            updatePredicate(row.id, {
                              range_match_policy: e.target.value as RangeMatchPolicy,
                            })
                          }
                        >
                          {RANGE_MATCH_POLICIES.map((p) => (
                            <option key={p.value} value={p.value}>
                              {p.label}
                            </option>
                          ))}
                        </select>
                      </div>

                      <div className="form-inline-field" style={{ justifyContent: "flex-end" }}>
                        <label className="switch-inline" style={{ paddingBottom: 4 }}>
                          <input
                            type="checkbox"
                            checked={row.allow_approximate}
                            onChange={(e) =>
                              updatePredicate(row.id, { allow_approximate: e.target.checked })
                            }
                          />
                          <span>允许约值 (≈)</span>
                        </label>
                      </div>
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>

          <div
            style={{
              display: "flex",
              flexWrap: "wrap",
              justifyContent: "space-between",
              alignItems: "center",
              marginTop: 14,
              gap: 12,
            }}
          >
            <span className="section-note">
              默认同一 (grade_id, doc_id) 交集放行；切换物性自动带入权威 SI 单位或 UL94 枚举。
            </span>
            <button type="submit" className="btn btn-primary" disabled={filterLoading}>
              {filterLoading ? "筛选中…" : "执行筛选"}
            </button>
          </div>
        </form>

        {filterError ? (
          <FourElementCallout
            error={filterError}
            onRetry={() => void handleRunFilter()}
            onOpenCredentials={openCredentialModal}
          />
        ) : null}

        {filterResult ? (
          <div style={{ marginTop: 18 }}>
            {filterResult.cross_document_synthesis_warning ||
            filterResult.multi_condition_bucket_warning ||
            multiConditionDiffs.length > 0 ||
            filterResult.multi_source_values ? (
              <div className="warnings-strip" role="status" style={{ marginBottom: 14 }}>
                {filterResult.cross_document_synthesis_warning ? (
                  <div className="warning-item">
                    <IconAlert size={14} />
                    <span>跨文档拼接警示：当前交集由不同文档拼合而成，请核对样本一致性。</span>
                  </div>
                ) : null}
                {filterResult.multi_condition_bucket_warning || multiConditionDiffs.length > 0 ? (
                  <div className="warning-item">
                    <IconAlert size={14} />
                    <span>{formatMultiConditionWarning(multiConditionDiffs)}</span>
                  </div>
                ) : null}
                {filterResult.multi_source_values ? (
                  <div className="warning-item">
                    <IconAlert size={14} />
                    <span>同桶多源值警示：同一条件桶下存在多条来源记录。</span>
                  </div>
                ) : null}
              </div>
            ) : null}

            {filterResult.abstained || dedupedRows.length === 0 ? (
              <>
                <div className="empty-state" role="status">
                  <div className="empty-state-title">当前条件下未找到匹配记录</div>
                  <div className="empty-state-desc">
                    {filterResult.abstained
                      ? `硬门控未命中匹配记录${
                          filterResult.abstention_reason
                            ? `（原因：${ownLookup(TRIGGER_REASON_LABELS, filterResult.abstention_reason) ?? filterResult.abstention_reason}）`
                            : ""
                        }。`
                      : "硬门控未返回任何匹配的放行物性记录。"}
                    可尝试放宽数值阈值、切换为区间重叠候选或移除部分测试条件。
                  </div>
                  <button
                    type="button"
                    className="btn btn-sm"
                    onClick={() => {
                      setFilterFamily("");
                      setFilterMfr("");
                      setSelectedGrades([]);
                      setMinTrustLevel("");
                      setAllowCrossDoc(false);
                      setFilterResult(null);
                      setResultStateFilter("all");
                      setPrefillQuickGrade(null);
                      setPrefillBanner(null);
                    }}
                  >
                    重置顶层筛选条件
                  </button>
                </div>

                {filterResult.near_miss_candidates && filterResult.near_miss_candidates.length > 0 ? (
                  <div className="near-miss-card" style={{ marginTop: 14 }} aria-label="相近候选牌号诊断">
                    <div className="section-head" style={{ marginBottom: 8 }}>
                      <div className="section-title">
                        <span className="dot dot-warn" aria-hidden="true" />
                        <span>相近候选诊断（Near-Miss · 放宽参考）</span>
                      </div>
                      <span className="section-note">
                        硬门控交集为空，以下列出最接近条件的候选牌号及逐项差距
                      </span>
                    </div>
                    <div className="table-frame">
                      <table>
                        <thead>
                          <tr>
                            <th>候选牌号 / 家族</th>
                            <th className="num">条件命中率</th>
                            <th>逐项差距明细</th>
                            <th className="num">操作</th>
                          </tr>
                        </thead>
                        <tbody>
                          {filterResult.near_miss_candidates.map((cand, idx) => {
                            const gradeName = cand.canonical_grade || cand.grade_id || `候选 #${idx + 1}`;
                            const matched = cand.satisfied_count ?? cand.matched_count ?? 0;
                            const total =
                              cand.total_predicates ??
                              (cand.gaps?.length ?? cand.predicate_gaps?.length ?? 0);
                            const structuredGaps = Array.isArray(cand.gaps) ? cand.gaps : [];
                            const textGaps = Array.isArray(cand.predicate_gaps)
                              ? cand.predicate_gaps
                              : [];
                            return (
                              <tr key={cand.grade_id || `${gradeName}-${idx}`}>
                                <td>
                                  <div style={{ fontWeight: 600 }}>{gradeName}</div>
                                  <div className="section-note">
                                    {cand.polymer_family || "—"}
                                    {cand.manufacturer ? ` · ${cand.manufacturer}` : ""}
                                  </div>
                                </td>
                                <td className="num mono" style={{ whiteSpace: "nowrap" }}>
                                  <span className="pill pill-warn">
                                    {matched} / {total || "?"}
                                  </span>
                                </td>
                                <td>
                                  <div className="cond-line">
                                    {matched > 0 && structuredGaps.length === 0 ? (
                                      <span className="pill pill-ok">
                                        <span className="dot dot-ok" aria-hidden="true" />
                                        <span>已满足 {matched} 项条件</span>
                                      </span>
                                    ) : null}
                                    {structuredGaps.map((g, gIdx) => (
                                      <span
                                        key={`${g.property_name_std}-${gIdx}`}
                                        className={`pill ${g.met ? "pill-ok" : "pill-warn"}`}
                                        title={g.note}
                                      >
                                        <span
                                          className={`dot ${g.met ? "dot-ok" : "dot-warn"}`}
                                          aria-hidden="true"
                                        />
                                        <span>
                                          {formatPropertyLabel(g.property_name_std)}
                                          {g.actual_display ? `: ${g.actual_display}` : ""}
                                          {g.target_display ? ` vs ${g.target_display}` : ""}
                                          {typeof g.delta_pct === "number"
                                            ? ` (${g.delta_pct > 0 ? "+" : ""}${g.delta_pct.toFixed(1)}%)`
                                            : ""}
                                        </span>
                                      </span>
                                    ))}
                                    {textGaps.map((gapText, gIdx) => (
                                      <span key={`gap-${gIdx}`} className="pill pill-warn" title={gapText}>
                                        <span className="dot dot-warn" aria-hidden="true" />
                                        <span>{gapText}</span>
                                      </span>
                                    ))}
                                  </div>
                                </td>
                                <td className="num" style={{ whiteSpace: "nowrap" }}>
                                  <div style={{ display: "inline-flex", gap: 8, alignItems: "center" }}>
                                    {cand.block_id ? (
                                      <button
                                        type="button"
                                        className="link-action"
                                        onClick={() =>
                                          openEvidence({
                                            blockId: cand.block_id!,
                                            titleHint: gradeName,
                                          })
                                        }
                                      >
                                        溯源 ↗
                                      </button>
                                    ) : null}
                                    {cand.canonical_grade ? (
                                      <button
                                        type="button"
                                        className="link-action"
                                        onClick={() => addGradeChip(cand.canonical_grade!)}
                                      >
                                        加入筛选
                                      </button>
                                    ) : null}
                                  </div>
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  </div>
                ) : null}
              </>
            ) : (
              <>
                <div className="results-toolbar" aria-label="筛选结果视图与状态过滤">
                  <div style={{ display: "flex", alignItems: "center", gap: 10, flexWrap: "wrap" }}>
                    <span className="section-note mono">
                      {resultStateFilter === "all"
                        ? `共 ${visibleRows.length} 条放行记录`
                        : `共 ${visibleRows.length} / ${dedupedRows.length} 条放行记录`}
                    </span>
                    <div className="filter-pill-group" role="group" aria-label="按干湿态快速过滤">
                      {(
                        [
                          { value: "all", label: "全部" },
                          { value: "dry", label: "干态" },
                          { value: "conditioned", label: "调湿态" },
                          ...(hasUnspecifiedState ? [{ value: "unspecified", label: "未注明" }] : []),
                        ] as Array<{ value: ResultStateFilter; label: string }>
                      ).map((opt) => (
                        <button
                          key={opt.value}
                          type="button"
                          className={`filter-pill${resultStateFilter === opt.value ? " is-active" : ""}`}
                          aria-pressed={resultStateFilter === opt.value}
                          onClick={() => setResultStateFilter(opt.value)}
                        >
                          {opt.label}
                        </button>
                      ))}
                    </div>
                  </div>

                  <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                    {visibleRows.length > 0 ? (
                      <>
                        <button
                          type="button"
                          className="btn btn-sm btn-ghost"
                          onClick={() =>
                            downloadComparisonCsv(visibleRows, filterResult.pareto_grade_ids)
                          }
                        >
                          导出对比矩阵 (CSV)
                        </button>
                        <button
                          type="button"
                          className="btn btn-sm btn-ghost"
                          onClick={() =>
                            downloadComparisonXlsx(visibleRows, filterResult.pareto_grade_ids)
                          }
                        >
                          导出 Excel (.xlsx)
                        </button>
                      </>
                    ) : null}
                    <div className="filter-pill-group" role="group" aria-label="结果展示模式">
                      <button
                        type="button"
                        className={`filter-pill${resultViewMode === "unified" ? " is-active" : ""}`}
                        aria-pressed={resultViewMode === "unified"}
                        onClick={() => setResultViewMode("unified")}
                      >
                        统一对比表
                      </button>
                      <button
                        type="button"
                        className={`filter-pill${resultViewMode === "bucketed" ? " is-active" : ""}`}
                        aria-pressed={resultViewMode === "bucketed"}
                        onClick={() => setResultViewMode("bucketed")}
                      >
                        按条件桶分组
                      </button>
                    </div>
                  </div>
                </div>

                {visibleRows.length === 0 ? (
                  <div className="empty-state" role="status">
                    <div className="empty-state-title">当前干湿态下暂无记录</div>
                    <div className="empty-state-desc">
                      原查询共返回 {dedupedRows.length} 条放行记录，可切回“全部”查看完整结果。
                    </div>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => setResultStateFilter("all")}
                    >
                      查看全部状态
                    </button>
                  </div>
                ) : resultViewMode === "unified" ? (
                  (() => {
                    const distinctProps = new Set(visibleRows.map((r) => r.property_name_std));
                    const isSingleProperty = distinctProps.size <= 1;
                    return (
                      <PropertyFactTable
                        key={isSingleProperty ? "unified-single" : "unified-multi"}
                        facts={visibleRows}
                        buckets={filterResult.buckets}
                        paretoGradeIds={filterResult.pareto_grade_ids}
                        onInspect={openEvidence}
                        sortable
                        defaultSortKey={isSingleProperty ? "value" : "grade"}
                        defaultSortDir={isSingleProperty ? "desc" : "asc"}
                      />
                    );
                  })()
                ) : (
                  conditionBuckets.map((bucket) => {
                    const bucketDiffDims = new Set<ConditionDimKey>();
                    for (const fact of bucket.facts) {
                      const dims = diffDimsByGroup.get(
                        makeConditionGroupKey(
                          fact.grade_id,
                          fact.property_name_std,
                          fact.canonical_grade,
                        ),
                      );
                      if (dims) {
                        for (const dim of dims) bucketDiffDims.add(dim);
                      }
                    }
                    const condTags = formatConditionTagItems(bucket.conditions, bucketDiffDims);
                    return (
                      <div key={bucket.key} style={{ marginBottom: 14 }}>
                        <div className="bucket-header">
                          <div style={{ display: "flex", alignItems: "center", gap: 8, flexWrap: "wrap" }}>
                            <strong style={{ fontSize: 13.5 }}>
                              {formatPropertyLabel(bucket.propertyName)}
                            </strong>
                            <span className="cond-tag" title={bucket.valueRole}>
                              {ownLookup(VALUE_ROLE_LABELS, bucket.valueRole) ?? bucket.valueRole}
                            </span>
                            {condTags.map((tag, tagIdx) => (
                              <span
                                className={tag.isDiff ? "cond-tag cond-tag-diff" : "cond-tag"}
                                title={tag.isDiff ? "同牌号同物性下该测试条件存在差异" : undefined}
                                key={`${tag.label}-${tagIdx}`}
                              >
                                {tag.label}
                              </span>
                            ))}
                          </div>
                          <span className="pill pill-subtle mono">{bucket.facts.length} 条</span>
                        </div>
                        <PropertyFactTable
                          facts={bucket.facts}
                          buckets={filterResult.buckets}
                          paretoGradeIds={filterResult.pareto_grade_ids}
                          onInspect={openEvidence}
                          sortable
                          defaultSortKey="value"
                          defaultSortDir="desc"
                        />
                      </div>
                    );
                  })
                )}
              </>
            )}
          </div>
        ) : null}
      </section>
    </main>
  );
};
