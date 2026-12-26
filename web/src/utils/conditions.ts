/**
 * Pure TypeScript helpers mirroring backend condition equality & bucketing rules:
 * - src/polymer_kb/domain/conditions.py
 * - src/polymer_kb/query/pg_gate.py
 */

import type { ConditionBucketGroup, ConditionEcho, GatedPropertyFact } from "../api/types";
import { EXTENDED_PROPERTY_LABELS } from "./ontology";

export const TEMP_ABS_TOL_C = 2.0;
export const HUMIDITY_ABS_TOL_PCT = 5.0;
export const THICKNESS_ABS_TOL_MM = 0.05;
export const LOAD_ABS_TOL_MPA = 0.05;
export const FREQUENCY_REL_TOL = 0.05;

export type ConditionDimKey =
  | "condition_state"
  | "test_standard"
  | "condition_temp_c"
  | "condition_humidity_pct"
  | "condition_load_mpa"
  | "condition_thickness_mm"
  | "condition_frequency_hz"
  | "specimen_code";

export type NullableConditionField =
  | "condition_temp_c"
  | "condition_humidity_pct"
  | "condition_thickness_mm"
  | "condition_load_mpa"
  | "condition_frequency_hz"
  | "specimen_code"
  | "test_standard_family";

export interface ConditionTagItem {
  dimKey?: ConditionDimKey;
  label: string;
  isDiff: boolean;
  isExtra?: boolean;
}

export interface MultiConditionDiff {
  groupKey: string;
  gradeId: string;
  canonicalGrade: string;
  propertyNameStd: string;
  diffDimensions: Set<ConditionDimKey>;
  dimensionValues: Partial<Record<ConditionDimKey, string[]>>;
}

interface TestConditionKey {
  condition_state: string;
  condition_temp_c: number | null;
  condition_humidity_pct: number | null;
  condition_thickness_mm: number | null;
  condition_load_mpa: number | null;
  condition_frequency_hz: number | null;
  specimen_code: string | null;
  test_standard_family: string | null;
}

const DIM_DISPLAY_ORDER: readonly ConditionDimKey[] = [
  "condition_state",
  "test_standard",
  "condition_temp_c",
  "condition_humidity_pct",
  "condition_thickness_mm",
  "condition_load_mpa",
  "condition_frequency_hz",
  "specimen_code",
];

const DIM_LABELS: Record<ConditionDimKey, string> = {
  condition_state: "干湿态",
  test_standard: "测试标准",
  condition_temp_c: "温度",
  condition_humidity_pct: "湿度",
  condition_load_mpa: "载荷",
  condition_thickness_mm: "试样厚度",
  condition_frequency_hz: "频率",
  specimen_code: "试样规格",
};

const STATE_LABELS: Record<string, string> = {
  dry: "干态",
  conditioned: "调湿态",
  unspecified: "状态未注明",
};

const NULL_DIFF_TAG_LABELS: Partial<Record<ConditionDimKey, string>> = {
  test_standard: "标准未标注",
  condition_temp_c: "温度未标注",
  condition_humidity_pct: "湿度未标注",
  condition_load_mpa: "载荷未标注",
  condition_thickness_mm: "厚度未标注",
  condition_frequency_hz: "频率未标注",
  specimen_code: "试样未标注",
};

const EXTRA_KEY_LABELS: Record<string, string> = {
  aging: "老化",
  aging_condition: "老化",
  direction: "方向",
  test_direction: "方向",
  color: "颜色",
  colour: "颜色",
  strain_rate: "速率",
  test_speed: "速率",
  medium: "介质",
  chemical_medium: "介质",
};

const ROLE_BUCKETS: Record<string, string> = {
  typical: "typical_or_nominal",
  nominal: "typical_or_nominal",
  min: "min",
  max: "max",
  unspecified: "unspecified",
};

const MAX_EXTRA_VALUE_LEN = 48;
const MAX_EXTRA_ARRAY_ITEMS = 6;

export const GENERIC_MULTI_CONDITION_WARNING =
  "多条件桶提示：结果涵盖不同测试条件（干湿态/温度/湿度/厚度/载荷/频率/试样/标准），请勿直接混比不同条件下的数值。";

