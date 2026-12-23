"""Regression tests for Wave 7F legacy pure-DOM console condition intelligence."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from polymer_kb.api.ui import render_web_ui_html


def _extract_script(page: str) -> str:
    match = re.search(r"<script>\s*(.*?)\s*</script>", page, re.DOTALL)
    assert match is not None, "Inline <script> block missing from ui.py"
    return match.group(1)


def _extract_fn(script: str, name: str) -> str:
    start = script.index(f"function {name}(")
    brace = script.index("{", start)
    depth = 0
    for idx in range(brace, len(script)):
        ch = script[idx]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return script[start : idx + 1]
    raise AssertionError(f"Could not extract JS function {name}")


def test_wave7f_ui_security_redlines_markers_and_js_syntax(tmp_path: Path) -> None:
    page = render_web_ui_html()

    required_markers = (
        'id="expProposalBody"',
        'id="facts-body"',
        'id="warnings"',
        'id="multi-condition-note"',
        'id="liveMultiConditionNote"',
        'id="liveStructuredBody"',
        "cond-tag",
        "cond-tag-diff",
        "function dedupeFactRows(",
        "function toNullableFiniteNumber(",
        "function analyzeMultiConditionDiffs(",
        "function formatMultiConditionWarning(",
        "function formatConditionItems(",
        "function formatConditions(",
        "function appendFactRow(",
        "同牌号同物性下该测试条件存在差异",
        "温度未标注",
        "厚度未标注",
    )
    for marker in required_markers:
        assert marker in page, f"Missing Wave 7F marker in ui.py: {marker}"

    forbidden_tokens = (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "http://",
        "https://",
        "localStorage",
        "sessionStorage",
        "fonts.googleapis",
        "unpkg.com",
        "jsdelivr",
    )
    for forbidden in forbidden_tokens:
        assert forbidden not in page, f"Forbidden token in ui.py: {forbidden}"

    ui_source = Path(__file__).resolve().parents[1] / "src" / "polymer_kb" / "api" / "ui.py"
    source_text = ui_source.read_text(encoding="utf-8")
    assert "import awr" not in source_text
    assert "from awr" not in source_text

    style_match = re.search(r"<style>\s*(.*?)\s*</style>", page, re.DOTALL)
    assert style_match is not None
    style_text = style_match.group(1)
    for class_name in (".cond-tag", ".cond-tag-diff", ".multi-condition-note"):
        assert class_name in style_text
    # Guard against tech-blue colors introduced in new condition styles.
    cond_style_slice = style_text[style_text.index(".cond-tags") : style_text.index(".meta {")]
    for bad_color in ("#007", "#00f", "#2563eb", "#3b82f6", "#1d4ed8", "#184e8e", "#e7f0fb"):
        assert bad_color not in cond_style_slice.lower()

    script = _extract_script(page)
    assert "dedupeFactRows(rawFacts)" in script
    assert "dedupeFactRows(rawRows)" in script
    assert "fillTags(\"warnings\", payload.warnings, \"tag warning\");" in script

    node = shutil.which("node")
    assert node is not None, "node is required to validate inline JS syntax"
    js_path = tmp_path / "ui_wave7f.js"
    js_path.write_text(script, encoding="utf-8")
    proc = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_wave7f_node_dedupe_diffs_tolerances_and_extra_conditions(tmp_path: Path) -> None:
    page = render_web_ui_html()
    script = _extract_script(page)
    node = shutil.which("node")
    assert node is not None, "node is required for JS unit checks"

    fns = (
        "dedupeFactRows",
        "toNullableFiniteNumber",
        "normalizeConditionKey",
        "condFieldEqual",
        "conditionsEqual",
        "formatConditionDiffValue",
        "analyzeMultiConditionDiffs",
        "formatMultiConditionWarning",
        "extractSafeExtraConditionItems",
        "formatConditionItems",
        "formatConditions",
        "formatRaw",
        "formatSi",
        "formatTrust",
        "appendFactRow",
    )
    extracted = "\n\n".join(_extract_fn(script, name) for name in fns)

    harness = (
        "const assert = require('assert');\n"
        "function createEl(tag) {\n"
        "  return {\n"
        "    tagName: tag.toUpperCase(),\n"
        "    className: '',\n"
        "    textContent: '',\n"
        "    title: '',\n"
        "    children: [],\n"
        "    appendChild(child) { this.children.push(child); return child; }\n"
        "  };\n"
        "}\n"
        "const document = { createElement: createEl };\n"
        "function citationButton(docId, blockId, pageNo, propId) {\n"
        "  const el = createEl('button');\n"
        "  el.className = 'cite-pill';\n"
        "  el.textContent = blockId || propId || docId || 'cite';\n"
        "  return el;\n"
        "}\n"
        + extracted
        + "\n"
        r"""
