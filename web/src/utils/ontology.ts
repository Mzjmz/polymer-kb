/**
 * Acyclic ontology leaf module containing extended polymer families (34),
 * standard property vocabulary/labels/order (33; 26 baseline + 7 commercial),
 * and test direction labels.
 *
 * IMPORTANT: Keep this module a pure leaf — only import types and `./constants`.
 * Do NOT import from `./conditions` or `./format` to prevent circular imports.
 */

import type { CatalogPropertyVocabularyItem } from "../api/types";
import {
  POLYMER_FAMILIES_FALLBACK,
  POLYMER_FAMILY_LABELS,
  PROPERTY_LABELS,
  PROPERTY_VOCABULARY_FALLBACK,
  UL94_RATINGS,
} from "./constants";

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
  unnotched_impact_kj_m2: "简支梁/悬臂梁无缺口冲击强度 (kJ/m²)",
  unnotched_impact_j_m: "悬臂梁无缺口冲击强度 (J/m)",
  shore_hardness_d: "邵氏 D 硬度",
  shore_hardness_a: "邵氏 A 硬度",
  surface_resistivity: "表面电阻率",
  dielectric_strength: "介电强度 / 击穿强度",
  thermal_conductivity: "导热系数",
};

export const CONDITION_DIRECTION_LABELS: Record<string, string> = {
  MD: "MD（纵向）",
  TD: "TD（横向）",
  ISO: "ISO（各向同性）",
  IN_PLANE: "面内 (In-Plane)",
  THROUGH_PLANE: "穿透/法向 (Through-Plane)",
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
  // Wave 20 commercial property expansion (26 -> 33), strictly appended at tail
  { property_name_std: "unnotched_impact_kj_m2", category: "Mechanical", si_unit: "kJ/m2", is_enum: false, enum_values: [] },
  { property_name_std: "unnotched_impact_j_m", category: "Mechanical", si_unit: "J/m", is_enum: false, enum_values: [] },
  { property_name_std: "shore_hardness_d", category: "Mechanical", si_unit: "Shore D", is_enum: false, enum_values: [] },
  { property_name_std: "shore_hardness_a", category: "Mechanical", si_unit: "Shore A", is_enum: false, enum_values: [] },
  { property_name_std: "surface_resistivity", category: "Electrical", si_unit: "Ohm/sq", is_enum: false, enum_values: [] },
  { property_name_std: "dielectric_strength", category: "Electrical", si_unit: "kV/mm", is_enum: false, enum_values: [] },
  { property_name_std: "thermal_conductivity", category: "Thermal", si_unit: "W/(m*K)", is_enum: false, enum_values: [] },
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
      "unnotched_impact_kj_m2",
      "unnotched_impact_j_m",
      "shore_hardness_d",
      "shore_hardness_a",
    ],
  },
  {
    key: "Thermal",
    label: "热学性能",
    propertyOrder: [
      "hdt",
      "vicat_softening_temp",
      "glass_transition_temp",
      "melting_temp",
      "cte",
      "thermal_conductivity",
    ],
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
      "surface_resistivity",
      "dielectric_constant",
      "dissipation_factor",
      "dielectric_strength",
      "comparative_tracking_index",
    ],
  },
];
