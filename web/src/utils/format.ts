import type {
  CatalogPropertyVocabularyItem,
  ConditionEcho,
  EntityMatchKind,
  GatedPropertyFact,
} from "../api/types";
import { formatConditionTagItems, ownLookup } from "./conditions";
import {
  POLYMER_FAMILIES_FALLBACK,
  POLYMER_FAMILY_LABELS,
  PROPERTY_LABELS,
  PROPERTY_VOCABULARY_FALLBACK,
  UL94_RATINGS,
} from "./constants";

export { formatConditionTagItems, type ConditionDimKey, type ConditionTagItem } from "./conditions";

export const EXTENDED_POLYMER_FAMILIES: string[] = [
  ...POLYMER_FAMILIES_FALLBACK,
  "PPA",
  "PPS",
  "LCP",
  "PEI",
  "ABS",
  "POM",
  "PBT",
  "PA12",
  "PA11",
  "PA46",
  "PA612",
  "PA9T",
  "PA10T",
  "PES",
  "PPSU",
  "PMMA",
  "PTFE",
];

export const EXTENDED_POLYMER_FAMILY_LABELS: Record<string, string> = {
  ...POLYMER_FAMILY_LABELS,
  PPA: "聚邻苯二甲酰胺",
  PPS: "聚苯硫醚",
  LCP: "液晶聚合物",
  PEI: "聚醚酰亚胺",
  ABS: "丙烯腈-丁二烯-苯乙烯",
  POM: "聚甲醛",
  PBT: "聚对苯二甲酸丁二醇酯",
  PA12: "聚酰胺 12",
  PA11: "聚酰胺 11",
  PA46: "聚酰胺 46",
  PA612: "聚酰胺 612",
  PA9T: "聚酰胺 9T",
  PA10T: "聚酰胺 10T",
  PES: "聚醚砜",
  PPSU: "聚苯砜",
  PMMA: "聚甲基丙烯酸甲酯",
  PTFE: "聚四氟乙烯",
};

export const EXTENDED_PROPERTY_LABELS: Record<string, string> = {
  ...PROPERTY_LABELS,
  melt_flow_rate: "熔体流动速率 (MFR)",
  limiting_oxygen_index: "极限氧指数 (LOI)",
  comparative_tracking_index: "相比漏电起痕指数 (CTI)",
  glow_wire_ignition_temp: "灼热丝起燃温度 (GWIT)",
  glow_wire_flammability_index: "灼热丝可燃性指数 (GWFI)",
  vicat_softening_temp: "维卡软化温度 (VST)",
  flexural_strain: "弯曲应变",
  compressive_strength: "压缩强度",
  dissipation_factor: "介电损耗因数 (Df)",
};

