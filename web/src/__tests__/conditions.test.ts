import { describe, expect, it } from "vitest";
import type { ConditionBucketGroup, ConditionEcho, GatedPropertyFact } from "../api/types";
import {
  GENERIC_MULTI_CONDITION_WARNING,
  analyzeMultiConditionDiffs,
  condFieldEqual,
  conditionsEqual,
  dedupeGatedFacts,
  formatConditionTagItems,
  formatMultiConditionWarning,
  makeConditionGroupKey,
  toNullableFiniteNumber,
  valueRoleBucket,
} from "../utils/conditions";
import { formatConditionTags } from "../utils/format";

function makeCond(overrides: Partial<ConditionEcho> = {}): ConditionEcho {
  return {
    test_standard_raw: null,
    test_standard_family: null,
    specimen_code: null,
    condition_state: "dry",
    condition_temp_c: 23,
    condition_humidity_pct: null,
    condition_load_mpa: null,
    condition_thickness_mm: null,
    condition_frequency_hz: null,
    condition_extra_json: {},
    ...overrides,
  };
}

function makeFact(overrides: Partial<GatedPropertyFact> = {}): GatedPropertyFact {
  return {
    prop_id: "prop_1",
    doc_id: "doc_1",
    doc_revision: "rev1",
    block_id: "blk_1",
    grade_id: "g_1",
    canonical_grade: "Makrolon 2805",
    polymer_family: "PC",
    manufacturer: "Covestro",
    property_category: "Flame",
    property_name_std: "ul94_rating",
    property_name_raw: "UL94",
    value_role: "typical",
    raw_value_str: "V-0",
    raw_unit: null,
    value_relation: "exact",
    si_lower: null,
    si_lower_inclusive: true,
    si_upper: null,
    si_upper_inclusive: true,
    is_approximate: false,
    si_unit: "enum",
    enum_value_std: "V-0",
    trust_level: "expert_verified",
    review_status: "approved",
    scope_tag: "public",
    match_certainty: "strict_guaranteed",
    predicate_idx: 0,
    conditions: makeCond(),
    citation: {
      doc_id: "doc_1",
      block_id: "blk_1",
      evidence_quote: "V-0",
      evidence_page: 1,
      evidence_bbox: null,
      source_row_idx: 0,
      source_col_idx: 0,
      bound_col_header: null,
      bound_footnote_markers: [],
    },
    ...overrides,
  };
}

function makeBucket(
  overrides: Partial<ConditionBucketGroup> = {},
): ConditionBucketGroup {
  return {
    grade_id: "g_2805",
    canonical_grade: "Makrolon 2805",
    property_name_std: "ul94_rating",
    value_role_bucket: "typical_or_nominal",
    conditions: makeCond({ condition_state: "unspecified", condition_temp_c: null }),
    facts: [],
    multi_source_values: false,
    ...overrides,
  };
}

