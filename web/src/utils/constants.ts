import type {
  CatalogPropertyVocabularyItem,
  Comparator,
  ConditionState,
  DocTypeName,
  ExperimentId,
  PaletteId,
  RangeMatchPolicy,
  ValueRoleFilter,
} from "../api/types";

export const PALETTES: Array<{
  id: PaletteId;
  label: string;
  title: string;
  dotClass: string;
}> = [
  {
    id: "titanium-kapton",
    label: "钛白",
    title: "钛白陶瓷 × 聚酰亚胺熔橙",
    dotClass: "sw-titanium",
  },
  {
    id: "carbon-copper",
    label: "碳纤",
    title: "碳纤维黑 × 熔铜激光橙",
    dotClass: "sw-carbon",
  },
  {
    id: "dichroic-quartz",
    label: "偏光",
    title: "光学石英 × 偏光干涉紫",
    dotClass: "sw-quartz",
  },
];

export const POLYMER_FAMILIES_FALLBACK: string[] = [
  "PA66",
  "PC",
  "EPOXY",
  "MULTI",
  "PA6",
  "PLA",
  "PEEK",
  "TPU",
  "PU",
  "PSU",
  "PBAT",
  "PET",
  "PE",
  "PP",
  "PI",
  "PDMS",
  "PVDF",
];

export const POLYMER_FAMILY_LABELS: Record<string, string> = {
  PA66: "聚酰胺 66",
  PC: "聚碳酸酯",
  EPOXY: "环氧树脂",
  MULTI: "多材料/未归类",
  PA6: "聚酰胺 6",
  PLA: "聚乳酸",
  PEEK: "聚醚醚酮",
  TPU: "热塑性聚氨酯",
  PU: "聚氨酯",
  PSU: "聚砜",
  PBAT: "聚己二酸/对苯二甲酸丁二醇酯",
  PET: "聚对苯二甲酸乙二醇酯",
  PE: "聚乙烯",
  PP: "聚丙烯",
  PI: "聚酰亚胺",
  PDMS: "聚二甲基硅氧烷",
  PVDF: "聚偏氟乙烯",
};

export const UL94_RATINGS = ["V-0", "V-1", "V-2", "HB", "5VA", "5VB"] as const;

