import type { GatedPropertyFact } from "../api/types";
import { dedupeGatedFacts, formatConditionTagItems } from "./conditions";
import { formatDisplayUnit, formatFactValue, formatPropertyLabel } from "./format";

export interface ComparisonMatrixCell {
  display: string;
  entries: string[];
  value: string;
  unit: string;
  conditions: string;
  citation: string;
  numericValue?: number | null;
  siUnit?: string | null;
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

function getExactNumericScalar(fact: GatedPropertyFact): number | null {
  if (fact.enum_value_std || fact.property_name_std === "ul94_rating") return null;
  if (fact.is_approximate || fact.value_relation !== "exact") return null;
  if (
    typeof fact.si_lower === "number" &&
    typeof fact.si_upper === "number" &&
    Number.isFinite(fact.si_lower) &&
    Number.isFinite(fact.si_upper) &&
    fact.si_lower === fact.si_upper
  ) {
    return Object.is(fact.si_lower, -0) ? 0 : fact.si_lower;
  }
  return null;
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

    const exactNum = getExactNumericScalar(fact);
    const factSiUnit = formatDisplayUnit(fact.si_unit);
    const existingCell = row.cells[fact.property_name_std];
    if (existingCell) {
      if (!existingCell.entries.includes(display)) {
        existingCell.entries.push(display);
        existingCell.display = existingCell.entries.join(" / ");
        existingCell.value = `${existingCell.value} / ${formattedVal.display}`;
        existingCell.conditions = [existingCell.conditions, condStr].filter(Boolean).join(" | ");
        const existingCites = existingCell.citation
          .split("; ")
          .map((s) => s.trim())
          .filter(Boolean);
        if (!existingCites.includes(citeStr)) {
          existingCites.push(citeStr);
          existingCell.citation = existingCites.join("; ");
        }
        // Merged multi-value cells must not silently collapse to a single number.
        existingCell.numericValue = null;
        existingCell.siUnit = null;
      } else {
        const existingCites = existingCell.citation
          .split("; ")
          .map((s) => s.trim())
          .filter(Boolean);
        if (!existingCites.includes(citeStr)) {
          existingCites.push(citeStr);
          existingCell.citation = existingCites.join("; ");
        }
      }
    } else {
      row.cells[fact.property_name_std] = {
        display,
        entries: [display],
        value: formattedVal.display,
        unit: formattedVal.unit,
        conditions: condStr,
        citation: citeStr,
        numericValue: exactNum,
        siUnit: exactNum !== null ? factSiUnit : null,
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

/* --------------------------------------------------------------------------
 * Pure Zero-Dependency OOXML (.xlsx) Builder (Stored ZIP + IEEE CRC32)
 * -------------------------------------------------------------------------- */

const XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet";

const CRC32_TABLE = (() => {
  const table = new Uint32Array(256);
  for (let i = 0; i < 256; i += 1) {
    let c = i;
    for (let j = 0; j < 8; j += 1) {
      c = (c & 1) !== 0 ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    }
    table[i] = c >>> 0;
  }
  return table;
})();

export function crc32(data: Uint8Array): number {
  let crc = 0xffffffff;
  for (let i = 0; i < data.length; i += 1) {
    crc = CRC32_TABLE[(crc ^ data[i]) & 0xff] ^ (crc >>> 8);
  }
  return (crc ^ 0xffffffff) >>> 0;
}

function writeUint16LE(view: DataView, offset: number, val: number): void {
  view.setUint16(offset, val & 0xffff, true);
}

function writeUint32LE(view: DataView, offset: number, val: number): void {
  view.setUint32(offset, val >>> 0, true);
}

interface ZipEntry {
  name: string;
  data: Uint8Array;
}

function buildStoredZip(entries: ZipEntry[]): Uint8Array {
  const encoder = new TextEncoder();
  const prepared = entries.map((e) => {
    const nameBytes = encoder.encode(e.name);
    const checksum = crc32(e.data);
    return { nameBytes, data: e.data, checksum };
  });

  // DOS timestamp: 2026-01-01 00:00:00
  const dosTime = 0x0000;
  const dosDate = ((2026 - 1980) << 9) | (1 << 5) | 1;

  let localTotal = 0;
  let centralTotal = 0;
  for (const item of prepared) {
    localTotal += 30 + item.nameBytes.length + item.data.length;
    centralTotal += 46 + item.nameBytes.length;
  }
  const eocdSize = 22;
  const totalSize = localTotal + centralTotal + eocdSize;

  const out = new Uint8Array(totalSize);
  const view = new DataView(out.buffer);
  const offsets: number[] = [];

  let cursor = 0;
  for (const item of prepared) {
    offsets.push(cursor);
    writeUint32LE(view, cursor, 0x04034b50); // Local file header signature
    writeUint16LE(view, cursor + 4, 20); // Version needed
    writeUint16LE(view, cursor + 6, 0x0800); // UTF-8 flag
    writeUint16LE(view, cursor + 8, 0); // Stored (no compression)
    writeUint16LE(view, cursor + 10, dosTime);
    writeUint16LE(view, cursor + 12, dosDate);
    writeUint32LE(view, cursor + 14, item.checksum);
    writeUint32LE(view, cursor + 18, item.data.length);
    writeUint32LE(view, cursor + 22, item.data.length);
    writeUint16LE(view, cursor + 26, item.nameBytes.length);
    writeUint16LE(view, cursor + 28, 0); // Extra field length
    out.set(item.nameBytes, cursor + 30);
    out.set(item.data, cursor + 30 + item.nameBytes.length);
    cursor += 30 + item.nameBytes.length + item.data.length;
  }

  const centralStart = cursor;
  for (let i = 0; i < prepared.length; i += 1) {
    const item = prepared[i];
    writeUint32LE(view, cursor, 0x02014b50); // Central directory signature
    writeUint16LE(view, cursor + 4, 20); // Version made by
    writeUint16LE(view, cursor + 6, 20); // Version needed
    writeUint16LE(view, cursor + 8, 0x0800); // UTF-8 flag
    writeUint16LE(view, cursor + 10, 0); // Stored
    writeUint16LE(view, cursor + 12, dosTime);
    writeUint16LE(view, cursor + 14, dosDate);
    writeUint32LE(view, cursor + 16, item.checksum);
    writeUint32LE(view, cursor + 20, item.data.length);
    writeUint32LE(view, cursor + 24, item.data.length);
    writeUint16LE(view, cursor + 28, item.nameBytes.length);
    writeUint16LE(view, cursor + 30, 0); // Extra length
    writeUint16LE(view, cursor + 32, 0); // Comment length
    writeUint16LE(view, cursor + 34, 0); // Disk start
    writeUint16LE(view, cursor + 36, 0); // Internal attrs
    writeUint32LE(view, cursor + 38, 0); // External attrs
    writeUint32LE(view, cursor + 42, offsets[i]);
    out.set(item.nameBytes, cursor + 46);
    cursor += 46 + item.nameBytes.length;
  }

  const centralSize = cursor - centralStart;
  writeUint32LE(view, cursor, 0x06054b50); // EOCD signature
  writeUint16LE(view, cursor + 4, 0);
  writeUint16LE(view, cursor + 6, 0);
  writeUint16LE(view, cursor + 8, prepared.length);
  writeUint16LE(view, cursor + 10, prepared.length);
  writeUint32LE(view, cursor + 12, centralSize);
  writeUint32LE(view, cursor + 16, centralStart);
  writeUint16LE(view, cursor + 20, 0);

  return out;
}

function colIndexToLetter(idx: number): string {
  let n = idx + 1;
  let s = "";
  while (n > 0) {
    const rem = (n - 1) % 26;
    s = String.fromCharCode(65 + rem) + s;
    n = Math.floor((n - 1) / 26);
  }
  return s;
}

interface XlsxCellInput {
  value: string | number;
  styleId?: number;
}

function buildWorksheetXml(
  rows: Array<Array<XlsxCellInput>>,
): string {
  const rowXml = rows
    .map((cells, rowIdx) => {
      const rNum = rowIdx + 1;
      const cellXml = cells
        .map((cell, colIdx) => {
          const ref = `${colIndexToLetter(colIdx)}${rNum}`;
          const styleAttr = cell.styleId !== undefined ? ` s="${cell.styleId}"` : "";
          if (typeof cell.value === "number" && Number.isFinite(cell.value)) {
            const num = Object.is(cell.value, -0) ? 0 : cell.value;
            return `<c r="${ref}" t="n"${styleAttr}><v>${String(num)}</v></c>`;
          }
          const safe = escapeXml(sanitizeSpreadsheetCell(cell.value));
          return `<c r="${ref}" t="inlineStr"${styleAttr}><is><t xml:space="preserve">${safe}</t></is></c>`;
        })
        .join("");
      return `<row r="${rNum}">${cellXml}</row>`;
    })
    .join("");

  return [
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
    '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
    `<sheetData>${rowXml}</sheetData>`,
    "</worksheet>",
  ].join("");
}

export function buildComparisonXlsxBytes(
  facts: GatedPropertyFact[],
  paretoGradeIds?: string[] | null,
): Uint8Array {
  const encoder = new TextEncoder();
  const matrix = buildGradeComparisonMatrix(facts, paretoGradeIds);
  const deduped = dedupeGatedFacts(facts);

  // Determine a consistent SI unit per property column when scalar numeric cells are used.
  const propUniformUnit = new Map<string, string | null>();
  const propHasMixedText = new Map<string, boolean>();
  for (const p of matrix.properties) {
    const units = new Set<string>();
    let hasNumeric = false;
    let hasNonNumeric = false;
    for (const row of matrix.rows) {
      const cell = row.cells[p.propertyNameStd];
      if (!cell) continue;
      if (typeof cell.numericValue === "number" && Number.isFinite(cell.numericValue)) {
        hasNumeric = true;
        units.add(cell.siUnit ?? "");
      } else if (cell.entries.length > 0) {
        hasNonNumeric = true;
      }
    }
    if (hasNumeric && units.size === 1) {
      propUniformUnit.set(p.propertyNameStd, Array.from(units)[0]);
      propHasMixedText.set(p.propertyNameStd, hasNonNumeric);
    } else {
      propUniformUnit.set(p.propertyNameStd, null);
      propHasMixedText.set(p.propertyNameStd, false);
    }
  }

  const matrixHeaders = [
    "牌号",
    "厂商",
    "材料家族",
    "Pareto 最优",
    ...matrix.properties.map((p) => {
      const uniformUnit = propUniformUnit.get(p.propertyNameStd);
      const mixedNote = propHasMixedText.get(p.propertyNameStd)
        ? "（含多值/文本，统计请见明细表）"
        : "";
      if (uniformUnit === null || uniformUnit === undefined) {
        return `${p.label} (${p.propertyNameStd})`;
      }
      return uniformUnit
        ? `${p.label} (${p.propertyNameStd}) [${uniformUnit}]${mixedNote}`
        : `${p.label} (${p.propertyNameStd})${mixedNote}`;
    }),
    "测试条件摘要",
    "溯源文档",
  ];

  const sheet1Rows: Array<Array<XlsxCellInput>> = [
    matrixHeaders.map((h) => ({ value: h, styleId: 1 })),
    ...matrix.rows.map((row) => {
      const condSummary = matrix.properties
        .map((p) => {
          const cond = row.cells[p.propertyNameStd]?.conditions;
          return cond ? `${p.label}: ${cond}` : "";
        })
        .filter(Boolean)
        .join("; ");
      return [
        { value: row.canonicalGrade },
        { value: row.manufacturer || "—" },
        { value: row.polymerFamily },
        { value: row.isPareto ? "Pareto 最优" : "", styleId: row.isPareto ? 2 : 0 },
        ...matrix.properties.map((p): XlsxCellInput => {
          const cell = row.cells[p.propertyNameStd];
          if (!cell) return { value: "" };
          const uniformUnit = propUniformUnit.get(p.propertyNameStd);
          if (
            uniformUnit !== null &&
            typeof cell.numericValue === "number" &&
            Number.isFinite(cell.numericValue)
          ) {
            return { value: cell.numericValue };
          }
          return { value: cell.display };
        }),
        { value: condSummary },
        { value: row.citations.join("; ") },
      ];
    }),
  ];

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

  const sheet2Rows: Array<Array<XlsxCellInput>> = [
    detailHeaders.map((h) => ({ value: h, styleId: 1 })),
    ...deduped.map((fact) => {
      const formatted = formatFactValue(fact);
      const exactNum = getExactNumericScalar(fact);
      const hasConsistentSi = exactNum !== null && Boolean(fact.si_unit && fact.si_unit.trim());
      const valueCell: string | number = hasConsistentSi ? exactNum : formatted.display;
      const unitCell = hasConsistentSi ? formatDisplayUnit(fact.si_unit) : formatted.unit;
      const condStr = formatConditionTagItems(fact.conditions)
        .map((t) => t.label)
        .join("; ");
      const pageCell: string | number =
        typeof fact.citation.evidence_page === "number" &&
        Number.isFinite(fact.citation.evidence_page)
          ? fact.citation.evidence_page
          : "";
      return [
        { value: fact.canonical_grade },
        { value: fact.manufacturer ?? "" },
        { value: fact.polymer_family },
        { value: `${formatPropertyLabel(fact.property_name_std)} (${fact.property_name_std})` },
        { value: valueCell },
        { value: unitCell },
        { value: fact.value_role },
        { value: condStr },
        { value: fact.match_certainty },
        { value: fact.trust_level },
        { value: fact.doc_id },
        { value: fact.block_id },
        { value: pageCell },
      ];
    }),
  ];

  const contentTypesXml = [
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
    '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
    '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
    '<Default Extension="xml" ContentType="application/xml"/>',
    '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
    '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>',
    '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>',
    '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
    "</Types>",
  ].join("");

  const rootRelsXml = [
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>',
    "</Relationships>",
  ].join("");

  const workbookXml = [
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
    '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">',
    "<sheets>",
    '<sheet name="牌号对比矩阵" sheetId="1" r:id="rId1"/>',
    '<sheet name="放行物性明细" sheetId="2" r:id="rId2"/>',
    "</sheets>",
    "</workbook>",
  ].join("");

  const workbookRelsXml = [
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
    '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>',
    '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>',
    '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>',
    "</Relationships>",
  ].join("");

  const stylesXml = [
    '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
    '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">',
    '<fonts count="3">',
    '<font><sz val="11"/><name val="Calibri"/></font>',
    '<font><b/><sz val="11"/><color rgb="FF121214"/><name val="Calibri"/></font>',
    '<font><b/><sz val="11"/><color rgb="FF0A7452"/><name val="Calibri"/></font>',
    "</fonts>",
    '<fills count="3">',
    '<fill><patternFill patternType="none"/></fill>',
    '<fill><patternFill patternType="gray125"/></fill>',
    '<fill><patternFill patternType="solid"><fgColor rgb="FFF2F1EE"/><bgColor indexed="64"/></patternFill></fill>',
    "</fills>",
    '<borders count="1"><border><left/><right/><top/><bottom/><diagonal/></border></borders>',
    '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>',
    '<cellXfs count="3">',
    '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>',
    '<xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"/>',
    '<xf numFmtId="0" fontId="2" fillId="0" borderId="0" xfId="0" applyFont="1"/>',
    "</cellXfs>",
    "</styleSheet>",
  ].join("");

  const sheet1Xml = buildWorksheetXml(sheet1Rows);
  const sheet2Xml = buildWorksheetXml(sheet2Rows);

  return buildStoredZip([
    { name: "[Content_Types].xml", data: encoder.encode(contentTypesXml) },
    { name: "_rels/.rels", data: encoder.encode(rootRelsXml) },
    { name: "xl/workbook.xml", data: encoder.encode(workbookXml) },
    { name: "xl/_rels/workbook.xml.rels", data: encoder.encode(workbookRelsXml) },
    { name: "xl/styles.xml", data: encoder.encode(stylesXml) },
    { name: "xl/worksheets/sheet1.xml", data: encoder.encode(sheet1Xml) },
    { name: "xl/worksheets/sheet2.xml", data: encoder.encode(sheet2Xml) },
  ]);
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

export function downloadComparisonXlsx(
  facts: GatedPropertyFact[],
  paretoGradeIds?: string[] | null,
  filename?: string,
): void {
  const bytes = buildComparisonXlsxBytes(facts, paretoGradeIds);
  const copy = new Uint8Array(bytes.byteLength);
  copy.set(bytes);
  const blob = new Blob([copy], { type: XLSX_MIME });
  triggerBlobDownload(blob, filename || `polymer_kb_compare_${defaultExportStamp()}.xlsx`);
}

export function downloadComparisonExcelXml(
  facts: GatedPropertyFact[],
  paretoGradeIds?: string[] | null,
  filename?: string,
): void {
  const nextName = filename ? filename.replace(/\.xls$/i, ".xlsx") : undefined;
  downloadComparisonXlsx(facts, paretoGradeIds, nextName);
}