describe("conditions utils", () => {
  it("dedupeGatedFacts removes duplicates preserving order and merges match_certainty conservatively", () => {
    const f1Strict = makeFact({ prop_id: "p_a", predicate_idx: 0, match_certainty: "strict_guaranteed" });
    const f2 = makeFact({ prop_id: "p_b", predicate_idx: 0, match_certainty: "strict_guaranteed" });
    const f1Overlap = makeFact({ prop_id: "p_a", predicate_idx: 1, match_certainty: "possible_overlap" });
    const fMissing1 = makeFact({ prop_id: "", predicate_idx: 0 });
    const fMissing2 = makeFact({ prop_id: "", predicate_idx: 1 });

    const deduped = dedupeGatedFacts([f1Strict, f2, f1Overlap, fMissing1, fMissing2]);

    expect(deduped).toHaveLength(4);
    expect(deduped.map((r) => r.prop_id)).toEqual(["p_a", "p_b", "", ""]);
    expect(deduped[0].match_certainty).toBe("possible_overlap");
    expect(deduped[0].predicate_idx).toBe(0);
    // Original object must not be mutated
    expect(f1Strict.match_certainty).toBe("strict_guaranteed");
    expect(deduped[1].match_certainty).toBe("strict_guaranteed");

    // Reverse order: possible_overlap followed by strict_guaranteed stays possible_overlap
    const rev = dedupeGatedFacts([f1Overlap, f1Strict]);
    expect(rev).toHaveLength(1);
    expect(rev[0].match_certainty).toBe("possible_overlap");

    // All strict stays strict
    const strictOnly = dedupeGatedFacts([f1Strict, makeFact({ prop_id: "p_a", predicate_idx: 1 })]);
    expect(strictOnly).toHaveLength(1);
    expect(strictOnly[0].match_certainty).toBe("strict_guaranteed");
  });

  it("identifies Makrolon 2805 thickness diff without flagging Makrolon 2405", () => {
    const buckets: ConditionBucketGroup[] = [
      makeBucket({
        grade_id: "g_2805",
        canonical_grade: "Makrolon 2805",
        property_name_std: "ul94_rating",
        conditions: makeCond({
          condition_state: "unspecified",
          condition_temp_c: null,
          condition_thickness_mm: 1.6,
        }),
      }),
      makeBucket({
        grade_id: "g_2805",
        canonical_grade: "Makrolon 2805",
        property_name_std: "ul94_rating",
        conditions: makeCond({
          condition_state: "unspecified",
          condition_temp_c: null,
          condition_thickness_mm: 3.0,
        }),
      }),
      makeBucket({
        grade_id: "g_2405",
        canonical_grade: "Makrolon 2405",
        property_name_std: "ul94_rating",
        conditions: makeCond({
          condition_state: "unspecified",
          condition_temp_c: null,
          condition_thickness_mm: 1.6,
        }),
      }),
    ];

    const diffs = analyzeMultiConditionDiffs({ buckets });
    expect(diffs).toHaveLength(1);
    expect(diffs[0].groupKey).toBe(makeConditionGroupKey("g_2805", "ul94_rating"));
    expect(Array.from(diffs[0].diffDimensions)).toEqual(["condition_thickness_mm"]);
    expect(diffs[0].dimensionValues.condition_thickness_mm).toEqual(["1.6 mm", "3 mm"]);

    const msg = formatMultiConditionWarning(diffs);
    expect(msg).toBe(
      "多条件桶提示：Makrolon 2805 的 UL94 阻燃等级命中不同试样厚度（1.6 mm、3 mm），请勿直接混比。",
    );
  });

  it("does NOT flag role-only splits with identical test conditions", () => {
    const buckets: ConditionBucketGroup[] = [
      makeBucket({
        grade_id: "g_1",
        canonical_grade: "Zytel 70G33L",
        property_name_std: "tensile_strength",
        value_role_bucket: "typical_or_nominal",
        conditions: makeCond({ condition_state: "dry", condition_temp_c: 23 }),
      }),
      makeBucket({
        grade_id: "g_1",
        canonical_grade: "Zytel 70G33L",
        property_name_std: "tensile_strength",
        value_role_bucket: "min",
        conditions: makeCond({ condition_state: "dry", condition_temp_c: 23 }),
      }),
    ];

    const diffs = analyzeMultiConditionDiffs({ buckets });
    expect(diffs).toHaveLength(0);
    expect(formatMultiConditionWarning(diffs)).toBe(GENERIC_MULTI_CONDITION_WARNING);
  });

  it("enforces exact NULL-aware tolerance boundaries matching backend conditions.py", () => {
    // 23 C vs 24.5 C is within TEMP_ABS_TOL_C = 2.0 -> NO diff
    const withinTol = analyzeMultiConditionDiffs({
      facts: [
        makeFact({
          prop_id: "p1",
          property_name_std: "tensile_strength",
          conditions: makeCond({ condition_temp_c: 23 }),
        }),
        makeFact({
          prop_id: "p2",
          property_name_std: "tensile_strength",
          conditions: makeCond({ condition_temp_c: 24.5 }),
        }),
      ],
    });
    expect(withinTol).toHaveLength(0);

    // 23 C vs 80 C -> temp diff
    const outsideTol = analyzeMultiConditionDiffs({
      facts: [
        makeFact({
          prop_id: "p1",
          canonical_grade: "Zytel 70G33L",
          property_name_std: "tensile_strength",
          conditions: makeCond({ condition_state: "dry", condition_temp_c: 23 }),
        }),
        makeFact({
          prop_id: "p2",
          canonical_grade: "Zytel 70G33L",
          property_name_std: "tensile_strength",
          conditions: makeCond({ condition_state: "conditioned", condition_temp_c: 80 }),
        }),
      ],
    });
    expect(outsideTol).toHaveLength(1);
    expect(formatMultiConditionWarning(outsideTol)).toBe(
      "多条件桶提示：Zytel 70G33L 的 拉伸强度命中不同干湿态（干态、调湿态）与温度（23 °C、80 °C），请勿直接混比。",
    );

    // 0 C vs null -> ALWAYS unequal, null row gets "温度未标注" diff tag
    const zeroVsNull = analyzeMultiConditionDiffs({
      facts: [
        makeFact({
          prop_id: "p_zero",
          property_name_std: "notched_impact_kj_m2",
          conditions: makeCond({ condition_temp_c: 0 }),
        }),
        makeFact({
          prop_id: "p_null",
          property_name_std: "notched_impact_kj_m2",
          conditions: makeCond({ condition_temp_c: null }),
        }),
      ],
    });
    expect(zeroVsNull).toHaveLength(1);
    expect(zeroVsNull[0].diffDimensions.has("condition_temp_c")).toBe(true);
    expect(zeroVsNull[0].dimensionValues.condition_temp_c).toEqual(["0 °C", "未标注"]);

    const nullTags = formatConditionTagItems(
      makeCond({ condition_temp_c: null }),
      zeroVsNull[0].diffDimensions,
    );
    const nullTempTag = nullTags.find((t) => t.dimKey === "condition_temp_c");
    expect(nullTempTag).toEqual({
      dimKey: "condition_temp_c",
      label: "温度未标注",
      isDiff: true,
    });

    const zeroTags = formatConditionTagItems(
      makeCond({ condition_temp_c: 0 }),
      zeroVsNull[0].diffDimensions,
    );
    expect(zeroTags.find((t) => t.dimKey === "condition_temp_c")).toEqual({
      dimKey: "condition_temp_c",
      label: "0 °C",
      isDiff: true,
    });
  });

  it("summarizes multiple diff groups with maxItems truncation", () => {
    const diffs = [1, 2, 3, 4].map((i) => ({
      groupKey: makeConditionGroupKey(`g_${i}`, "ul94_rating"),
      gradeId: `g_${i}`,
      canonicalGrade: `Grade ${i}`,
      propertyNameStd: "ul94_rating",
      diffDimensions: new Set<"condition_thickness_mm">(["condition_thickness_mm"]),
      dimensionValues: { condition_thickness_mm: ["0.8 mm", "1.6 mm"] },
    }));
    const msg = formatMultiConditionWarning(diffs, 3);
    expect(msg).toContain("Grade 1");
    expect(msg).toContain("Grade 3");
    expect(msg).not.toContain("Grade 4");
    expect(msg).toContain("等 4 组");
    expect(msg.endsWith("，请勿直接混比不同条件下的数值。")).toBe(true);
  });

  it("formats safe condition_extra_json excluding stat_* and _* keys", () => {
    const cond = makeCond({
      condition_state: "dry",
      condition_temp_c: 23,
      condition_extra_json: {
        stat_mean_si: 120.5,
        stat_sd_si: 3.2,
        stat_unit: "MPa",
        stat_basis: "n=5",
        _internal: "secret",
        aging_condition: "1000h @ 85°C",
        direction: "MD",
        empty_str: "   ",
        empty_arr: [],
        null_val: null,
        xss_note: "<script>alert(1)</script>",
      },
    });

    const tags = formatConditionTags(cond);
    expect(tags).toContain("老化: 1000h @ 85°C");
    expect(tags).toContain("方向: MD");
    expect(tags).toContain("xss_note: <script>alert(1)</script>");
    expect(tags.some((t) => t.includes("stat_"))).toBe(false);
    expect(tags.some((t) => t.includes("_internal"))).toBe(false);
    expect(tags.some((t) => t.includes("empty_"))).toBe(false);
    expect(tags.some((t) => t.includes("null_val"))).toBe(false);
  });

  it("skips nested objects, object-containing arrays, and case-insensitive STAT_* keys in extra JSON", () => {
    const cond = makeCond({
      condition_extra_json: {
        STAT_MEAN_SI: 150.2,
        Stat_Sd: 4.1,
        note_obj: { stat_mean_si: 155.2 },
        note_arr_obj: [{ stat_sd_si: 3.2 }],
        valid_arr: ["A", 2, true],
      },
    });
    const tags = formatConditionTags(cond);
    expect(tags).toContain("valid_arr: A, 2, true");
    expect(tags.some((t) => t.toLowerCase().includes("stat_"))).toBe(false);
    expect(tags.some((t) => t.includes("note_obj"))).toBe(false);
    expect(tags.some((t) => t.includes("note_arr_obj"))).toBe(false);
  });

  it("never coerces empty strings or non-finite values to 0 and keeps NULL-aware parity", () => {
    expect(toNullableFiniteNumber("")).toBeNull();
    expect(toNullableFiniteNumber("   ")).toBeNull();
    expect(toNullableFiniteNumber("abc")).toBeNull();
    expect(toNullableFiniteNumber(Number.NaN)).toBeNull();
    expect(toNullableFiniteNumber(Number.POSITIVE_INFINITY)).toBeNull();
    expect(toNullableFiniteNumber(true)).toBeNull();
    expect(toNullableFiniteNumber(0)).toBe(0);
    expect(toNullableFiniteNumber("0")).toBe(0);

    expect(condFieldEqual("condition_temp_c", "", 0)).toBe(false);
    expect(condFieldEqual("condition_temp_c", "", null)).toBe(true);
    expect(condFieldEqual("condition_temp_c", "abc", "abc")).toBe(true);
    expect(condFieldEqual("condition_temp_c", Number.NaN, Number.NaN)).toBe(true);
    expect(condFieldEqual("condition_temp_c", Number.POSITIVE_INFINITY, null)).toBe(true);

    expect(
      conditionsEqual(
        makeCond({ condition_state: "" as unknown as ConditionEcho["condition_state"] }),
        makeCond({ condition_state: "unspecified" }),
      ),
    ).toBe(true);

    const blankTempTags = formatConditionTagItems(
      makeCond({ condition_temp_c: "" as unknown as number }),
      new Set(["condition_temp_c"]),
    );
    expect(blankTempTags.find((t) => t.dimKey === "condition_temp_c")?.label).toBe("温度未标注");
    expect(blankTempTags.some((t) => t.label.trim() === "°C")).toBe(false);

    const emptySpecimenDiff = analyzeMultiConditionDiffs({
      facts: [
        makeFact({
          prop_id: "sp_1",
          conditions: makeCond({ specimen_code: "" as unknown as string }),
        }),
        makeFact({
          prop_id: "sp_2",
          conditions: makeCond({ specimen_code: "1A" }),
        }),
      ],
    });
    expect(emptySpecimenDiff).toHaveLength(1);
    expect(emptySpecimenDiff[0].dimensionValues.specimen_code).toEqual(["未标注", "1A"]);
  });

  it("guards prototype-key lookups against [native code] / [object Object] corruption", () => {
    const parsedExtra = JSON.parse(
      '{"toString":"foo","hasOwnProperty":"bar","constructor":"baz","__proto__":"qux"}',
    ) as Record<string, unknown>;
    const cond = makeCond({
      condition_state: "constructor" as unknown as ConditionEcho["condition_state"],
      condition_extra_json: parsedExtra,
    });
    const tags = formatConditionTags(cond);
    expect(tags).toContain("constructor");
    expect(tags).toContain("toString: foo");
    expect(tags).toContain("hasOwnProperty: bar");
    expect(tags).toContain("constructor: baz");
    expect(tags.some((t) => t.includes("native code"))).toBe(false);
    expect(tags.some((t) => t.includes("[object Object]"))).toBe(false);

    expect(valueRoleBucket("typical")).toBe("typical_or_nominal");
    expect(valueRoleBucket("nominal")).toBe("typical_or_nominal");
    expect(valueRoleBucket("constructor")).toBe("constructor");
    expect(valueRoleBucket("toString")).toBe("tostring");
  });

  it("matches pg_gate bucketing on frequency, specimen_code, and test_standard_family", () => {
    expect(
      conditionsEqual(
        makeCond({ test_standard_raw: "ISO 527-1", test_standard_family: "ISO 527" }),
        makeCond({ test_standard_raw: "ISO 527-2", test_standard_family: "ISO 527" }),
      ),
    ).toBe(true);
    expect(
      conditionsEqual(
        makeCond({ condition_frequency_hz: 100 }),
        makeCond({ condition_frequency_hz: 1000 }),
      ),
    ).toBe(false);
    expect(
      conditionsEqual(
        makeCond({ specimen_code: "1A" }),
        makeCond({ specimen_code: "1B" }),
      ),
    ).toBe(false);
  });
});
