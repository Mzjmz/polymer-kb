import React from "react";
import type { EvidenceTarget, GatedPropertyFact } from "../api/types";
import { formatConditionTags, formatFactValue, formatPropertyLabel } from "../utils/format";

interface PropertyFactTableProps {
  facts: GatedPropertyFact[];
  onInspect: (target: EvidenceTarget) => void;
  showBucketMeta?: boolean;
}

export const PropertyFactTable: React.FC<PropertyFactTableProps> = ({ facts, onInspect }) => {
  if (!facts || facts.length === 0) return null;

  return (
    <div className="table-frame">
      <table>
        <thead>
          <tr>
            <th>牌号 / 厂商</th>
            <th>标准物性</th>
            <th className="num">放行数值</th>
            <th>角色</th>
            <th>测试条件</th>
            <th>确定性 / 信任</th>
            <th className="num">溯源</th>
          </tr>
        </thead>
        <tbody>
          {facts.map((fact) => {
            const val = formatFactValue(fact);
            const condTags = formatConditionTags(fact.conditions);
            const isStrict = fact.match_certainty === "strict_guaranteed";
            return (
              <tr key={`${fact.prop_id}-${fact.predicate_idx}`}>
                <td>
                  <div style={{ fontWeight: 620 }}>{fact.canonical_grade}</div>
                  <div className="section-note">
                    {fact.polymer_family}
                    {fact.manufacturer ? ` · ${fact.manufacturer}` : ""}
                  </div>
                </td>
                <td>
                  <div>{formatPropertyLabel(fact.property_name_std)}</div>
                  <div className="section-note mono">{fact.property_name_std}</div>
                </td>
                <td className="num">
                  <span className="val-num mono">{val.display}</span>
                  {val.unit ? <span className="val-unit mono">{val.unit}</span> : null}
                  {fact.is_approximate ? (
                    <div className="section-note">约值 (≈)</div>
                  ) : null}
                </td>
                <td>
                  <span className="cond-tag mono">{fact.value_role}</span>
                </td>
                <td>
                  <div className="cond-line">
                    {condTags.length > 0 ? (
                      condTags.map((tag, idx) => (
                        <span className="cond-tag" key={`${tag}-${idx}`}>
                          {tag}
                        </span>
                      ))
                    ) : (
                      <span className="section-note">未标注条件</span>
                    )}
                  </div>
                </td>
                <td>
                  <div className="cond-line">
                    <span className={`pill ${isStrict ? "pill-ok" : "pill-warn"}`}>
                      <span className={`dot ${isStrict ? "dot-ok" : "dot-warn"}`} aria-hidden="true" />
                      <span>{isStrict ? "严格保证" : "区间重叠"}</span>
                    </span>
                    <span className="pill pill-subtle mono">
                      {fact.trust_level === "expert_verified" ? "专家核验" : "模型抽取"}
                    </span>
                  </div>
                </td>
                <td className="num">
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
