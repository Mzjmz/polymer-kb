import type { GatedPropertyFact } from "../api/types";
import { dedupeGatedFacts, formatConditionTagItems } from "./conditions";
import { formatFactValue, formatPropertyLabel } from "./format";

export interface ComparisonMatrixCell {
  display: string;
  value: string;
  unit: string;
  conditions: string;
  citation: string;
}

export interface ComparisonMatrixRow {
  gradeKey: string;
  gradeId: string;
  canonicalGrade: string;
  manufacturer: string;
  polymerFamily: string;
  isPareto: boolean;
  cells: Record<string, ComparisonMatrixCell>;
  citations: string[];
}

export interface GradeComparisonMatrix {
  properties: Array<{ propertyNameStd: string; label: string }>;
  rows: ComparisonMatrixRow[];
}

const FORMULA_INJECTION_PREFIX_RE = /^(?:[\t\r\n]|[\s\u00A0]*[=+\-@])/;
const XML_1_0_ILLEGAL_CONTROL_RE = /[\x00-\x08\x0B\x0C\x0E-\x1F]/g;

/**
 * Neutralize CSV/Excel formula injection (OWASP CWE-1236) by prefixing cells
 * beginning with TAB/CR/LF or leading whitespace/NBSP followed by =, +, -, or @
 * with a leading single quote.
 */
export function sanitizeSpreadsheetCell(raw: string | number | boolean | null | undefined): string {
  if (raw === null || raw === undefined) return "";
  const str = String(raw);
  if (!str) return "";
  return FORMULA_INJECTION_PREFIX_RE.test(str) ? `'${str}` : str;
}