// 1. Conservative dedupeFactRows by prop_id (non-mutating, order-preserving)
const r1 = { prop_id: 'p1', canonical_grade: 'G1', match_certainty: 'exact' };
const r2 = { prop_id: 'p2', canonical_grade: 'G2', match_certainty: 'exact' };
const r1Dup = { prop_id: 'p1', canonical_grade: 'G1', match_certainty: 'possible_overlap' };
const rNoIdA = { canonical_grade: 'NoIdA', match_certainty: 'exact' };
const rNoIdB = { prop_id: '  ', canonical_grade: 'NoIdB', match_certainty: 'exact' };
const deduped = dedupeFactRows([r1, r2, rNoIdA, r1Dup, rNoIdB]);
assert.strictEqual(deduped.length, 4);
assert.deepStrictEqual(
  deduped.map((r) => r.canonical_grade),
  ['G1', 'G2', 'NoIdA', 'NoIdB']
);
assert.strictEqual(deduped[0].match_certainty, 'possible_overlap');
assert.strictEqual(r1.match_certainty, 'exact', 'caller input must not be mutated');

// Reverse order: first is possible_overlap, duplicate is exact -> keep possible_overlap
const r3 = { prop_id: 'p3', match_certainty: 'possible_overlap' };
const r3Dup = { prop_id: 'p3', match_certainty: 'exact' };
const dedupedRev = dedupeFactRows([r3, r3Dup]);
assert.strictEqual(dedupedRev.length, 1);
assert.strictEqual(dedupedRev[0].match_certainty, 'possible_overlap');

// 2. Makrolon 2805 1.6 mm vs 3.0 mm -> thickness diff ONLY for Makrolon 2805
const bucketsMak = [
  {
    grade_id: 'g_2805',
    canonical_grade: 'Makrolon 2805',
    property_name_std: 'ul94_rating',
    value_role_bucket: 'typical_or_nominal',
    conditions: { condition_state: 'dry', condition_thickness_mm: 1.6 }
  },
  {
    grade_id: 'g_2805',
    canonical_grade: 'Makrolon 2805',
    property_name_std: 'ul94_rating',
    value_role_bucket: 'typical_or_nominal',
    conditions: { condition_state: 'dry', condition_thickness_mm: 3.0 }
  },
  {
    grade_id: 'g_2405',
    canonical_grade: 'Makrolon 2405',
    property_name_std: 'ul94_rating',
    value_role_bucket: 'typical_or_nominal',
    conditions: { condition_state: 'dry', condition_thickness_mm: 1.6 }
  }
];
const makAnalysis = analyzeMultiConditionDiffs(bucketsMak, []);
assert.strictEqual(makAnalysis.diffs.length, 1);
assert.strictEqual(makAnalysis.diffs[0].grade, 'Makrolon 2805');
assert.deepStrictEqual(makAnalysis.diffs[0].diffDims, ['condition_thickness_mm']);
assert.ok(makAnalysis.diffDimsMap['g_2805\u0001ul94_rating'].condition_thickness_mm);
assert.strictEqual(makAnalysis.diffDimsMap['g_2405\u0001ul94_rating'], undefined);
assert.strictEqual(
  formatMultiConditionWarning(makAnalysis.diffs),
  '多条件桶提示：Makrolon 2805 的 ul94_rating 命中不同试样厚度（1.6 mm、3 mm），请勿直接混比。'
);

