import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { ApiClientError, apiClient } from "../api/client";
import type {
  CatalogDocumentItem,
  CatalogGradeItem,
  DocumentRetireResponse,
  StructuredError,
} from "../api/types";
import { FourElementCallout } from "../components/FourElementCallout";
import { IconAlert, IconCheck, IconX } from "../components/Icons";
import { PdfUploadPanel } from "../components/workbench/PdfUploadPanel";
import { usePortal } from "../state/PortalContext";
import { DOC_TYPES } from "../utils/constants";
import {
  formatDateTime,
  formatParseStatus,
  formatPolymerFamilyLabel,
  shortenFileName,
} from "../utils/format";

const PAGE_LIMIT = 20;

type GradeSourceFilter = "all" | "commercial" | "lab";

export const CatalogPage: React.FC = () => {
  const {
    scope,
    credVersion,
    canWrite,
    authMeLoading,
    catalogOverview,
    catalogOverviewLoading,
    catalogOverviewError,
    refreshCatalogOverview,
    polymerFamilies,
    openRevisionModal,
    openCredentialModal,
  } = usePortal();
  const navigate = useNavigate();
  const [searchParams, setSearchParams] = useSearchParams();

  const urlTab: "docs" | "grades" =
    searchParams.get("tab") === "grades" ? "grades" : "docs";
  const urlFamily = searchParams.get("family")?.trim() || "";
  const urlQ = searchParams.get("q")?.trim() || "";
  const urlMfg = searchParams.get("mfg")?.trim() || "";
  const urlSyncKey = `${urlTab}|${urlFamily}|${urlQ}|${urlTab === "grades" ? urlMfg : ""}`;

  const [tab, setTab] = useState<"docs" | "grades">(urlTab);
  const [selectedFamily, setSelectedFamily] = useState<string>(urlFamily);
  const [docType, setDocType] = useState<string>("");
  const [manufacturerInput, setManufacturerInput] = useState<string>(urlMfg);
  const [appliedManufacturer, setAppliedManufacturer] = useState<string>(urlMfg);
  const [searchInput, setSearchInput] = useState<string>(urlQ);
  const [appliedSearch, setAppliedSearch] = useState<string>(urlQ);
  const [gradeSourceFilter, setGradeSourceFilter] = useState<GradeSourceFilter>("all");
  const [offset, setOffset] = useState<number>(0);

  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<StructuredError | null>(null);
  const [docItems, setDocItems] = useState<CatalogDocumentItem[]>([]);
  const [gradeItems, setGradeItems] = useState<CatalogGradeItem[]>([]);
  const [total, setTotal] = useState<number>(0);

  // Document retire modal & outcome state
  const [retireTarget, setRetireTarget] = useState<CatalogDocumentItem | null>(null);
  const [retireSync, setRetireSync] = useState(true);
  const [retiring, setRetiring] = useState(false);
  const [retireError, setRetireError] = useState<StructuredError | null>(null);
  const [retireOutcome, setRetireOutcome] = useState<DocumentRetireResponse | null>(null);

  const listAbortRef = useRef<AbortController | null>(null);
  const listSeqRef = useRef(0);
  const lastSyncedUrlRef = useRef<string>(urlSyncKey);

  // Sync external URL changes (browser Back/Forward or in-app links) -> component state
  useEffect(() => {
    if (urlSyncKey === lastSyncedUrlRef.current) return;
    lastSyncedUrlRef.current = urlSyncKey;
    setTab(urlTab);
    setSelectedFamily(urlFamily);
    setSearchInput(urlQ);
    setAppliedSearch(urlQ);
    if (urlTab === "grades") {
      setDocType("");
      setManufacturerInput(urlMfg);
      setAppliedManufacturer(urlMfg);
    } else {
      setManufacturerInput("");
      setAppliedManufacturer("");
      setGradeSourceFilter("all");
    }
    setOffset(0);
  }, [urlSyncKey, urlTab, urlFamily, urlQ, urlMfg]);

  // Sync component filter state -> URL without infinite loops
  useEffect(() => {
    const stateSyncKey = `${tab}|${selectedFamily}|${appliedSearch}|${tab === "grades" ? appliedManufacturer : ""}`;
    if (stateSyncKey === lastSyncedUrlRef.current) return;
    lastSyncedUrlRef.current = stateSyncKey;
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (tab === "grades") next.set("tab", "grades");
        else next.delete("tab");
        if (appliedSearch) next.set("q", appliedSearch);
        else next.delete("q");
        if (selectedFamily) next.set("family", selectedFamily);
        else next.delete("family");
        if (tab === "grades" && appliedManufacturer) next.set("mfg", appliedManufacturer);
        else next.delete("mfg");
        return next.toString() === prev.toString() ? prev : next;
      },
      { replace: true },
    );
  }, [tab, appliedSearch, selectedFamily, appliedManufacturer, setSearchParams]);

  useEffect(() => {
    if (!retireTarget) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !retiring) {
        e.preventDefault();
        setRetireTarget(null);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [retireTarget, retiring]);

  const handleConfirmRetire = async () => {
    if (!retireTarget || !canWrite || retiring) return;
    setRetiring(true);
    setRetireError(null);
    try {
      const res = await apiClient.retireDocument(retireTarget.doc_id, scope, retireSync);
      setRetireOutcome(res.data);
      setRetireTarget(null);
      await fetchList();
      void refreshCatalogOverview();
    } catch (err) {
      if (err instanceof ApiClientError) {
        setRetireError(err.structured);
      } else {
        setRetireError({
          kind: "network",
          step: "文档下架失败",
          reason: "无法连接网关执行文档下架",
          impact: "该文档保持原有状态未下架",
          nextStep: "请检查服务连通性后重试。",
          retryable: true,
        });
      }
    } finally {
      setRetiring(false);
    }
  };

  const fetchList = useCallback(async () => {
    listAbortRef.current?.abort();
    const ctrl = new AbortController();
    listAbortRef.current = ctrl;
    const seq = ++listSeqRef.current;

    setLoading(true);
    setError(null);
    void credVersion;
    try {
      if (tab === "docs") {
        const res = await apiClient.getCatalogDocuments(
          {
            caller_scope_filter: scope,
            polymer_family: selectedFamily || null,
            doc_type: docType || null,
            q: appliedSearch || null,
            latest_only: true,
            limit: PAGE_LIMIT,
            offset,
          },
          ctrl.signal,
        );
        if (seq !== listSeqRef.current || ctrl.signal.aborted) return;
        setDocItems(res.data.items);
        setTotal(res.data.total);
      } else {
        const hasManufacturerParam =
          gradeSourceFilter === "commercial"
            ? true
            : gradeSourceFilter === "lab"
              ? false
              : null;
        const res = await apiClient.getCatalogGrades(
          {
            caller_scope_filter: scope,
            polymer_family: selectedFamily || null,
            manufacturer: appliedManufacturer || null,
            has_manufacturer: hasManufacturerParam,
            q: appliedSearch || null,
            limit: PAGE_LIMIT,
            offset,
          },
          ctrl.signal,
        );
        if (seq !== listSeqRef.current || ctrl.signal.aborted) return;
        setGradeItems(res.data.items);
        setTotal(res.data.total);
      }
    } catch (err) {
      if (seq !== listSeqRef.current || ctrl.signal.aborted) return;
      if (err instanceof ApiClientError && err.structured.kind === "cancelled") return;
      setDocItems([]);
      setGradeItems([]);
      setTotal(0);
      if (err instanceof ApiClientError) {
        setError(err.structured);
      } else {
        setError({
          kind: "network",
          step: "目录列表加载失败",
          reason: "无法连接网关读取目录分页数据",
          impact: "知识库底层数据未受影响",
          nextStep: "请检查服务状态后点击重试。",
          retryable: true,
        });
      }
    } finally {
      if (seq === listSeqRef.current && !ctrl.signal.aborted) {
        setLoading(false);
      }
    }
  }, [
    tab,
    scope,
    credVersion,
    selectedFamily,
    docType,
    appliedManufacturer,
    appliedSearch,
    gradeSourceFilter,
    offset,
  ]);

  useEffect(() => {
    setDocItems([]);
    setGradeItems([]);
    setTotal(0);
    setOffset(0);
    setError(null);
    setRetireTarget(null);
    setRetireSync(true);
    setRetireError(null);
    setRetireOutcome(null);
    setRetiring(false);
  }, [scope, credVersion]);

  useEffect(() => {
    void fetchList();
    return () => {
      listAbortRef.current?.abort();
      listAbortRef.current = null;
    };
  }, [fetchList]);

  const counts = catalogOverview?.counts;
  const overviewFailed = Boolean(catalogOverviewError && !catalogOverview);
  const overviewPending = Boolean(!catalogOverview && !overviewFailed);

  const { fullFamilyList, activeFamilies, emptyFamilies, maxDocCount } = useMemo(() => {
    const familyMap = new Map(
      (catalogOverview?.family_distribution ?? []).map((f) => [f.polymer_family, f]),
    );
    const list = polymerFamilies
      .map((code) => ({
        polymer_family: code,
        document_count: familyMap.get(code)?.document_count ?? 0,
        grade_count: familyMap.get(code)?.grade_count ?? 0,
        searchable_property_count: familyMap.get(code)?.searchable_property_count ?? 0,
      }))
      .sort((a, b) => {
        if (b.document_count !== a.document_count) return b.document_count - a.document_count;
        if (b.searchable_property_count !== a.searchable_property_count) {
          return b.searchable_property_count - a.searchable_property_count;
        }
        return a.polymer_family.localeCompare(b.polymer_family);
      });
    const active = list.filter((f) => f.document_count > 0);
    const empty = list.filter((f) => f.document_count === 0);
    return {
      fullFamilyList: list,
      activeFamilies: active,
      emptyFamilies: empty,
      maxDocCount: Math.max(1, ...list.map((f) => f.document_count)),
    };
  }, [catalogOverview, polymerFamilies]);

  const displayedGrades = useMemo(() => {
    if (gradeSourceFilter === "all") return gradeItems;
    if (gradeSourceFilter === "commercial") {
      return gradeItems.filter((g) => Boolean(g.manufacturer && g.manufacturer.trim()));
    }
    return gradeItems.filter((g) => !g.manufacturer || !g.manufacturer.trim());
  }, [gradeItems, gradeSourceFilter]);

  const resetAllFilters = useCallback(() => {
    setSelectedFamily("");
    setDocType("");
    setManufacturerInput("");
    setAppliedManufacturer("");
    setSearchInput("");
    setAppliedSearch("");
    setGradeSourceFilter("all");
    setOffset(0);
  }, []);

  const hasActiveFilters = Boolean(
    selectedFamily ||
      searchInput.trim() ||
      appliedSearch ||
      (tab === "docs"
        ? docType
        : manufacturerInput.trim() || appliedManufacturer || gradeSourceFilter !== "all"),
  );

  const manufacturerSuggestions = useMemo(() => {
    const dynamic = gradeItems
      .map((g) => g.manufacturer?.trim() ?? "")
      .filter((m) => m.length > 0);
    return Array.from(new Set(dynamic)).sort((a, b) => a.localeCompare(b));
  }, [gradeItems]);

  const isEmptyList =
    !loading &&
    !error &&
    (tab === "docs" ? docItems.length === 0 : displayedGrades.length === 0);

  const metricCellVal = (val: number | undefined): string => {
    if (overviewFailed) return "—";
    if (catalogOverviewLoading && val === undefined) return "…";
    if (val === undefined) return "—";
    return val.toLocaleString("zh-CN");
  };

  const docTypeSub = (catalogOverview?.doc_type_distribution ?? [])
    .slice(0, 3)
    .map((d) => `${d.doc_type} ${d.document_count}`)
    .join(" · ");

  const startRange = total === 0 ? 0 : offset + 1;
  const endRange = Math.min(total, offset + PAGE_LIMIT);

  const showSplitFamilies = !overviewFailed && !overviewPending && activeFamilies.length > 0;

  return (
    <main className="canvas-wide" aria-label="知识库资产目录">
      <div className="page-lead">
        <div className="lead-kicker mono">
          <span className="dot dot-ref" aria-hidden="true" />
          <span>CORPUS TELEMETRY // {polymerFamilies.length} POLYMER FAMILIES</span>
        </div>
        <h2 className="page-h1">知识库资产目录</h2>
        <p className="page-desc">
          按当前作用域（<span className="mono">{scope}</span>）透明展示文档、牌号、放行物性与同步状态，严格区分零值、无数据与查询失败。
        </p>
      </div>

      {catalogOverviewError ? (
        <div style={{ marginBottom: 18 }}>
          <FourElementCallout
            error={catalogOverviewError}
            onRetry={() => void refreshCatalogOverview()}
            onOpenCredentials={openCredentialModal}
          />
        </div>
      ) : null}

      {/* 6-cell Numbered Industrial Metric Strip */}
      <div className="metric-strip" aria-label="核心资产统计指标">
        <div className="metric-cell">
          <div className="metric-top">
            <span>就绪文档</span>
            <span className="metric-idx mono">01</span>
          </div>
          <div className="metric-val mono">{metricCellVal(counts?.documents_ready)}</div>
          <div className="metric-sub">
            {overviewFailed
              ? "查询失败"
              : docTypeSub || (counts ? `共 ${counts.documents_total} 份` : "加载中")}
          </div>
        </div>

        <div className="metric-cell">
          <div className="metric-top">
            <span>已建档牌号</span>
            <span className="metric-idx mono">02</span>
          </div>
          <div className="metric-val mono">{metricCellVal(counts?.grades_total)}</div>
          <div className="metric-sub">
            {overviewFailed
              ? "查询失败"
              : counts?.grades_total === 0
                ? "当前作用域暂无牌号"
                : "含论文隔离试样"}
          </div>
        </div>

        <div className="metric-cell">
          <div className="metric-top">
            <span>活跃解析块</span>
            <span className="metric-idx mono">03</span>
          </div>
          <div className="metric-val mono">{metricCellVal(counts?.active_blocks)}</div>
          <div className="metric-sub">
            {overviewFailed
              ? "查询失败"
              : counts?.outbox_pending && counts.outbox_pending > 0
                ? "待 Outbox 同步追平"
                : "已与向量库对账"}
          </div>
        </div>

        <div className="metric-cell">
          <div className="metric-top">
            <span>放行物性</span>
            <span className="metric-idx mono">04</span>
          </div>
          <div className="metric-val mono">{metricCellVal(counts?.searchable_properties)}</div>
          <div className="metric-sub">{overviewFailed ? "查询失败" : "硬门控可见记录"}</div>
        </div>

        <button
          type="button"
          className="metric-cell metric-cell-btn"
          onClick={() => navigate("/workbench?tab=review")}
          aria-label={`待人工复核 ${metricCellVal(counts?.open_reviews)} 条，点击前往人工审核工作台`}
          style={{ textAlign: "left", cursor: "pointer" }}
        >
          <div className="metric-top">
            <span>待人工复核</span>
            <span className="metric-idx mono">05</span>
          </div>
          <div className="metric-val mono">{metricCellVal(counts?.open_reviews)}</div>
          <div className="metric-sub" style={{ color: "var(--accent-text)", fontWeight: 500 }}>
            {overviewFailed ? "查询失败 · 前往审核工作台 →" : "前往人工审核工作台 →"}
          </div>
        </button>

        <div className="metric-cell">
          <div className="metric-top">
            <span>Outbox 待同步</span>
            <span className="metric-idx mono">06</span>
          </div>
          <div className="metric-val mono">{metricCellVal(counts?.outbox_pending)}</div>
          <div className="metric-sub">
            {overviewFailed
              ? "查询失败"
              : counts?.outbox_pending === 0
                ? "队列已全部同步"
                : "等待向量索引追平"}
          </div>
        </div>
      </div>

      {/* Dynamic-Family Distribution */}
      <section className="surface-panel" aria-label={`${polymerFamilies.length} 材料家族覆盖分布`}>
        <div className="section-head">
          <div className="section-title">
            <span>{polymerFamilies.length} 材料家族覆盖分布</span>
            <span className="section-note">
              {selectedFamily
                ? `已选家族：${selectedFamily}（再次点击取消）`
                : "点击任意家族联动筛选下方目录"}
            </span>
          </div>
        </div>

        {showSplitFamilies ? (
          <>
            <div className="fam-active-grid">
              {activeFamilies.map((fam) => {
                const active = selectedFamily === fam.polymer_family;
                const widthPct = Math.max(6, Math.round((fam.document_count / maxDocCount) * 100));
                return (
                  <button
                    key={fam.polymer_family}
                    type="button"
                    className={`fam-btn${active ? " is-active" : ""}`}
                    aria-pressed={active}
                    onClick={() => {
                      setSelectedFamily(active ? "" : fam.polymer_family);
                      setOffset(0);
                    }}
                    title={`${fam.polymer_family} · ${formatPolymerFamilyLabel(fam.polymer_family)}`}
                  >
                    <div className="fam-top">
                      <span className="fam-code mono">{fam.polymer_family}</span>
                      <span className="fam-count mono">{fam.document_count} 篇</span>
                    </div>
                    <div className="bar-bg">
                      <div className="bar-fg" style={{ width: `${widthPct}%` }} />
                    </div>
                    <div className="fam-sub mono">
                      牌号 {fam.grade_count} · 物性 {fam.searchable_property_count}
                    </div>
                  </button>
                );
              })}
            </div>

            {emptyFamilies.length > 0 ? (
              <div className="fam-empty-strip" aria-label="暂未入库家族">
                <span className="fam-empty-label">
                  暂未入库家族（{emptyFamilies.length} 族 · 0 篇）：
                </span>
                <div className="fam-empty-chips">
                  {emptyFamilies.map((fam) => {
                    const active = selectedFamily === fam.polymer_family;
                    return (
                      <button
                        key={fam.polymer_family}
                        type="button"
                        className={`fam-empty-chip mono${active ? " is-active" : ""}`}
                        aria-pressed={active}
                        onClick={() => {
                          setSelectedFamily(active ? "" : fam.polymer_family);
                          setOffset(0);
                        }}
                        title={`${fam.polymer_family} · ${formatPolymerFamilyLabel(fam.polymer_family)}（0 篇）`}
                      >
                        {fam.polymer_family} · 0
                      </button>
                    );
                  })}
                </div>
              </div>
            ) : null}
          </>
        ) : (
          <div className="fam-grid">
            {fullFamilyList.map((fam) => {
              const active = selectedFamily === fam.polymer_family;
              const widthPct =
                fam.document_count > 0
                  ? Math.max(6, Math.round((fam.document_count / maxDocCount) * 100))
                  : 0;
              return (
                <button
                  key={fam.polymer_family}
                  type="button"
                  className={`fam-btn${active ? " is-active" : ""}`}
                  aria-pressed={active}
                  onClick={() => {
                    setSelectedFamily(active ? "" : fam.polymer_family);
                    setOffset(0);
                  }}
                  title={`${fam.polymer_family} · ${formatPolymerFamilyLabel(fam.polymer_family)}`}
                >
                  <div className="fam-top">
                    <span className="fam-code mono">{fam.polymer_family}</span>
                    <span className="fam-count mono">
                      {overviewFailed ? "—" : overviewPending ? "…" : `${fam.document_count} 篇`}
                    </span>
                  </div>
                  <div className="bar-bg">
                    <div className="bar-fg" style={{ width: `${widthPct}%` }} />
                  </div>
                  <div className="fam-sub mono">
                    {overviewFailed
                      ? "分布未加载"
                      : overviewPending
                        ? "加载中…"
                        : `牌号 ${fam.grade_count} · 物性 ${fam.searchable_property_count}`}
                  </div>
                </button>
              );
            })}
          </div>
        )}
      </section>

      {/* Online TDS / Literature PDF Upload Panel */}
      <div style={{ marginTop: 18 }}>
        <PdfUploadPanel
          title="在线上传 TDS / 文献 PDF 解析入库"
          onCompleted={() => {
            void refreshCatalogOverview();
            void fetchList();
          }}
        />
      </div>

      {/* Catalog List */}
      <section className="surface-panel" aria-label="目录列表">
        <div className="section-head">
          <div className="tabs" role="tablist" aria-label="目录类型切换">
            <button
              type="button"
              role="tab"
              aria-selected={tab === "docs"}
              className={`tab${tab === "docs" ? " is-active" : ""}`}
              onClick={() => {
                if (tab !== "docs") {
                  setTab("docs");
                  setSearchInput("");
                  setAppliedSearch("");
                  setManufacturerInput("");
                  setAppliedManufacturer("");
                  setGradeSourceFilter("all");
                  setOffset(0);
                }
              }}
            >
              文档目录
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={tab === "grades"}
              className={`tab${tab === "grades" ? " is-active" : ""}`}
              onClick={() => {
                if (tab !== "grades") {
                  setTab("grades");
                  setSearchInput("");
                  setAppliedSearch("");
                  setDocType("");
                  setOffset(0);
                }
              }}
            >
              牌号目录
            </button>
          </div>
          <span className="section-note mono">
            {selectedFamily ? `当前家族: ${selectedFamily}` : "全部家族"}
          </span>
        </div>

        <form
          className="filter-bar"
          onSubmit={(e) => {
            e.preventDefault();
            setAppliedSearch(searchInput.trim());
            setAppliedManufacturer(manufacturerInput.trim());
            setOffset(0);
          }}
        >
          <input
            className="input"
            style={{ flex: "1 1 220px", maxWidth: 320 }}
            placeholder={tab === "docs" ? "搜索文件名 / doc_id…" : "搜索牌号名称…"}
            aria-label={tab === "docs" ? "搜索文档" : "搜索牌号"}
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
          />

          {tab === "docs" ? (
            <select
              className="select"
              aria-label="按文档类型筛选"
              value={docType}
              onChange={(e) => {
                setDocType(e.target.value);
                setOffset(0);
              }}
            >
              <option value="">全部文档类型</option>
              {DOC_TYPES.map((dt) => (
                <option key={dt.value} value={dt.value}>
                  {dt.value} · {dt.label}
                </option>
              ))}
            </select>
          ) : (
            <>
              <input
                className="input"
                style={{ minWidth: 245 }}
                list="catalog-manufacturer-suggestions"
                placeholder="厂商关键词（如 BASF / Celanese）"
                aria-label="按厂商筛选"
                value={manufacturerInput}
                onChange={(e) => setManufacturerInput(e.target.value)}
              />
              <datalist id="catalog-manufacturer-suggestions">
                {manufacturerSuggestions.map((m) => (
                  <option key={m} value={m} />
                ))}
              </datalist>
              <select
                className="select"
                aria-label="按牌号来源筛选"
                value={gradeSourceFilter}
                onChange={(e) => {
                  setGradeSourceFilter(e.target.value as GradeSourceFilter);
                  setOffset(0);
                }}
              >
                <option value="all">全部牌号</option>
                <option value="commercial">商业 TDS 牌号（有厂商）</option>
                <option value="lab">论文试样（无厂商）</option>
              </select>
            </>
          )}

          <button type="submit" className="btn btn-primary">
            筛选
          </button>

          {/* UX-P2-14: Never show duplicate reset buttons; empty state provides the contextual reset when list is empty */}
          {hasActiveFilters && !isEmptyList ? (
            <button type="button" className="btn btn-ghost" onClick={resetAllFilters}>
              重置
            </button>
          ) : null}
        </form>

        {tab === "grades" && gradeSourceFilter !== "all" && !loading && !error && total > 0 ? (
          <div className="section-note" style={{ marginBottom: 10 }} role="status">
            全库按来源筛选：共匹配 {total} 条（{gradeSourceFilter === "commercial" ? "仅商业 TDS 牌号" : "仅论文试样"}）
          </div>
        ) : null}

        {!authMeLoading && !canWrite ? (
          <div className="callout callout-warn" role="status" style={{ marginBottom: 12 }}>
            <div className="callout-title">
              <IconAlert size={14} />
              <span>当前账号为只读权限（reader），已禁用文档下架与上传操作。</span>
            </div>
          </div>
        ) : null}

        {retireOutcome ? (
          <div
            className={`callout ${
              retireOutcome.warnings && retireOutcome.warnings.length > 0
                ? "callout-warn"
                : "callout-ok"
            }`}
            role="status"
            style={{ marginBottom: 12 }}
          >
            <div className="callout-head">
              <div className="callout-title">
                {retireOutcome.warnings && retireOutcome.warnings.length > 0 ? (
                  <IconAlert size={14} />
                ) : (
                  <IconCheck size={14} />
                )}
                <span>
                  文档 <strong className="mono">{retireOutcome.doc_id}</strong>{" "}
                  {retireOutcome.already_retired
                    ? "此前已处于下架态（already_retired，零重复入队）"
                    : "已下架"}
                  （停用解析块 {retireOutcome.blocks_deactivated} · 替代物性{" "}
                  {retireOutcome.properties_superseded} · 忽略审核单{" "}
                  {retireOutcome.reviews_dismissed} · Outbox {retireOutcome.outbox_enqueued} ·{" "}
                  同步向量 {retireOutcome.synced_chunks}）
                </span>
              </div>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => setRetireOutcome(null)}
                aria-label="关闭下架提示"
              >
                <IconX size={12} />
              </button>
            </div>
            {retireOutcome.warnings && retireOutcome.warnings.length > 0 ? (
              <div className="section-note" style={{ marginTop: 6 }}>
                警告：{retireOutcome.warnings.join("；")}
              </div>
            ) : null}
          </div>
        ) : null}

        {loading ? (
          <div className="loading-box" role="status">
            <span className="pulse-ring" aria-hidden="true" />
            <span>正在加载目录数据…</span>
          </div>
        ) : null}

        {!loading && error ? (
          <FourElementCallout
            error={error}
            onRetry={() => void fetchList()}
            onOpenCredentials={openCredentialModal}
          />
        ) : null}

        {!loading && !error && tab === "docs" ? (
          docItems.length === 0 ? (
            <div className="empty-state" role="status">
              <div className="empty-state-title">当前条件下未找到匹配文档</div>
              <div className="empty-state-desc">
                请尝试清除材料族、文档类型或关键词筛选条件。
              </div>
              {hasActiveFilters ? (
                <button type="button" className="btn btn-sm" onClick={resetAllFilters}>
                  重置筛选条件
                </button>
              ) : null}
            </div>
          ) : (
            <div className="table-frame">
              <table>
                <thead>
                  <tr>
                    <th title="doc_id">文件名 / 文档编号</th>
                    <th>类型 / 家族</th>
                    <th>版次</th>
                    <th>解析状态</th>
                    <th className="num">活跃块</th>
                    <th className="num">放行物性</th>
                    <th>入库时间</th>
                    <th className="num">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {docItems.map((doc) => (
                    <tr key={doc.doc_id}>
                      <td>
                        <div style={{ fontWeight: 600 }} title={doc.file_name ?? doc.doc_id}>
                          {shortenFileName(doc.file_name ?? doc.doc_id, 30)}
                        </div>
                        <div className="section-note mono" title={doc.doc_id}>
                          {doc.doc_id}
                        </div>
                      </td>
                      <td>
                        <div className="cond-line" style={{ flexWrap: "nowrap" }}>
                          <span className="cond-tag mono">{doc.doc_type}</span>
                          <span className="cond-tag mono">{doc.polymer_family}</span>
                        </div>
                      </td>
                      <td>
                        <span className="mono">{doc.doc_revision}</span>
                        {doc.is_latest_revision ? (
                          <span className="pill pill-ok" style={{ marginLeft: 6 }}>
                            最新
                          </span>
                        ) : null}
                      </td>
                      <td title={doc.parse_status}>{formatParseStatus(doc.parse_status)}</td>
                      <td className="num mono">{doc.active_block_count}</td>
                      <td className="num mono">{doc.searchable_property_count}</td>
                      <td className="mono" style={{ fontSize: 12, whiteSpace: "nowrap" }}>
                        {formatDateTime(doc.created_at)}
                      </td>
                      <td className="num">
                        <div style={{ display: "inline-flex", gap: 10, alignItems: "center", whiteSpace: "nowrap" }}>
                          <button
                            type="button"
                            className="link-action"
                            onClick={() => openRevisionModal(doc.doc_id)}
                          >
                            版次审计
                          </button>
                          <button
                            type="button"
                            className="link-action link-action-danger"
                            disabled={!canWrite}
                            title={!canWrite ? "只读角色 (reader) 无法下架文档" : `下架文档 ${doc.doc_id}`}
                            onClick={() => {
                              setRetireError(null);
                              setRetireSync(true);
                              setRetireTarget(doc);
                            }}
                          >
                            下架文档
                          </button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )
        ) : null}

        {!loading && !error && tab === "grades" ? (
          gradeItems.length === 0 ? (
            <div className="empty-state" role="status">
              <div className="empty-state-title">当前条件下未找到匹配牌号</div>
              <div className="empty-state-desc">
                请尝试清除材料族、厂商或牌号关键词筛选条件。
              </div>
              {hasActiveFilters ? (
                <button type="button" className="btn btn-sm" onClick={resetAllFilters}>
                  重置筛选条件
                </button>
              ) : null}
            </div>
          ) : displayedGrades.length === 0 ? (
            <div className="empty-state" role="status">
              <div className="empty-state-title">当前页无匹配来源类型的牌号</div>
              <div className="empty-state-desc">
                本页共返回 {gradeItems.length} 条记录，但按当前来源筛选后为空。可切换回“全部牌号”查看。
              </div>
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => setGradeSourceFilter("all")}
              >
                查看全部牌号
              </button>
            </div>
          ) : (
            <div className="table-frame">
              <table>
                <thead>
                  <tr>
                    <th>标准牌号</th>
                    <th>家族</th>
                    <th>厂商</th>
                    <th>基料 / 色号</th>
                    <th className="num">关联文档</th>
                    <th className="num">放行物性</th>
                    <th className="num">操作</th>
                  </tr>
                </thead>
                <tbody>
                  {displayedGrades.map((grade) => (
                    <tr key={grade.grade_id}>
                      <td>
                        <div style={{ fontWeight: 600 }} title={grade.canonical_grade}>
                          {grade.canonical_grade}
                        </div>
                        <div className="section-note mono" title={grade.grade_id}>
                          {grade.grade_id}
                        </div>
                      </td>
                      <td>
                        <span className="cond-tag mono">{grade.polymer_family}</span>
                      </td>
                      <td title={grade.manufacturer ?? undefined}>{grade.manufacturer ?? "—"}</td>
                      <td className="mono" style={{ fontSize: 12 }}>
                        {grade.base_grade_code ?? "—"}
                        {grade.color_variant_code ? ` / ${grade.color_variant_code}` : ""}
                      </td>
                      <td className="num mono">{grade.document_count}</td>
                      <td className="num mono">{grade.searchable_property_count}</td>
                      <td className="num">
                        <button
                          type="button"
                          className="link-action"
                          onClick={() =>
                            navigate(
                              `/explorer?grade=${encodeURIComponent(grade.canonical_grade)}`,
                              {
                                state: {
                                  prefillGrade: grade.canonical_grade,
                                  prefillFamily: grade.polymer_family,
                                },
                              },
                            )
                          }
                        >
                          筛选此牌号 →
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )
        ) : null}

        {!loading && !error && total > 0 ? (
          <div className="pagination-bar">
            <span className="mono">
              显示第 {startRange}–{endRange} 条，共 {total} 条
            </span>
            <div style={{ display: "flex", gap: 6 }}>
              <button
                type="button"
                className="btn btn-sm"
                disabled={offset <= 0}
                onClick={() => setOffset((prev) => Math.max(0, prev - PAGE_LIMIT))}
              >
                上一页
              </button>
              <button
                type="button"
                className="btn btn-sm"
                disabled={offset + PAGE_LIMIT >= total}
                onClick={() => setOffset((prev) => prev + PAGE_LIMIT)}
              >
                下一页
              </button>
            </div>
          </div>
        ) : null}
      </section>

      {retireTarget ? (
        <div
          className="modal-scrim"
          onClick={(e) => {
            if (e.target === e.currentTarget && !retiring) setRetireTarget(null);
          }}
        >
          <div
            className="modal-box"
            role="alertdialog"
            aria-modal="true"
            aria-labelledby="retire-doc-title"
          >
            <div className="modal-head">
              <div>
                <h2 className="modal-title" id="retire-doc-title">
                  确认下架文档
                </h2>
                <p className="section-note" style={{ margin: "6px 0 0" }}>
                  下架操作将停用该文档在作用域 <span className="mono">{scope}</span> 下的活跃解析块、将关联物性标记为已替代，并关闭关联的待复核单。
                </p>
              </div>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                disabled={retiring}
                onClick={() => setRetireTarget(null)}
                aria-label="关闭下架确认弹窗"
              >
                <IconX size={13} />
              </button>
            </div>

            <div className="kv-grid" style={{ marginBottom: 14 }}>
              <span className="kv-k">文件名</span>
              <span className="kv-v">{retireTarget.file_name ?? retireTarget.doc_id}</span>
              <span className="kv-k">文档编号</span>
              <span className="kv-v mono">{retireTarget.doc_id}</span>
              <span className="kv-k">活跃解析块</span>
              <span className="kv-v mono">{retireTarget.active_block_count}</span>
              <span className="kv-k">放行物性数</span>
              <span className="kv-v mono">{retireTarget.searchable_property_count}</span>
            </div>

            <label className="switch-inline" style={{ marginBottom: 14 }}>
              <input
                type="checkbox"
                checked={retireSync}
                disabled={retiring}
                onChange={(e) => setRetireSync(e.target.checked)}
              />
              <span>下架后立即同步向量库（sync=true）</span>
            </label>

            {retireError ? (
              <div style={{ marginBottom: 12 }}>
                <FourElementCallout
                  error={retireError}
                  compact
                  onOpenCredentials={openCredentialModal}
                />
              </div>
            ) : null}

            <div className="modal-foot">
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                disabled={retiring}
                onClick={() => setRetireTarget(null)}
              >
                取消
              </button>
              <button
                type="button"
                className="btn btn-sm btn-danger"
                disabled={retiring}
                onClick={() => void handleConfirmRetire()}
              >
                {retiring ? "下架中…" : "确认下架文档"}
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </main>
  );
};