export const PROPERTY_VOCABULARY_FALLBACK: CatalogPropertyVocabularyItem[] = [
  { property_name_std: "density", category: "Physical", si_unit: "g/cm3", is_enum: false, enum_values: [] },
  { property_name_std: "water_absorption_24h", category: "Physical", si_unit: "%", is_enum: false, enum_values: [] },
  { property_name_std: "mold_shrinkage", category: "Physical", si_unit: "%", is_enum: false, enum_values: [] },
  { property_name_std: "tensile_strength", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
  { property_name_std: "tensile_modulus", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
  { property_name_std: "elongation_at_break", category: "Mechanical", si_unit: "%", is_enum: false, enum_values: [] },
  { property_name_std: "flexural_strength", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
  { property_name_std: "flexural_modulus", category: "Mechanical", si_unit: "MPa", is_enum: false, enum_values: [] },
  { property_name_std: "notched_impact_kj_m2", category: "Mechanical", si_unit: "kJ/m2", is_enum: false, enum_values: [] },
  { property_name_std: "notched_impact_j_m", category: "Mechanical", si_unit: "J/m", is_enum: false, enum_values: [] },
  { property_name_std: "hdt", category: "Thermal", si_unit: "degC", is_enum: false, enum_values: [] },
  { property_name_std: "glass_transition_temp", category: "Thermal", si_unit: "degC", is_enum: false, enum_values: [] },
  { property_name_std: "melting_temp", category: "Thermal", si_unit: "degC", is_enum: false, enum_values: [] },
  { property_name_std: "cte", category: "Thermal", si_unit: "ppm/K", is_enum: false, enum_values: [] },
  { property_name_std: "volume_resistivity", category: "Electrical", si_unit: "Ohm*cm", is_enum: false, enum_values: [] },
  { property_name_std: "dielectric_constant", category: "Electrical", si_unit: "dimensionless", is_enum: false, enum_values: [] },
  {
    property_name_std: "ul94_rating",
    category: "Flame",
    si_unit: "enum",
    is_enum: true,
    enum_values: [...UL94_RATINGS],
  },
];

export const PROPERTY_LABELS: Record<string, string> = {
  density: "密度",
  water_absorption_24h: "24h 吸水率",
  mold_shrinkage: "模塑收缩率",
  tensile_strength: "拉伸强度",
  tensile_modulus: "拉伸模量",
  elongation_at_break: "断裂伸长率",
  flexural_strength: "弯曲强度",
  flexural_modulus: "弯曲模量",
  notched_impact_kj_m2: "缺口冲击强度 (kJ/m²)",
  notched_impact_j_m: "缺口冲击强度 (J/m)",
  hdt: "热变形温度 (HDT)",
  glass_transition_temp: "玻璃化转变温度 (Tg)",
  melting_temp: "熔点 (Tm)",
  cte: "线性热膨胀系数 (CTE)",
  volume_resistivity: "体积电阻率",
  dielectric_constant: "介电常数",
  ul94_rating: "UL94 阻燃等级",
};

export const DOC_TYPES: Array<{ value: DocTypeName; label: string }> = [
  { value: "TDS", label: "TDS 物性表" },
  { value: "PAPER", label: "学术论文" },
  { value: "PATENT", label: "专利" },
  { value: "LAB_EXPERIMENT", label: "实验记录" },
  { value: "PROJECT_REPORT", label: "课题报告" },
];

export const EXPERIMENT_IDS: Array<{ value: ExperimentId; label: string }> = [
  { value: "E4b", label: "E4b（完整路由+重排）" },
  { value: "E4a", label: "E4a（混合+卡片+重排）" },
  { value: "E3", label: "E3（混合+精确+重排）" },
  { value: "E2b", label: "E2b（混合+精确词元）" },
  { value: "E2a", label: "E2a（稠密+BM25）" },
  { value: "E1", label: "E1（语义基线）" },
  { value: "E0", label: "E0（基础基线）" },
];

export const COMPARATORS: Array<{ value: Comparator; label: string }> = [
  { value: "gte", label: "≥ (gte)" },
  { value: "gt", label: "> (gt)" },
  { value: "eq", label: "= (eq)" },
  { value: "lte", label: "≤ (lte)" },
  { value: "lt", label: "< (lt)" },
  { value: "between", label: "区间 (between)" },
];

export const CONDITION_STATES: Array<{ value: ConditionState; label: string }> = [
  { value: "dry", label: "干态 (dry)" },
  { value: "conditioned", label: "调湿态 (conditioned)" },
  { value: "unspecified", label: "未指定 (unspecified)" },
];

export const VALUE_ROLES: Array<{ value: ValueRoleFilter; label: string }> = [
  { value: "typical_or_nominal", label: "典型/标称" },
  { value: "typical", label: "典型值 (typical)" },
  { value: "nominal", label: "标称值 (nominal)" },
  { value: "min", label: "最小值 (min)" },
  { value: "max", label: "最大值 (max)" },
  { value: "any", label: "不限 (any)" },
];

export const RANGE_MATCH_POLICIES: Array<{ value: RangeMatchPolicy; label: string }> = [
  { value: "strict_guaranteed", label: "严格保证 (strict_guaranteed)" },
  { value: "overlap_candidate", label: "区间重叠候选 (overlap_candidate)" },
];

export const QA_EXAMPLES: Array<{ label: string; query: string }> = [
  {
    label: "Mode C · PA66 拉伸与机理",
    query: "筛选干态拉伸强度不低于 190 MPa 的 PA66 牌号，并解释玻纤增强对拉伸与冲击性能的机理影响",
  },
  {
    label: "Mode A · Zytel 70G33L 多指标",
    query: "Zytel 70G33L 干态拉伸强度和拉伸模量是多少？",
  },
  {
    label: "Mode B · 退火结晶机理",
    query: "PLA 退火工艺如何影响结晶度与热变形温度？",
  },
  {
    label: "Mode A · UL94 V-0 阻燃",
    query: "列出阻燃等级为 UL94 V-0 的 PC 牌号",
  },
  {
    label: "拒答示例 · 未覆盖树脂族",
    query: "PVC tensile strength >= 50 MPa",
  },
];

export const MCP_ATOMIC_TOOLS: Array<{ name: string; desc: string }> = [
  { name: "resolve_material_entity", desc: "牌号精确消歧（标准名/别名/精确词元）" },
  { name: "query_structured_properties", desc: "PostgreSQL 硬门控多物性 AND 查询" },
  { name: "search_literature_evidence", desc: "混合检索文献机理段落（数字未放行）" },
  { name: "get_evidence_source", desc: "按 block_id 获取原文、表格网格与审计态" },
];

export const STORAGE_KEYS = {
  PALETTE: "polymer_kb_palette",
  API_KEY: "polymer_kb_api_key",
  SCOPE: "polymer_kb_scope",
  HISTORY: "polymer_kb_qa_history",
} as const;