function escapeCsvCell(raw: string | number | boolean | null | undefined): string {
  const safe = sanitizeSpreadsheetCell(raw);
  if (/[",\r\n]/.test(safe)) {
    return `"${safe.replace(/"/g, '""')}"`;
  }
  return safe;
}

function escapeXml(raw: string): string {
  return raw
    .replace(XML_1_0_ILLEGAL_CONTROL_RE, "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&apos;");
}

function formatCitationRef(fact: GatedPropertyFact): string {
  const pagePart = fact.citation.evidence_page !== null ? ` p.${fact.citation.evidence_page}` : "";
  return `${fact.doc_id} (${fact.block_id}${pagePart})`;
}

export function buildGradeComparisonMatrix(
  facts: GatedPropertyFact[],
  paretoGradeIds?: string[] | null,
): GradeComparisonMatrix {
  const deduped = dedupeGatedFacts(facts);
  const paretoSet = new Set(paretoGradeIds ?? []);

  const propOrder: string[] = [];
  const propSeen = new Set<string>();
  const rowMap = new Map<string, ComparisonMatrixRow>();

  for (const fact of deduped) {
    if (!propSeen.has(fact.property_name_std)) {
      propSeen.add(fact.property_name_std);
      propOrder.push(fact.property_name_std);
    }

    const gradeKey = `${fact.canonical_grade}||${fact.manufacturer ?? ""}||${fact.polymer_family}`;
    let row = rowMap.get(gradeKey);
    if (!row) {
      row = {
        gradeKey,
        gradeId: fact.grade_id,
        canonicalGrade: fact.canonical_grade,
        manufacturer: fact.manufacturer ?? "",
        polymerFamily: fact.polymer_family,
        isPareto: paretoSet.has(fact.grade_id),
        cells: {},
        citations: [],
      };
      rowMap.set(gradeKey, row);
    } else if (paretoSet.has(fact.grade_id)) {
      row.isPareto = true;
    }

    const formattedVal = formatFactValue(fact);
    const valStr = formattedVal.unit
      ? `${formattedVal.display} ${formattedVal.unit}`
      : formattedVal.display;
    const condTags = formatConditionTagItems(fact.conditions).map((t) => t.label);
    const condStr = condTags.join("; ");
    const citeStr = formatCitationRef(fact);
    const display = condStr ? `${valStr} [${condStr}]` : valStr;

    const existingCell = row.cells[fact.property_name_std];
    if (existingCell) {
      if (!existingCell.display.includes(display)) {
        existingCell.display = `${existingCell.display} / ${display}`;
        existingCell.value = `${existingCell.value} / ${formattedVal.display}`;
        existingCell.conditions = [existingCell.conditions, condStr].filter(Boolean).join(" | ");
        existingCell.citation = [existingCell.citation, citeStr].filter(Boolean).join("; ");
      }
    } else {
      row.cells[fact.property_name_std] = {
        display,
        value: formattedVal.display,
        unit: formattedVal.unit,
        conditions: condStr,
        citation: citeStr,
      };
    }

    if (!row.citations.includes(citeStr)) {
      row.citations.push(citeStr);
    }
  }

  const rows = Array.from(rowMap.values()).sort((a, b) => {
    if (a.isPareto !== b.isPareto) return a.isPareto ? -1 : 1;
    return a.canonicalGrade.localeCompare(b.canonicalGrade, "zh-CN");
  });

  const properties = propOrder.map((prop) => ({
    propertyNameStd: prop,
    label: formatPropertyLabel(prop),
  }));

  return { properties, rows };
}

export function serializeComparisonCsv(
  facts: GatedPropertyFact[],
  paretoGradeIds?: string[] | null,
): string {
  const matrix = buildGradeComparisonMatrix(facts, paretoGradeIds);
  const headers = [
    "牌号",
    "厂商",
    "材料家族",
    "Pareto 最优",
    ...matrix.properties.map((p) => `${p.label} (${p.propertyNameStd})`),
    "溯源文档",
  ];

  const lines: string[] = [headers.map(escapeCsvCell).join(",")];
  for (const row of matrix.rows) {
    const cols: string[] = [
      row.canonicalGrade,
      row.manufacturer || "—",
      row.polymerFamily,
      row.isPareto ? "是" : "否",
      ...matrix.properties.map((p) => row.cells[p.propertyNameStd]?.display ?? ""),
      row.citations.join("; "),
    ];
    lines.push(cols.map(escapeCsvCell).join(","));
  }
  return `\uFEFF${lines.join("\r\n")}\r\n`;
}

export function serializeComparisonExcelXml(
  facts: GatedPropertyFact[],
  paretoGradeIds?: string[] | null,
): string {
  const matrix = buildGradeComparisonMatrix(facts, paretoGradeIds);
  const deduped = dedupeGatedFacts(facts);

  const renderCell = (val: string, styleId?: string): string => {
    const safe = escapeXml(sanitizeSpreadsheetCell(val));
    const styleAttr = styleId ? ` ss:StyleID="${styleId}"` : "";
    return `<Cell${styleAttr}><Data ss:Type="String">${safe}</Data></Cell>`;
  };

  const matrixHeaders = [
    "牌号",
    "厂商",
    "材料家族",
    "Pareto 最优",
    ...matrix.properties.map((p) => `${p.label} (${p.propertyNameStd})`),
    "溯源文档",
  ];

  const matrixRowsXml = [
    `<Row>${matrixHeaders.map((h) => renderCell(h, "Header")).join("")}</Row>`,
    ...matrix.rows.map((row) => {
      const cols = [
        row.canonicalGrade,
        row.manufacturer || "—",
        row.polymerFamily,
        row.isPareto ? "Pareto 最优" : "",
        ...matrix.properties.map((p) => row.cells[p.propertyNameStd]?.display ?? ""),
        row.citations.join("; "),
      ];
      return `<Row>${cols.map((c, idx) => renderCell(c, idx === 3 && row.isPareto ? "Pareto" : undefined)).join("")}</Row>`;
    }),
  ].join("");

  const detailHeaders = [
    "牌号",
    "厂商",
    "材料家族",
    "标准物性",
    "放行数值",
    "单位",
    "数值角色",
    "测试条件",
    "确定性",
    "信任等级",
    "文档编号",
    "证据块编号",
    "页码",
  ];

  const detailRowsXml = [
    `<Row>${detailHeaders.map((h) => renderCell(h, "Header")).join("")}</Row>`,
    ...deduped.map((fact) => {
      const formatted = formatFactValue(fact);
      const condStr = formatConditionTagItems(fact.conditions)
        .map((t) => t.label)
        .join("; ");
      const cols = [
        fact.canonical_grade,
        fact.manufacturer ?? "",
        fact.polymer_family,
        `${formatPropertyLabel(fact.property_name_std)} (${fact.property_name_std})`,
        formatted.display,
        formatted.unit,
        fact.value_role,
        condStr,
        fact.match_certainty,
        fact.trust_level,
        fact.doc_id,
        fact.block_id,
        fact.citation.evidence_page !== null ? String(fact.citation.evidence_page) : "",
      ];
      return `<Row>${cols.map((c) => renderCell(c)).join("")}</Row>`;
    }),
  ].join("");

  return [
    '<?xml version="1.0" encoding="UTF-8"?>',
    '<?mso-application progid="Excel.Sheet"?>',
    '<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet"',
    ' xmlns:o="urn:schemas-microsoft-com:office:office"',
    ' xmlns:x="urn:schemas-microsoft-com:office:excel"',
    ' xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet">',
    "<Styles>",
    '<Style ss:ID="Header"><Font ss:Bold="1"/><Interior ss:Color="#F2F1EE" ss:Pattern="Solid"/></Style>',
    '<Style ss:ID="Pareto"><Font ss:Bold="1" ss:Color="#0A7452"/></Style>',
    "</Styles>",
    `<Worksheet ss:Name="牌号对比矩阵"><Table>${matrixRowsXml}</Table></Worksheet>`,
    `<Worksheet ss:Name="放行物性明细"><Table>${detailRowsXml}</Table></Worksheet>`,
    "</Workbook>",
  ].join("\n");
}

function triggerBlobDownload(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  anchor.style.display = "none";
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function defaultExportStamp(): string {
  const now = new Date();
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}_${pad(now.getHours())}${pad(now.getMinutes())}`;
}

export function downloadComparisonCsv(
  facts: GatedPropertyFact[],
  paretoGradeIds?: string[] | null,
  filename?: string,
): void {
  const csv = serializeComparisonCsv(facts, paretoGradeIds);
  const blob = new Blob([csv], { type: "text/csv;charset=utf-8" });
  triggerBlobDownload(blob, filename || `polymer_kb_compare_${defaultExportStamp()}.csv`);
}

export function downloadComparisonExcelXml(
  facts: GatedPropertyFact[],
  paretoGradeIds?: string[] | null,
  filename?: string,
): void {
  const xml = serializeComparisonExcelXml(facts, paretoGradeIds);
  const blob = new Blob([xml], { type: "application/vnd.ms-excel;charset=utf-8" });
  triggerBlobDownload(blob, filename || `polymer_kb_compare_${defaultExportStamp()}.xls`);
}
