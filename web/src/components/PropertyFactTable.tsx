import React, { useMemo, useState } from "react";
import type { ConditionBucketGroup, EvidenceTarget, GatedPropertyFact } from "../api/types";
import {
  analyzeMultiConditionDiffs,
  dedupeGatedFacts,
  formatConditionTagItems,
  makeConditionGroupKey,
  ownLookup,
} from "../utils/conditions";
import { VALUE_ROLE_LABELS } from "../utils/constants";
import {
  formatFactValue,
  formatPropertyLabel,
  getFactNumericValue,
} from "../utils/format";

export type FactSortKey = "value" | "grade" | "condition";
export type SortDir = "asc" | "desc";

export interface PropertyFactTableProps {
  facts: GatedPropertyFact[];
  buckets?: ConditionBucketGroup[] | null;
  paretoGradeIds?: string[] | null;
  onInspect: (target: EvidenceTarget) => void;
  showBucketMeta?: boolean;
  sortable?: boolean;
  defaultSortKey?: FactSortKey | null;
  defaultSortDir?: SortDir;
}

function conditionRank(state: string | null | undefined): number {
  if (state === "dry") return 0;
  if (state === "conditioned") return 1;
  if (state === "unspecified") return 2;
  return 3;
}

export const PropertyFactTable: React.FC<PropertyFactTableProps> = ({
  facts,
  buckets,
  paretoGradeIds,
  onInspect,
  sortable = false,
  defaultSortKey = null,
  defaultSortDir = "desc",
}) => {
  const [sortKey, setSortKey] = useState<FactSortKey | null>(defaultSortKey);
  const [sortDir, setSortDir] = useState<SortDir>(defaultSortDir);

  const dedupedFacts = useMemo(() => dedupeGatedFacts(facts), [facts]);
  const paretoSet = useMemo(() => new Set(paretoGradeIds ?? []), [paretoGradeIds]);

  const diffDimsByGroup = useMemo(() => {
    const diffs = analyzeMultiConditionDiffs({ buckets, facts: dedupedFacts });
    return new Map(diffs.map((d) => [d.groupKey, d.diffDimensions]));
  }, [buckets, dedupedFacts]);

  const toggleSort = (key: FactSortKey) => {
    if (!sortable) return;
    if (sortKey === key) {
      setSortDir((prev) => (prev === "asc" ? "desc" : "asc"));
    } else {
      setSortKey(key);
      setSortDir(key === "value" ? "desc" : "asc");
    }
  };

  const sortedFacts = useMemo(() => {
    if (!sortable || !sortKey) return dedupedFacts;
    const copy = [...dedupedFacts];
    copy.sort((a, b) => {
      if (sortKey === "value") {
        const av = getFactNumericValue(a);
        const bv = getFactNumericValue(b);
        if (av === null && bv === null) return 0;
        if (av === null) return 1;
        if (bv === null) return -1;
        return sortDir === "asc" ? av - bv : bv - av;
      }
      if (sortKey === "grade") {
        const cmp = a.canonical_grade.localeCompare(b.canonical_grade, "zh-CN");
        return sortDir === "asc" ? cmp : -cmp;
      }
      const cr = conditionRank(a.conditions.condition_state) - conditionRank(b.conditions.condition_state);
      return sortDir === "asc" ? cr : -cr;
    });
    return copy;
  }, [dedupedFacts, sortable, sortKey, sortDir]);

  if (dedupedFacts.length === 0) return null;

  const ariaSortFor = (key: FactSortKey): "ascending" | "descending" | "none" | undefined => {
    if (!sortable) return undefined;
    if (sortKey !== key) return "none";
    return sortDir === "asc" ? "ascending" : "descending";
  };

  const arrowFor = (key: FactSortKey): string => {
    if (sortKey !== key) return "⇅";
    return sortDir === "asc" ? "↑" : "↓";
  };

  return (
    <div className="table-frame">
      <table>
        <thead>
          <tr>
            <th style={{ minWidth: 165 }} aria-sort={ariaSortFor("grade")}>
              {sortable ? (
                <button type="button" className="sort-th-btn" onClick={() => toggleSort("grade")}>
                  <span>牌号 / 厂商</span>
                  <span className="sort-arrow" aria-hidden="true">
                    {arrowFor("grade")}
                  </span>
                </button>
              ) : (
                "牌号 / 厂商"
              )}
            </th>
            <th>标准物性</th>
            <th className="num" aria-sort={ariaSortFor("value")}>
              {sortable ? (
                <button
                  type="button"
                  className="sort-th-btn sort-th-btn-right"
                  onClick={() => toggleSort("value")}
                >
                  <span>放行数值</span>
                  <span className="sort-arrow" aria-hidden="true">
                    {arrowFor("value")}
                  </span>
                </button>
              ) : (
                "放行数值"
              )}
            </th>
            <th>角色</th>
            <th aria-sort={ariaSortFor("condition")}>
              {sortable ? (
                <button type="button" className="sort-th-btn" onClick={() => toggleSort("condition")}>
                  <span>测试条件</span>
                  <span className="sort-arrow" aria-hidden="true">
                    {arrowFor("condition")}
                  </span>
                </button>
              ) : (
                "测试条件"
              )}
            </th>
            <th>确定性 / 信任</th>
            <th className="num">溯源</th>
          </tr>
        </thead>
        <tbody>
          {sortedFacts.map((fact, rowIdx) => {
            const val = formatFactValue(fact);
            const diffDims = diffDimsByGroup.get(
              makeConditionGroupKey(fact.grade_id, fact.property_name_std, fact.canonical_grade),
            );
            const condTags = formatConditionTagItems(fact.conditions, diffDims);
            const isStrict = fact.match_certainty === "strict_guaranteed";
            const isPareto = paretoSet.has(fact.grade_id);
            const roleLabel = ownLookup(VALUE_ROLE_LABELS, fact.value_role) ?? fact.value_role;
            return (
              <tr key={fact.prop_id || `row-${rowIdx}`}>
                <td style={{ minWidth: 165 }}>
                  <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
                    <span style={{ fontWeight: 600 }}>{fact.canonical_grade}</span>
                    {isPareto ? (
                      <span
                        className="pill pill-ok pareto-badge"
                        title="多物性权衡 Pareto 最优前沿候选"
                      >
                        Pareto 最优
                      </span>
                    ) : null}
                  </div>
                  <div className="section-note">
                    {fact.polymer_family}
                    {fact.manufacturer ? ` · ${fact.manufacturer}` : ""}
                  </div>
                </td>
                <td style={{ whiteSpace: "nowrap" }}>
                  <div>{formatPropertyLabel(fact.property_name_std)}</div>
                  <div className="section-note mono">{fact.property_name_std}</div>
                </td>
                <td className="num" style={{ whiteSpace: "nowrap" }}>
                  <span className="val-num mono">{val.display}</span>
                  {val.unit ? <span className="val-unit mono">{val.unit}</span> : null}
                  {fact.is_approximate ? (
                    <div className="section-note">约值 (≈)</div>
                  ) : null}
                </td>
                <td style={{ whiteSpace: "nowrap" }}>
                  <span className="cond-tag" title={fact.value_role}>
                    {roleLabel}
                  </span>
                </td>
                <td>
                  <div className="cond-line">
                    {condTags.length > 0 ? (
                      condTags.map((tag, idx) => (
                        <span
                          className={tag.isDiff ? "cond-tag cond-tag-diff" : "cond-tag"}
                          title={tag.isDiff ? "同牌号同物性下该测试条件存在差异" : undefined}
                          key={`${tag.dimKey ?? "extra"}-${tag.label}-${idx}`}
                        >
                          {tag.label}
                        </span>
                      ))
                    ) : (
                      <span className="section-note">未标注条件</span>
                    )}
                  </div>
                </td>
                <td style={{ whiteSpace: "nowrap" }}>
                  <div className="cond-line" style={{ flexWrap: "nowrap" }}>
                    <span className={`pill ${isStrict ? "pill-ok" : "pill-warn"}`}>
                      <span className={`dot ${isStrict ? "dot-ok" : "dot-warn"}`} aria-hidden="true" />
                      <span>{isStrict ? "严格保证" : "区间重叠"}</span>
                    </span>
                    <span className="pill pill-subtle">
                      {fact.trust_level === "expert_verified" ? "专家核验" : "模型抽取"}
                    </span>
                  </div>
                </td>
                <td className="num" style={{ whiteSpace: "nowrap" }}>
                  <button
                    type="button"
                    className="link-action"
                    onClick={() =>
                      onInspect({
                        blockId: fact.block_id,
                        propId: fact.prop_id,
                        sourceRowIdx: fact.citation.source_row_idx,
                        sourceColIdx: fact.citation.source_col_idx,
                        titleHint: `${fact.canonical_grade} · ${formatPropertyLabel(fact.property_name_std)}`,
                      })
                    }
                  >
                    溯源 ↗
                  </button>
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
};