export const EXTENDED_PROPERTY_VOCABULARY: CatalogPropertyVocabularyItem[] = [
  ...PROPERTY_VOCABULARY_FALLBACK.filter((item) => item.property_name_std !== "ul94_rating"),
  { property_name_std: "flexural_strain", category: "Mechanical", si_unit: "%", is_enum: false, enum_values: [] },
  { property_name_std: "compressive_strength", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
  { property_name_std: "vicat_softening_temp", category: "Thermal", si_unit: "degC", is_enum: false, enum_values: [] },
  { property_name_std: "melt_flow_rate", category: "Processing", si_unit: "g/10min", is_enum: false, enum_values: [] },
  { property_name_std: "limiting_oxygen_index", category: "Flame", si_unit: "%", is_enum: false, enum_values: [] },
  { property_name_std: "glow_wire_ignition_temp", category: "Flame", si_unit: "degC", is_enum: false, enum_values: [] },
  { property_name_std: "glow_wire_flammability_index", category: "Flame", si_unit: "degC", is_enum: false, enum_values: [] },
  { property_name_std: "comparative_tracking_index", category: "Electrical", si_unit: "V", is_enum: false, enum_values: [] },
  { property_name_std: "dissipation_factor", category: "Electrical", si_unit: "1", is_enum: false, enum_values: [] },
  {
    property_name_std: "ul94_rating",
    category: "Flame",
    si_unit: "enum",
    is_enum: true,
    enum_values: [...UL94_RATINGS],
  },
];

export const EXTENDED_PROPERTY_CATEGORY_ORDER: Array<{
  key: string;
  label: string;
  propertyOrder: string[];
}> = [
  {
    key: "Mechanical",
    label: "力学性能",
    propertyOrder: [
      "tensile_strength",
      "tensile_modulus",
      "flexural_strength",
      "flexural_modulus",
      "flexural_strain",
      "compressive_strength",
      "elongation_at_break",
      "notched_impact_kj_m2",
      "notched_impact_j_m",
    ],
  },
  {
    key: "Thermal",
    label: "热学性能",
    propertyOrder: ["hdt", "vicat_softening_temp", "glass_transition_temp", "melting_temp", "cte"],
  },
  {
    key: "Flame",
    label: "阻燃性能",
    propertyOrder: [
      "ul94_rating",
      "limiting_oxygen_index",
      "glow_wire_ignition_temp",
      "glow_wire_flammability_index",
    ],
  },
  {
    key: "Processing",
    label: "加工性能",
    propertyOrder: ["melt_flow_rate", "mold_shrinkage"],
  },
  {
    key: "Physical",
    label: "物理性能",
    propertyOrder: ["density", "water_absorption_24h"],
  },
  {
    key: "Electrical",
    label: "电学性能",
    propertyOrder: [
      "volume_resistivity",
      "dielectric_constant",
      "dissipation_factor",
      "comparative_tracking_index",
    ],
  },
];

export function formatPolymerFamilyLabel(code: string): string {
  return ownLookup(EXTENDED_POLYMER_FAMILY_LABELS, code) ?? code;
}

export function shortenFileName(name: string | null | undefined, maxLen = 28): string {
  if (!name) return "未命名文档";
  const base = name.split(/[\\/]/).pop() ?? name;
  if (base.length <= maxLen) return base;

  const dotIdx = base.lastIndexOf(".");
  const hasExt = dotIdx > 0 && base.length - dotIdx <= 6;
  if (hasExt) {
    const ext = base.slice(dotIdx);
    const stem = base.slice(0, dotIdx);
    const avail = maxLen - ext.length - 1;
    if (avail <= 4) {
      const headOnly = stem.slice(0, Math.max(2, avail)).replace(/[.。\s_-]+$/, "") || stem.slice(0, Math.max(2, avail));
      return `${headOnly}…${ext}`;
    }
    const tailLen = Math.min(4, Math.max(2, Math.floor(avail * 0.25)));
    const headLen = Math.max(3, avail - tailLen);
    const head = stem.slice(0, headLen).replace(/[.。\s_-]+$/, "") || stem.slice(0, headLen);
    const tail = stem.slice(-tailLen).replace(/^[.。\s_-]+/, "").replace(/[.。\s_-]+$/, "");
    return tail ? `${head}…${tail}${ext}` : `${head}…${ext}`;
  }

  const headLen = Math.max(4, maxLen - 10);
  const head = base.slice(0, headLen).replace(/[.。\s_-]+$/, "") || base.slice(0, headLen);
  const tail = base.slice(-9).replace(/^[.。\s_-]+/, "");
  return `${head}…${tail}`;
}

export function formatPropertyLabel(name: string): string {
  return ownLookup(EXTENDED_PROPERTY_LABELS, name) ?? ownLookup(PROPERTY_LABELS, name) ?? name;
}

export function formatDisplayUnit(unit: string | null | undefined): string {
  if (!unit) return "";
  const trimmed = unit.trim();
  if (!trimmed || trimmed === "dimensionless" || trimmed === "enum" || trimmed === "1") return "";
  switch (trimmed) {
    case "degC":
      return "°C";
    case "Ohm*cm":
      return "Ω·cm";
    case "g/cm3":
      return "g/cm³";
    case "kJ/m2":
      return "kJ/m²";
    default:
      return trimmed;
  }
}

export function formatPropertyOptionLabel(item: {
  property_name_std: string;
  si_unit: string;
  is_enum: boolean;
}): string {
  const base = formatPropertyLabel(item.property_name_std);
  if (item.is_enum) return `${base} [枚举]`;
  const unit = formatDisplayUnit(item.si_unit);
  if (!unit) return base;
  if (base.includes(unit)) return base;
  return `${base} (${unit})`;
}

export function formatParseStatus(status: string | null | undefined): string {
  switch (status) {
    case "ready_for_index":
      return "已就绪";
    case "indexed":
      return "已索引";
    case "parsing":
      return "解析中";
    case "failed":
      return "解析失败";
    case "pending":
      return "待解析";
    default:
      return status || "—";
  }
}

export function formatReviewStatus(status: string | null | undefined): string {
  switch (status) {
    case "auto_approved":
      return "自动放行";
    case "approved":
      return "人工批准";
    case "pending_review":
      return "待复核";
    case "rejected":
      return "已驳回";
    default:
      return status || "—";
  }
}

export function getFactNumericValue(fact: GatedPropertyFact): number | null {
  if (fact.enum_value_std || fact.property_name_std === "ul94_rating") return null;
  if (fact.si_lower !== null && Number.isFinite(fact.si_lower)) return fact.si_lower;
  if (fact.si_upper !== null && Number.isFinite(fact.si_upper)) return fact.si_upper;
  if (fact.raw_value_str) {
    const parsed = Number.parseFloat(fact.raw_value_str);
    if (Number.isFinite(parsed)) return parsed;
  }
  return null;
}

export function formatMatchKind(kind: EntityMatchKind | string): string {
  switch (kind) {
    case "exact_canonical":
      return "标准名全等";
    case "approved_alias":
      return "已批准别名";
    case "exact_token":
      return "精确词元";
    default:
      return kind;
  }
}

export function normalizeRouteMode(mode: string | null | undefined): "A" | "B" | "C" | null {
  if (!mode) return null;
  const cleaned = mode.trim().toLowerCase();
  if (cleaned === "a" || cleaned === "mode_a") return "A";
  if (cleaned === "b" || cleaned === "mode_b") return "B";
  if (cleaned === "c" || cleaned === "mode_c") return "C";
  return null;
}

export function formatRouteMode(mode: string): {
  label: string;
  short: string;
  tone: "ok" | "ref" | "hybrid";
  glyph: string;
} {
  switch (normalizeRouteMode(mode)) {
    case "A":
      return {
        label: "Mode A · 硬门控已放行数值",
        short: "Mode A",
        tone: "ok",
        glyph: "■",
      };
    case "B":
      return {
        label: "Mode B · 文献检索参考",
        short: "Mode B",
        tone: "ref",
        glyph: "◆",
      };
    case "C":
      return {
        label: "Mode C · 混合双轨",
        short: "Mode C",
        tone: "hybrid",
        glyph: "◈",
      };
    default:
      return {
        label: `路由 · ${mode}`,
        short: mode,
        tone: "hybrid",
        glyph: "○",
      };
  }
}

export function formatFactValue(fact: GatedPropertyFact): { display: string; unit: string } {
  if (fact.enum_value_std) {
    return { display: fact.enum_value_std, unit: "UL94" };
  }
  if (fact.raw_value_str && fact.raw_value_str.trim()) {
    return {
      display: fact.raw_value_str.trim(),
      unit: formatDisplayUnit(fact.raw_unit ?? fact.si_unit),
    };
  }
  if (fact.si_lower !== null && fact.si_upper !== null) {
    if (fact.si_lower === fact.si_upper) {
      return { display: String(fact.si_lower), unit: formatDisplayUnit(fact.si_unit) };
    }
    return {
      display: `${fact.si_lower}–${fact.si_upper}`,
      unit: formatDisplayUnit(fact.si_unit),
    };
  }
  if (fact.si_lower !== null) {
    return { display: `≥ ${fact.si_lower}`, unit: formatDisplayUnit(fact.si_unit) };
  }
  if (fact.si_upper !== null) {
    return { display: `≤ ${fact.si_upper}`, unit: formatDisplayUnit(fact.si_unit) };
  }
  return { display: "—", unit: "" };
}

export function formatConditionTags(cond: ConditionEcho): string[] {
  return formatConditionTagItems(cond).map((item) => item.label);
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  return d.toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

export async function copyToClipboard(text: string): Promise<boolean> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Fall through to execCommand fallback
    }
  }
  try {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.left = "-9999px";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(area);
    return ok;
  } catch {
    return false;
  }
}

export function formatSingleLineFourEl(err: {
  step: string;
  reason: string;
  impact: string;
  nextStep: string;
}): string {
  return `${err.step}：${err.reason}；${err.impact}；${err.nextStep}`;
}