/**
 * Prototype-safe own-property lookup for plain dictionary maps.
 * Prevents keys like `"toString"`, `"constructor"`, `"__proto__"`, `"hasOwnProperty"`
 * from leaking inherited Object.prototype members.
 */
export function ownLookup<T>(record: Record<string, T>, key: string): T | undefined {
  return Object.prototype.hasOwnProperty.call(record, key) ? record[key] : undefined;
}

/**
 * Strictly parse an optional numeric condition field without coercing `""`,
 * whitespace strings, booleans, `NaN`, or `Infinity` to `0` or non-null numbers.
 */
export function toNullableFiniteNumber(value: unknown): number | null {
  if (value === null || value === undefined || typeof value === "boolean") {
    return null;
  }
  if (typeof value === "string" && value.trim() === "") {
    return null;
  }
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

/**
 * Strictly normalize an optional string condition field, treating `null`,
 * `undefined`, empty strings, and whitespace-only strings as `null`.
 */
export function toNullableTrimmedString(value: unknown): string | null {
  if (value === null || value === undefined) return null;
  const trimmed = String(value).trim();
  return trimmed === "" ? null : trimmed;
}

/**
 * Mirror `src/polymer_kb/domain/conditions.py:value_role_bucket`.
 * `typical` and `nominal` share `typical_or_nominal`.
 */
export function valueRoleBucket(role: string | null | undefined): string {
  const key = (role ?? "").trim().toLowerCase();
  if (!key) return "unspecified";
  return ownLookup(ROLE_BUCKETS, key) ?? key;
}

/**
 * Deduplicate gated property facts by `prop_id`, preserving first-encounter order.
 * Rows with an empty/missing `prop_id` are kept as-is without collapsing.
 *
 * Conservative certainty merge: if ANY duplicate occurrence has
 * `match_certainty === "possible_overlap"`, the merged row MUST have
 * `match_certainty: "possible_overlap"`. Only keep `"strict_guaranteed"`
 * when ALL occurrences are `"strict_guaranteed"`.
 */
export function dedupeGatedFacts(facts: GatedPropertyFact[]): GatedPropertyFact[] {
  if (!facts || facts.length === 0) return [];
  const result: GatedPropertyFact[] = [];
  const indexByPropId = new Map<string, number>();

  for (const fact of facts) {
    const propId = fact.prop_id;
    if (!propId) {
      result.push(fact);
      continue;
    }
    const existingIdx = indexByPropId.get(propId);
    if (existingIdx === undefined) {
      indexByPropId.set(propId, result.length);
      result.push(fact);
      continue;
    }
    const existing = result[existingIdx];
    if (
      fact.match_certainty === "possible_overlap" &&
      existing.match_certainty !== "possible_overlap"
    ) {
      result[existingIdx] = { ...existing, match_certainty: "possible_overlap" };
    }
  }

  return result;
}

export function makeConditionGroupKey(
  gradeId: string,
  propertyNameStd: string,
  canonicalGrade?: string,
): string {
  const gradeKey = gradeId && gradeId.trim() ? gradeId.trim() : (canonicalGrade ?? "").trim();
  return `${gradeKey}\u0001${propertyNameStd}`;
}

function normalizeConditionState(state: unknown): string {
  if (state === null || state === undefined) return "unspecified";
  const trimmed = String(state).trim();
  return trimmed === "" ? "unspecified" : trimmed;
}

function toTestConditionKey(echo: ConditionEcho): TestConditionKey {
  return {
    condition_state: normalizeConditionState(echo.condition_state),
    condition_temp_c: toNullableFiniteNumber(echo.condition_temp_c),
    condition_humidity_pct: toNullableFiniteNumber(echo.condition_humidity_pct),
    condition_thickness_mm: toNullableFiniteNumber(echo.condition_thickness_mm),
    condition_load_mpa: toNullableFiniteNumber(echo.condition_load_mpa),
    condition_frequency_hz: toNullableFiniteNumber(echo.condition_frequency_hz),
    specimen_code: toNullableTrimmedString(echo.specimen_code),
    test_standard_family: toNullableTrimmedString(echo.test_standard_family),
  };
}

function absTolEqual(a: unknown, b: unknown, tolerance: number): boolean {
  const left = toNullableFiniteNumber(a);
  const right = toNullableFiniteNumber(b);
  if (left === null && right === null) return true;
  if (left === null || right === null) return false;
  return Math.abs(left - right) <= tolerance + 1e-9;
}

function relTolEqual(a: unknown, b: unknown, relTol: number): boolean {
  const left = toNullableFiniteNumber(a);
  const right = toNullableFiniteNumber(b);
  if (left === null && right === null) return true;
  if (left === null || right === null) return false;
  const scale = Math.max(Math.abs(left), Math.abs(right));
  return Math.abs(left - right) <= relTol * scale + 1e-12;
}

function exactStringEqual(a: unknown, b: unknown): boolean {
  const left = toNullableTrimmedString(a);
  const right = toNullableTrimmedString(b);
  if (left === null && right === null) return true;
  if (left === null || right === null) return false;
  return left === right;
}

/**
 * Three-way NULL-aware equality for one of the seven nullable condition fields.
 * Mirrors `src/polymer_kb/domain/conditions.py:cond_field_equal`.
 */
export function condFieldEqual(
  fieldName: NullableConditionField,
  a: unknown,
  b: unknown,
): boolean {
  switch (fieldName) {
    case "condition_temp_c":
      return absTolEqual(a, b, TEMP_ABS_TOL_C);
    case "condition_humidity_pct":
      return absTolEqual(a, b, HUMIDITY_ABS_TOL_PCT);
    case "condition_thickness_mm":
      return absTolEqual(a, b, THICKNESS_ABS_TOL_MM);
    case "condition_load_mpa":
      return absTolEqual(a, b, LOAD_ABS_TOL_MPA);
    case "condition_frequency_hz":
      return relTolEqual(a, b, FREQUENCY_REL_TOL);
    case "specimen_code":
    case "test_standard_family":
      return exactStringEqual(a, b);
  }
}

function dimEqual(dim: ConditionDimKey, c1: TestConditionKey, c2: TestConditionKey): boolean {
  switch (dim) {
    case "condition_state":
      return c1.condition_state === c2.condition_state;
    case "condition_temp_c":
      return condFieldEqual("condition_temp_c", c1.condition_temp_c, c2.condition_temp_c);
    case "condition_humidity_pct":
      return condFieldEqual(
        "condition_humidity_pct",
        c1.condition_humidity_pct,
        c2.condition_humidity_pct,
      );
    case "condition_thickness_mm":
      return condFieldEqual(
        "condition_thickness_mm",
        c1.condition_thickness_mm,
        c2.condition_thickness_mm,
      );
    case "condition_load_mpa":
      return condFieldEqual("condition_load_mpa", c1.condition_load_mpa, c2.condition_load_mpa);
    case "condition_frequency_hz":
      return condFieldEqual(
        "condition_frequency_hz",
        c1.condition_frequency_hz,
        c2.condition_frequency_hz,
      );
    case "specimen_code":
      return condFieldEqual("specimen_code", c1.specimen_code, c2.specimen_code);
    case "test_standard":
      return condFieldEqual(
        "test_standard_family",
        c1.test_standard_family,
        c2.test_standard_family,
      );
  }
}

export function conditionsEqual(a: ConditionEcho, b: ConditionEcho): boolean {
  const c1 = toTestConditionKey(a);
  const c2 = toTestConditionKey(b);
  return testConditionKeysEqual(c1, c2);
}

function testConditionKeysEqual(c1: TestConditionKey, c2: TestConditionKey): boolean {
  for (const dim of DIM_DISPLAY_ORDER) {
    if (!dimEqual(dim, c1, c2)) return false;
  }
  return true;
}

export function formatConditionState(state: unknown): string {
  const normalized = normalizeConditionState(state);
  return ownLookup(STATE_LABELS, normalized) ?? normalized;
}

function formatStateLabel(state: unknown): string {
  return formatConditionState(state);
}

function formatDimValue(dim: ConditionDimKey, cond: TestConditionKey): string {
  switch (dim) {
    case "condition_state":
      return formatStateLabel(cond.condition_state);
    case "test_standard":
      return cond.test_standard_family ?? "未标注";
    case "condition_temp_c":
      return cond.condition_temp_c === null ? "未标注" : `${cond.condition_temp_c} °C`;
    case "condition_humidity_pct":
      return cond.condition_humidity_pct === null ? "未标注" : `${cond.condition_humidity_pct}% RH`;
    case "condition_thickness_mm":
      return cond.condition_thickness_mm === null ? "未标注" : `${cond.condition_thickness_mm} mm`;
    case "condition_load_mpa":
      return cond.condition_load_mpa === null ? "未标注" : `${cond.condition_load_mpa} MPa`;
    case "condition_frequency_hz":
      return cond.condition_frequency_hz === null ? "未标注" : `${cond.condition_frequency_hz} Hz`;
    case "specimen_code":
      return cond.specimen_code ?? "未标注";
  }
}

/**
 * Analyze multi-condition differences per `(grade_id, property_name_std)` group.
 * Mirrors `pg_gate.py:_multi_condition_warning`: role-only splits with identical
 * test conditions do NOT trigger a condition diff.
 */
export function analyzeMultiConditionDiffs(
  input: {
    buckets?: ConditionBucketGroup[] | null;
    facts?: GatedPropertyFact[] | null;
  } = {},
): MultiConditionDiff[] {
  const { buckets, facts } = input;
  const groups = new Map<
    string,
    {
      gradeId: string;
      canonicalGrade: string;
      propertyNameStd: string;
      distinct: TestConditionKey[];
    }
  >();

  const addEntry = (
    gradeId: string,
    canonicalGrade: string,
    propertyNameStd: string,
    cond: ConditionEcho,
  ) => {
    const groupKey = makeConditionGroupKey(gradeId, propertyNameStd, canonicalGrade);
    let group = groups.get(groupKey);
    if (!group) {
      group = {
        gradeId,
        canonicalGrade,
        propertyNameStd,
        distinct: [],
      };
      groups.set(groupKey, group);
    }
    const candidate = toTestConditionKey(cond);
    if (group.distinct.some((prev) => testConditionKeysEqual(candidate, prev))) {
      return;
    }
    group.distinct.push(candidate);
  };

  if (buckets && buckets.length > 0) {
    for (const bucket of buckets) {
      addEntry(bucket.grade_id, bucket.canonical_grade, bucket.property_name_std, bucket.conditions);
    }
  } else if (facts && facts.length > 0) {
    const deduped = dedupeGatedFacts(facts);
    for (const fact of deduped) {
      addEntry(fact.grade_id, fact.canonical_grade, fact.property_name_std, fact.conditions);
    }
  } else {
    return [];
  }

  const diffs: MultiConditionDiff[] = [];
  for (const [groupKey, group] of groups.entries()) {
    if (group.distinct.length < 2) continue;

    const diffDimensions = new Set<ConditionDimKey>();
    const dimensionValues: Partial<Record<ConditionDimKey, string[]>> = {};

    for (const dim of DIM_DISPLAY_ORDER) {
      let hasDiff = false;
      for (let i = 0; i < group.distinct.length && !hasDiff; i += 1) {
        for (let j = i + 1; j < group.distinct.length; j += 1) {
          if (!dimEqual(dim, group.distinct[i], group.distinct[j])) {
            hasDiff = true;
            break;
          }
        }
      }
      if (!hasDiff) continue;
      diffDimensions.add(dim);
      const uniqueVals: string[] = [];
      const seen = new Set<string>();
      for (const key of group.distinct) {
        const formatted = formatDimValue(dim, key);
        if (!seen.has(formatted)) {
          seen.add(formatted);
          uniqueVals.push(formatted);
        }
      }
      dimensionValues[dim] = uniqueVals;
    }

    if (diffDimensions.size > 0) {
      diffs.push({
        groupKey,
        gradeId: group.gradeId,
        canonicalGrade: group.canonicalGrade,
        propertyNameStd: group.propertyNameStd,
        diffDimensions,
        dimensionValues,
      });
    }
  }

  return diffs;
}

function formatSingleDiffSegment(diff: MultiConditionDiff): string {
  const propLabel = ownLookup(EXTENDED_PROPERTY_LABELS, diff.propertyNameStd) ?? diff.propertyNameStd;
  const parts: string[] = [];
  for (const dim of DIM_DISPLAY_ORDER) {
    if (!diff.diffDimensions.has(dim)) continue;
    const vals = diff.dimensionValues[dim] ?? [];
    parts.push(`${DIM_LABELS[dim]}（${vals.join("、")}）`);
  }
  const joinedDims = parts.length === 2 ? parts.join("与") : parts.join("、");
  return `${diff.canonicalGrade} 的 ${propLabel}命中不同${joinedDims}`;
}

export function formatMultiConditionWarning(
  diffs: readonly MultiConditionDiff[],
  maxItems = 3,
): string {
  if (!diffs || diffs.length === 0) {
    return GENERIC_MULTI_CONDITION_WARNING;
  }
  if (diffs.length === 1) {
    return `多条件桶提示：${formatSingleDiffSegment(diffs[0])}，请勿直接混比。`;
  }
  const limit = Math.max(1, maxItems);
  const shown = diffs.slice(0, limit).map(formatSingleDiffSegment);
  const suffix = diffs.length > limit ? ` 等 ${diffs.length} 组` : "";
  return `多条件桶提示：${shown.join("；")}${suffix}，请勿直接混比不同条件下的数值。`;
}

function formatPrimitiveExtra(value: unknown): string | null {
  if (typeof value === "string") {
    const trimmed = value.trim();
    return trimmed ? trimmed : null;
  }
  if (typeof value === "number") {
    return Number.isFinite(value) ? String(value) : null;
  }
  if (typeof value === "boolean") {
    return value ? "true" : "false";
  }
  return null;
}

function truncateExtraText(text: string): string {
  return text.length > MAX_EXTRA_VALUE_LEN ? `${text.slice(0, MAX_EXTRA_VALUE_LEN - 1)}…` : text;
}

/**
 * Safely format an extra condition JSON value without ever serializing nested
 * objects or arrays containing non-primitive elements (prevents leaking nested
 * internal `stat_*` / `_*` keys).
 */
function formatExtraValue(value: unknown): string | null {
  if (value === null || value === undefined) return null;

  const prim = formatPrimitiveExtra(value);
  if (prim !== null) {
    return truncateExtraText(prim);
  }

  if (Array.isArray(value)) {
    const parts: string[] = [];
    for (const item of value) {
      if (item === null || item === undefined) continue;
      const itemType = typeof item;
      if (itemType !== "string" && itemType !== "number" && itemType !== "boolean") {
        // Skip the entire array if it contains any non-primitive element (object/array/function).
        return null;
      }
      const formatted = formatPrimitiveExtra(item);
      if (formatted !== null) parts.push(formatted);
    }
    if (parts.length === 0) return null;
    const capped =
      parts.length > MAX_EXTRA_ARRAY_ITEMS
        ? `${parts.slice(0, MAX_EXTRA_ARRAY_ITEMS).join(", ")}…`
        : parts.join(", ");
    return truncateExtraText(capped);
  }

  // Plain objects and other non-primitives are intentionally skipped.
  return null;
}

function appendSafeExtraTags(tags: ConditionTagItem[], extra: unknown): void {
  if (typeof extra !== "object" || extra === null || Array.isArray(extra)) return;
  const record = extra as Record<string, unknown>;
  const keys = Object.keys(record)
    .filter(
      (k) =>
        Object.prototype.hasOwnProperty.call(record, k) &&
        !k.toLowerCase().startsWith("stat_") &&
        !k.startsWith("_"),
    )
    .sort((a, b) => a.localeCompare(b));

  for (const key of keys) {
    const formatted = formatExtraValue(record[key]);
    if (formatted === null) continue;
    const humanKey = ownLookup(EXTRA_KEY_LABELS, key) ?? key;
    tags.push({
      label: `${humanKey}: ${formatted}`,
      isDiff: false,
      isExtra: true,
    });
  }
}

export function formatConditionTagItems(
  cond: ConditionEcho,
  diffDims?: ReadonlySet<ConditionDimKey>,
): ConditionTagItem[] {
  const tags: ConditionTagItem[] = [];
  const hasDiff = (dim: ConditionDimKey) => Boolean(diffDims?.has(dim));

  // 1. condition_state
  tags.push({
    dimKey: "condition_state",
    label: formatStateLabel(cond.condition_state),
    isDiff: hasDiff("condition_state"),
  });

  // 2. test_standard
  const stdLabel =
    toNullableTrimmedString(cond.test_standard_raw) ??
    toNullableTrimmedString(cond.test_standard_family);
  if (stdLabel !== null) {
    tags.push({
      dimKey: "test_standard",
      label: stdLabel,
      isDiff: hasDiff("test_standard"),
    });
  } else if (hasDiff("test_standard")) {
    tags.push({
      dimKey: "test_standard",
      label: NULL_DIFF_TAG_LABELS.test_standard!,
      isDiff: true,
    });
  }

  // 3. condition_temp_c
  const tempVal = toNullableFiniteNumber(cond.condition_temp_c);
  if (tempVal !== null) {
    tags.push({
      dimKey: "condition_temp_c",
      label: `${tempVal} °C`,
      isDiff: hasDiff("condition_temp_c"),
    });
  } else if (hasDiff("condition_temp_c")) {
    tags.push({
      dimKey: "condition_temp_c",
      label: NULL_DIFF_TAG_LABELS.condition_temp_c!,
      isDiff: true,
    });
  }

  // 4. condition_humidity_pct
  const humidityVal = toNullableFiniteNumber(cond.condition_humidity_pct);
  if (humidityVal !== null) {
    tags.push({
      dimKey: "condition_humidity_pct",
      label: `${humidityVal}% RH`,
      isDiff: hasDiff("condition_humidity_pct"),
    });
  } else if (hasDiff("condition_humidity_pct")) {
    tags.push({
      dimKey: "condition_humidity_pct",
      label: NULL_DIFF_TAG_LABELS.condition_humidity_pct!,
      isDiff: true,
    });
  }

  // 5. condition_load_mpa
  const loadVal = toNullableFiniteNumber(cond.condition_load_mpa);
  if (loadVal !== null) {
    tags.push({
      dimKey: "condition_load_mpa",
      label: `${loadVal} MPa`,
      isDiff: hasDiff("condition_load_mpa"),
    });
  } else if (hasDiff("condition_load_mpa")) {
    tags.push({
      dimKey: "condition_load_mpa",
      label: NULL_DIFF_TAG_LABELS.condition_load_mpa!,
      isDiff: true,
    });
  }

  // 6. condition_thickness_mm
  const thicknessVal = toNullableFiniteNumber(cond.condition_thickness_mm);
  if (thicknessVal !== null) {
    tags.push({
      dimKey: "condition_thickness_mm",
      label: `${thicknessVal} mm`,
      isDiff: hasDiff("condition_thickness_mm"),
    });
  } else if (hasDiff("condition_thickness_mm")) {
    tags.push({
      dimKey: "condition_thickness_mm",
      label: NULL_DIFF_TAG_LABELS.condition_thickness_mm!,
      isDiff: true,
    });
  }

  // 7. condition_frequency_hz
  const freqVal = toNullableFiniteNumber(cond.condition_frequency_hz);
  if (freqVal !== null) {
    tags.push({
      dimKey: "condition_frequency_hz",
      label: `${freqVal} Hz`,
      isDiff: hasDiff("condition_frequency_hz"),
    });
  } else if (hasDiff("condition_frequency_hz")) {
    tags.push({
      dimKey: "condition_frequency_hz",
      label: NULL_DIFF_TAG_LABELS.condition_frequency_hz!,
      isDiff: true,
    });
  }

  // 8. specimen_code
  const specimenVal = toNullableTrimmedString(cond.specimen_code);
  if (specimenVal !== null) {
    tags.push({
      dimKey: "specimen_code",
      label: `试样 ${specimenVal}`,
      isDiff: hasDiff("specimen_code"),
    });
  } else if (hasDiff("specimen_code")) {
    tags.push({
      dimKey: "specimen_code",
      label: NULL_DIFF_TAG_LABELS.specimen_code!,
      isDiff: true,
    });
  }

  // 9. Safe extra condition fields (strictly excluding stat_* case-insensitively and _*)
  appendSafeExtraTags(tags, cond.condition_extra_json);

  return tags;
}