// 3. Role-only split (typical vs min, same conditions) -> 0 diffs
const roleBuckets = [
  {
    grade_id: 'g_pa66',
    canonical_grade: 'Zytel 70G33L',
    property_name_std: 'tensile_strength',
    value_role_bucket: 'typical_or_nominal',
    conditions: { condition_state: 'dry', condition_temp_c: 23, test_standard_family: 'ISO' }
  },
  {
    grade_id: 'g_pa66',
    canonical_grade: 'Zytel 70G33L',
    property_name_std: 'tensile_strength',
    value_role_bucket: 'min',
    conditions: { condition_state: 'dry', condition_temp_c: 23, test_standard_family: 'ISO' }
  }
];
const roleAnalysis = analyzeMultiConditionDiffs(roleBuckets, []);
assert.strictEqual(roleAnalysis.diffs.length, 0);
assert.strictEqual(formatMultiConditionWarning(roleAnalysis.diffs), '');

// 4. Tolerance checks mirroring domain/conditions.py
assert.strictEqual(condFieldEqual('condition_temp_c', 23, 24.5), true);
assert.strictEqual(condFieldEqual('condition_temp_c', 23, 25.0), true);
assert.strictEqual(condFieldEqual('condition_temp_c', 23, 25.1), false);
assert.strictEqual(condFieldEqual('condition_temp_c', 0, null), false);
assert.strictEqual(condFieldEqual('condition_temp_c', null, undefined), true);
assert.strictEqual(condFieldEqual('condition_humidity_pct', 50, 55), true);
assert.strictEqual(condFieldEqual('condition_humidity_pct', 50, 55.1), false);
assert.strictEqual(condFieldEqual('condition_thickness_mm', 1.6, 1.65), true);
assert.strictEqual(condFieldEqual('condition_thickness_mm', 1.6, 1.66), false);
assert.strictEqual(condFieldEqual('condition_load_mpa', 0.45, 0.50), true);
assert.strictEqual(condFieldEqual('condition_load_mpa', 0.45, 1.80), false);
assert.strictEqual(condFieldEqual('condition_frequency_hz', 100, 105), true);
assert.strictEqual(condFieldEqual('condition_frequency_hz', 100, 106), false);
assert.strictEqual(condFieldEqual('specimen_code', '1A', '1B'), false);
assert.strictEqual(condFieldEqual('specimen_code', '1A', '1A'), true);
assert.strictEqual(condFieldEqual('test_standard_family', 'ISO', 'ASTM'), false);
assert.strictEqual(condFieldEqual('condition_state', undefined, 'unspecified'), true);
assert.strictEqual(condFieldEqual('condition_state', 'dry', 'conditioned'), false);

// 23 vs 24.5 C -> no diff
const tempClose = analyzeMultiConditionDiffs([], [
  { grade_id: 'g1', canonical_grade: 'G1', property_name_std: 'modulus', conditions: { condition_state: 'dry', condition_temp_c: 23 } },
  { grade_id: 'g1', canonical_grade: 'G1', property_name_std: 'modulus', conditions: { condition_state: 'dry', condition_temp_c: 24.5 } }
]);
assert.strictEqual(tempClose.diffs.length, 0);

// 0 vs null C -> diff + "温度未标注"
const tempZeroNull = analyzeMultiConditionDiffs([], [
  { grade_id: 'g1', canonical_grade: 'G1', property_name_std: 'impact', conditions: { condition_state: 'dry', condition_temp_c: 0 } },
  { grade_id: 'g1', canonical_grade: 'G1', property_name_std: 'impact', conditions: { condition_state: 'dry', condition_temp_c: null } }
]);
assert.strictEqual(tempZeroNull.diffs.length, 1);
assert.deepStrictEqual(tempZeroNull.diffs[0].diffDims, ['condition_temp_c']);
const zeroItems = formatConditionItems({ condition_state: 'dry', condition_temp_c: 0 }, tempZeroNull.diffDimsMap['g1\u0001impact']);
assert.ok(zeroItems.some((it) => it.text === '0 °C' && it.isDiff === true));
const nullItems = formatConditionItems({ condition_state: 'dry', condition_temp_c: null }, tempZeroNull.diffDimsMap['g1\u0001impact']);
assert.ok(nullItems.some((it) => it.text === '温度未标注' && it.isDiff === true));

// Truncation when > 3 groups
const manyBuckets = [];
for (let k = 1; k <= 4; k += 1) {
  manyBuckets.push({ grade_id: 'gm' + k, canonical_grade: 'Grade' + k, property_name_std: 'ul94_rating', conditions: { condition_state: 'dry', condition_thickness_mm: 0.8 } });
  manyBuckets.push({ grade_id: 'gm' + k, canonical_grade: 'Grade' + k, property_name_std: 'ul94_rating', conditions: { condition_state: 'dry', condition_thickness_mm: 1.6 } });
}
const manyAnalysis = analyzeMultiConditionDiffs(manyBuckets, []);
assert.strictEqual(manyAnalysis.diffs.length, 4);
const manyWarn = formatMultiConditionWarning(manyAnalysis.diffs);
assert.ok(manyWarn.includes('… 等 4 组'), manyWarn);

// 5. condition_extra_json safe filtering (strips stat_* and _*)
const extraCond = {
  condition_state: 'dry',
  condition_temp_c: 23,
  condition_extra_json: {
    stat_mean_si: 155.2,
    stat_sd_si: 4.1,
    stat_unit: 'MPa',
    stat_basis: 'n=5',
    stat_custom: 'hidden',
    _internal_flag: true,
    aging: '1000h@85C',
    direction: 'MD',
    color: 'natural',
    rate: '5 mm/min',
    medium: ['water', 'glycol'],
    very_long: 'x'.repeat(80),
    nested_obj: { bad: 1 }
  }
};
const condText = formatConditions(extraCond);
assert.ok(!condText.includes('155.2'), condText);
assert.ok(!condText.includes('stat_'), condText);
assert.ok(!condText.includes('_internal_flag'), condText);
assert.ok(!condText.includes('nested_obj'), condText);
assert.ok(condText.includes('老化: 1000h@85C'), condText);
assert.ok(condText.includes('方向: MD'), condText);
assert.ok(condText.includes('颜色: natural'), condText);
assert.ok(condText.includes('速率: 5 mm/min'), condText);
assert.ok(condText.includes('介质: water/glycol'), condText);
const extraItems = formatConditionItems(extraCond, null);
const longItem = extraItems.find((it) => it.field === 'extra:very_long');
assert.ok(longItem && longItem.text.length === 48 && longItem.text.endsWith('…'));

// 6. appendFactRow renders pure-DOM cond-tag & cond-tag-diff chips
const tbody = createEl('tbody');
appendFactRow(
  tbody,
  {
    grade_id: 'g1',
    canonical_grade: 'G1',
    property_name_std: 'impact',
    raw_value_str: '10',
    raw_unit: 'kJ/m2',
    conditions: { condition_state: 'dry', condition_temp_c: null }
  },
  {},
  tempZeroNull.diffDimsMap
);
assert.strictEqual(tbody.children.length, 1);
const condTd = tbody.children[0].children[4];
assert.strictEqual(condTd.children.length, 1);
const tagWrap = condTd.children[0];
assert.strictEqual(tagWrap.className, 'cond-tags');
const dryChip = tagWrap.children.find((ch) => ch.textContent === '干态');
const missTempChip = tagWrap.children.find((ch) => ch.textContent === '温度未标注');
assert.ok(dryChip && dryChip.className === 'cond-tag');
assert.ok(missTempChip && missTempChip.className === 'cond-tag cond-tag-diff');
assert.strictEqual(missTempChip.title, '同牌号同物性下该测试条件存在差异');

// 7. P1-5: Empty string / NaN / Infinity / boolean never coerced to 0 or blank " °C"
assert.strictEqual(toNullableFiniteNumber(''), null);
assert.strictEqual(toNullableFiniteNumber('   '), null);
assert.strictEqual(toNullableFiniteNumber('abc'), null);
assert.strictEqual(toNullableFiniteNumber(NaN), null);
assert.strictEqual(toNullableFiniteNumber(Infinity), null);
assert.strictEqual(toNullableFiniteNumber(true), null);
assert.strictEqual(toNullableFiniteNumber(0), 0);
assert.strictEqual(toNullableFiniteNumber('0'), 0);
assert.strictEqual(condFieldEqual('condition_temp_c', '', 0), false);
assert.strictEqual(condFieldEqual('condition_temp_c', '', null), true);
assert.strictEqual(condFieldEqual('condition_temp_c', 'abc', 'abc'), true);
assert.strictEqual(condFieldEqual('condition_temp_c', NaN, NaN), true);
assert.strictEqual(condFieldEqual('condition_temp_c', Infinity, null), true);
assert.strictEqual(condFieldEqual('condition_state', '  ', 'unspecified'), true);
assert.strictEqual(condFieldEqual('specimen_code', '   ', null), true);
assert.strictEqual(condFieldEqual('test_standard_family', ' ISO ', 'ISO'), true);
assert.strictEqual(formatConditionDiffValue('condition_temp_c', ''), '未标注');
assert.strictEqual(formatConditionDiffValue('condition_temp_c', 'abc'), '未标注');
assert.strictEqual(formatConditionDiffValue('condition_temp_c', NaN), '未标注');
assert.strictEqual(formatConditionDiffValue('condition_state', 'constructor'), 'constructor');
assert.strictEqual(formatConditionDiffValue('condition_state', 'toString'), 'toString');
const blankTempItems = formatConditionItems(
  { condition_state: 'dry', condition_temp_c: '' },
  { condition_temp_c: true }
);
assert.ok(blankTempItems.some((it) => it.text === '温度未标注' && it.isDiff === true));
assert.ok(!blankTempItems.some((it) => it.text.trim() === '°C'));
const nanTempItems = formatConditionItems(
  { condition_state: 'dry', condition_temp_c: NaN, condition_humidity_pct: '  ' },
  { condition_temp_c: true, condition_humidity_pct: true }
);
assert.ok(nanTempItems.some((it) => it.text === '温度未标注' && it.isDiff === true));
assert.ok(nanTempItems.some((it) => it.text === '湿度未标注' && it.isDiff === true));

// 8. P1-6 & P2-5: Prototype-safe lookups and case-insensitive stat_* blocking
assert.strictEqual(formatConditions({ condition_state: 'constructor' }), 'constructor');
assert.strictEqual(formatConditions({ condition_state: 'toString' }), 'toString');
assert.ok(!formatConditions({ condition_state: 'constructor' }).includes('native code'));
const protoExtraItems = extractSafeExtraConditionItems({
  toString: 'foo',
  hasOwnProperty: 'abc',
  STAT_MEAN_SI: 12,
  Stat_Custom: 'hidden',
  _internal: 'skip'
});
assert.deepStrictEqual(
  protoExtraItems.map((it) => it.text),
  ['toString: foo', 'hasOwnProperty: abc']
);
// Ensure grade/property named 'constructor' or 'toString' never crashes grouping
const protoGroupAnalysis = analyzeMultiConditionDiffs([], [
  { grade_id: 'constructor', canonical_grade: 'constructor', property_name_std: 'toString', conditions: { condition_state: 'dry', condition_thickness_mm: 1.6 } },
  { grade_id: 'constructor', canonical_grade: 'constructor', property_name_std: 'toString', conditions: { condition_state: 'dry', condition_thickness_mm: 3.0 } }
]);
assert.strictEqual(protoGroupAnalysis.diffs.length, 1);

console.log('OK');
"""
    )
    harness_path = tmp_path / "verify_wave7f.js"
    harness_path.write_text(harness, encoding="utf-8")
    proc = subprocess.run([node, str(harness_path)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr or proc.stdout
    assert proc.stdout.strip() == "OK"
