"""Deterministic statistical DoE engine (Wave 6D Track 1).

Uses Python stdlib + numpy only: zero LLM calls, zero DB/network IO, zero IO at import time.
"""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np

from polymer_kb.domain.properties import PROPERTY_VOCABULARY, canonicalize_ul94_rating
from polymer_kb.experiments.analytics import (
    _UL94_RANK,
    _evaluate_target_gap,
    _prop_enum_value,
    _prop_numeric_value,
    _target_si_value,
)
from polymer_kb.experiments.models import (
    DoeCandidateRun,
    DoeFactorSummary,
    DoeRecommendation,
    ProjectAnalysisSnapshot,
    RunSummary,
    TargetSpecItem,
)

DoeMethod = Literal[
    "orthogonal_l4",
    "orthogonal_l8",
    "orthogonal_l9",
    "rsm_ccd",
    "steepest_ascent",
    "insufficient_data",
]

_VALID_METHODS: frozenset[str] = frozenset(
    {
        "orthogonal_l4",
        "orthogonal_l8",
        "orthogonal_l9",
        "rsm_ccd",
        "steepest_ascent",
    }
)

_TEMP_CONSTRAINT_KEYS: tuple[str, ...] = (
    "max_melt_temp_c",
    "max_temp_c",
    "max_barrel_temp_c",
    "max_cure_temp_c",
)

_PRIORITY_WEIGHT: dict[str, float] = {
    "must": 2.0,
    "should": 1.0,
    "nice": 0.5,
}

# Classic Taguchi orthogonal arrays (0-indexed levels).
_ORTHOGONAL_L4: tuple[tuple[int, ...], ...] = (
    (0, 0, 0),
    (0, 1, 1),
    (1, 0, 1),
    (1, 1, 0),
)

_ORTHOGONAL_L8: tuple[tuple[int, ...], ...] = (
    (0, 0, 0, 0, 0, 0, 0),
    (0, 0, 0, 1, 1, 1, 1),
    (0, 1, 1, 0, 0, 1, 1),
    (0, 1, 1, 1, 1, 0, 0),
    (1, 0, 1, 0, 1, 0, 1),
    (1, 0, 1, 1, 0, 1, 0),
    (1, 1, 0, 0, 1, 1, 0),
    (1, 1, 0, 1, 0, 0, 1),
)

_ORTHOGONAL_L9: tuple[tuple[int, ...], ...] = (
    (0, 0, 0, 0),
    (0, 1, 1, 2),
    (0, 2, 2, 1),
    (1, 0, 1, 1),
    (1, 1, 2, 0),
    (1, 2, 0, 2),
    (2, 0, 2, 2),
    (2, 1, 0, 1),
    (2, 2, 1, 0),
)

_NUM_PARSE_RE = re.compile(r"^\s*([-+]?\d+(?:\.\d+)?)")
_TEMP_RAW_UNIT_RE = re.compile(
    r"^\s*[-+]?\d+(?:\.\d+)?\s*(°[cfCF]|℃|℉|deg\s*[cfCF]|kelvin|[cfkCFK])\s*$",
    re.IGNORECASE,
)
_TEMP_C_UNITS: frozenset[str] = frozenset({"°c", "℃", "c", "degc", "deg c", "celsius"})
_TEMP_K_UNITS: frozenset[str] = frozenset({"k", "kelvin"})
_TEMP_F_UNITS: frozenset[str] = frozenset({"°f", "℉", "f", "degf", "deg f", "fahrenheit"})
_TEMP_ALL_UNITS: frozenset[str] = _TEMP_C_UNITS | _TEMP_K_UNITS | _TEMP_F_UNITS
_RIDGE_LINEAR_ALPHA = 0.1
_RIDGE_QUAD_ALPHA = 0.15
_MIN_MATRIX_WT_PCT = 5.0
_WT_SUM_TOL = 0.1
_BLOCKER_TOL_FRAC = 0.05
_REDLINE_ADDITIVE_MARGIN = 0.5
_EPS = 1e-8


@dataclass(frozen=True)
class _FactorMeta:
    factor_key: str
    factor_kind: Literal["formulation", "process"]
    label: str
    unit: str
    material_name: str | None = None
    process_key: str | None = None
    is_temp_c: bool = False


@dataclass(frozen=True)
class _TargetMeta:
    target_key: str
    spec: TargetSpecItem
    is_enum: bool
    direction: float  # +1 higher better, -1 lower better, 0 target/range
    target_val: float
    target_upper: float | None
    weight: float
    obs_indices: tuple[int, ...]
    obs_values: tuple[float, ...]


@dataclass
class _LinearModel:
    x_mean: np.ndarray
    x_std: np.ndarray
    active_mask: np.ndarray
    y_mean: float
    y_std: float
    beta_std: np.ndarray  # length == active_mask.sum()

    def predict(self, x_row: np.ndarray) -> float:
        if not np.any(self.active_mask) or self.y_std <= _EPS:
            return self.y_mean
        z = (x_row[self.active_mask] - self.x_mean[self.active_mask]) / self.x_std[self.active_mask]
        val = self.y_mean + self.y_std * float(np.dot(z, self.beta_std))
        return val if math.isfinite(val) else self.y_mean


@dataclass
class _QuadraticModel:
    col_indices: tuple[int, ...]
    mid: np.ndarray
    half_range: np.ndarray
    weights: np.ndarray
    y_fallback: float

    def predict(self, x_row: np.ndarray) -> float:
        z = (x_row[list(self.col_indices)] - self.mid) / self.half_range
        phi = _quadratic_features(z)
        val = float(np.dot(phi, self.weights))
        return val if math.isfinite(val) else self.y_fallback


def _clean_float(value: float, digits: int = 2) -> float:
    if not math.isfinite(value):
        return 0.0
    rounded = round(float(value), digits)
    return 0.0 if rounded == 0.0 else rounded


def _fmt_num(value: float) -> str:
    cleaned = _clean_float(value, 2)
    if cleaned == int(cleaned):
        return str(int(cleaned))
    return f"{cleaned:g}"


def _extract_temp_limit(snapshot: ProjectAnalysisSnapshot) -> float | None:
    limits: list[float] = []
    for key in _TEMP_CONSTRAINT_KEYS:
        raw = snapshot.constraints.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
            limits.append(float(raw))
    return min(limits) if limits else None


def _is_temp_param(param_name: str, unit: str) -> bool:
    name_l = param_name.lower()
    if "temp" not in name_l:
        return False
    unit_l = unit.strip().lower()
    return unit_l in _TEMP_ALL_UNITS or unit_l == ""


def _to_celsius(value: float, unit: str) -> float | None:
    if not math.isfinite(value):
        return None
    unit_l = unit.strip().lower()
    if unit_l in _TEMP_C_UNITS or unit_l == "":
        return float(value)
    if unit_l in _TEMP_K_UNITS:
        return float(value) - 273.15
    if unit_l in _TEMP_F_UNITS:
        return (float(value) - 32.0) * (5.0 / 9.0)
    return None


def _from_celsius(temp_c: float, unit: str) -> float:
    unit_l = unit.strip().lower()
    if unit_l in _TEMP_K_UNITS:
        return float(temp_c) + 273.15
    if unit_l in _TEMP_F_UNITS:
        return float(temp_c) * (9.0 / 5.0) + 32.0
    return float(temp_c)


def _max_native_temp(max_temp_c: float, unit: str) -> float:
    raw = _from_celsius(max_temp_c, unit)
    # Floor at 2 decimals so _clean_float(..., 2) never rounds above max_temp_c.
    floored = math.floor((raw + 1e-9) * 100.0) / 100.0
    return _clean_float(floored, 2)


def _infer_proc_unit(si_unit: str, raw_value_str: str) -> str:
    stripped = si_unit.strip()
    if stripped:
        return stripped
    match = _TEMP_RAW_UNIT_RE.match(raw_value_str or "")
    if match:
        return match.group(1).strip()
    return ""


def _parse_process_numeric(raw_si: float | None, raw_str: str) -> float | None:
    if raw_si is not None and math.isfinite(raw_si):
        return float(raw_si)
    match = _NUM_PARSE_RE.match(raw_str)
    if match:
        val = float(match.group(1))
        if math.isfinite(val):
            return val
    return None


def _blocker_run_codes(snapshot: ProjectAnalysisSnapshot) -> set[str]:
    codes = {r.run_code for r in snapshot.redlines if r.severity == "blocker"}
    for run in snapshot.runs:
        if run.overall_status == "failed" or any(o.severity == "blocker" for o in run.outcomes):
            codes.add(run.run_code)
    return codes


def _select_baseline_run(
    snapshot: ProjectAnalysisSnapshot,
    active_runs: Sequence[RunSummary],
) -> RunSummary | None:
    non_failed = [r for r in active_runs if r.overall_status not in ("failed", "aborted")]
    if not non_failed:
        return active_runs[-1] if active_runs else None

    if snapshot.joint_best_run_code:
        for run in non_failed:
            if run.run_code == snapshot.joint_best_run_code:
                return run

    must_specs = [s for s in snapshot.target_spec if s.priority == "must"]
    should_specs = [s for s in snapshot.target_spec if s.priority == "should"]

    best_run = non_failed[-1]
    best_score: tuple[int, int, str, str] | None = None
    for run in non_failed:
        must_met = sum(1 for s in must_specs if _evaluate_target_gap(s, [run]).met)
        should_met = sum(1 for s in should_specs if _evaluate_target_gap(s, [run]).met)
        score = (must_met, should_met, run.run_date or "", run.run_code)
        if best_score is None or score > best_score:
            best_score = score
            best_run = run
    return best_run


def _detect_primary_formulation_unit(active_runs: Sequence[RunSummary]) -> str | None:
    counts: dict[str, int] = {}
    canonical_display: dict[str, str] = {}
    for run in active_runs:
        for comp in run.formulation:
            raw_unit = comp.amount_unit.strip()
            if not raw_unit:
                continue
            unit_l = raw_unit.lower()
            counts[unit_l] = counts.get(unit_l, 0) + 1
            canonical_display.setdefault(unit_l, "wt%" if unit_l == "wt%" else raw_unit)
    if not counts:
        return None
    if "wt%" in counts:
        return "wt%"
    best_l = min(counts.items(), key=lambda item: (-item[1], item[0]))[0]
    return canonical_display[best_l]


def _normalize_run_formulation(
    run: RunSummary,
    primary_unit: str,
) -> tuple[dict[str, float] | None, Literal["ok", "converted_phr", "incompatible", "empty"], dict[str, float]]:
    """Normalize a single run's formulation into ``primary_unit`` when possible."""

    valid_items: list[tuple[str, str, float, str]] = []
    for comp in run.formulation:
        mat = comp.material_name.strip()
        if not mat or not math.isfinite(comp.amount_value):
            continue
        valid_items.append((mat, comp.component_role, float(comp.amount_value), comp.amount_unit.strip().lower()))

    if not valid_items:
        return None, "empty", {}

    units = {item[3] for item in valid_items}
    primary_l = primary_unit.strip().lower()

    if units == {primary_l}:
        comp_map: dict[str, float] = {}
        matrix_contrib: dict[str, float] = {}
        for mat, role, val, _u in valid_items:
            comp_map[mat] = comp_map.get(mat, 0.0) + val
            if role == "matrix":
                matrix_contrib[mat] = matrix_contrib.get(mat, 0.0) + val
        return comp_map, "ok", matrix_contrib

    if primary_l == "wt%" and units == {"phr"}:
        total_phr = sum(item[2] for item in valid_items)
        if total_phr > _EPS and all(item[2] >= 0.0 for item in valid_items):
            comp_map = {}
            matrix_contrib = {}
            for mat, role, val, _u in valid_items:
                wt_val = _clean_float(val / total_phr * 100.0, 2)
                comp_map[mat] = _clean_float(comp_map.get(mat, 0.0) + wt_val, 2)
                if role == "matrix":
                    matrix_contrib[mat] = _clean_float(matrix_contrib.get(mat, 0.0) + wt_val, 2)
            return comp_map, "converted_phr", matrix_contrib

    return None, "incompatible", {}


def _extract_matrix_and_formulation(
    active_runs: Sequence[RunSummary],
    primary_unit: str | None,
) -> tuple[str | None, dict[str, float], list[dict[str, float] | None], list[str], list[str]]:
    if primary_unit is None:
        return None, {}, [None for _ in active_runs], [], []

    matrix_totals: dict[str, float] = {}
    all_materials: set[str] = set()
    per_run_maps: list[dict[str, float] | None] = []
    converted_phr = False
    skipped_incompatible = 0

    for run in active_runs:
        comp_map, status, matrix_contrib = _normalize_run_formulation(run, primary_unit)
        if status == "converted_phr":
            converted_phr = True
        elif status == "incompatible":
            skipped_incompatible += 1
        per_run_maps.append(comp_map)
        if comp_map is not None:
            all_materials.update(comp_map.keys())
            for mat, amt in matrix_contrib.items():
                matrix_totals[mat] = matrix_totals.get(mat, 0.0) + amt

    primary_matrix: str | None = None
    if matrix_totals:
        primary_matrix = min(matrix_totals.items(), key=lambda item: (-item[1], item[0]))[0]

    ordered_materials = sorted(all_materials)
    valid_maps = [m for m in per_run_maps if m is not None]
    baseline_recipe: dict[str, float] = {}
    for mat in ordered_materials:
        vals = [m.get(mat, 0.0) for m in valid_maps]
        baseline_recipe[mat] = _clean_float(float(np.median(vals)), 4) if vals else 0.0

    form_notes: list[str] = []
    if converted_phr:
        form_notes.append("已将 phr 批次按比例归一化折算为 wt% 参与统计分析。")
    if skipped_incompatible > 0:
        form_notes.append(f"已跳过 {skipped_incompatible} 组单位与 {primary_unit} 不兼容的配方批次（未补零）。")

    return primary_matrix, baseline_recipe, per_run_maps, ordered_materials, form_notes


def _extract_factors_and_matrix(
    active_runs: Sequence[RunSummary],
    baseline_run: RunSummary | None,
    primary_unit: str | None,
    primary_matrix: str | None,
    median_form: dict[str, float],
    per_run_form: Sequence[dict[str, float] | None],
    ordered_materials: Sequence[str],
) -> tuple[
    list[_FactorMeta],
    np.ndarray,
    dict[str, float],
    dict[str, float],
    dict[str, float],
    dict[str, str],
]:
    baseline_form: dict[str, float] = {}
    baseline_proc: dict[str, float] = {}
    baseline_idx: int | None = None
    if baseline_run is not None:
        for idx, run in enumerate(active_runs):
            if run.run_code == baseline_run.run_code:
                baseline_idx = idx
                break
        if primary_unit is not None:
            base_map = per_run_form[baseline_idx] if baseline_idx is not None else None
            if base_map is not None:
                baseline_form = dict(base_map)
            elif median_form:
                baseline_form = dict(median_form)
        for param in baseline_run.process_params:
            val = _parse_process_numeric(param.si_value, param.raw_value_str)
            if val is not None:
                baseline_proc[f"{param.stage}.{param.param_name_std}"] = val
    elif primary_unit is not None and median_form:
        baseline_form = dict(median_form)

    # Fill missing baseline formulation materials with 0.0 only when a valid recipe exists.
    if primary_unit is not None and baseline_form:
        for mat in ordered_materials:
            baseline_form.setdefault(mat, 0.0)

    # Collect process params across active runs cleanly in two passes.
    all_proc_keys = sorted(
        {f"{p.stage}.{p.param_name_std}" for r in active_runs for p in r.process_params}
    )
    proc_matrix_raw: dict[str, list[float | None]] = {k: [] for k in all_proc_keys}
    proc_units: dict[str, str] = {}
    for run in active_runs:
        run_map: dict[str, float] = {}
        for p in run.process_params:
            pkey = f"{p.stage}.{p.param_name_std}"
            val = _parse_process_numeric(p.si_value, p.raw_value_str)
            if val is not None:
                run_map[pkey] = val
                inferred_unit = _infer_proc_unit(p.si_unit, p.raw_value_str)
                if pkey not in proc_units and inferred_unit:
                    proc_units[pkey] = inferred_unit
        for pkey in all_proc_keys:
            proc_matrix_raw[pkey].append(run_map.get(pkey))

    proc_defaults: dict[str, float] = {}
    for pkey in all_proc_keys:
        observed = [v for v in proc_matrix_raw[pkey] if v is not None]
        if not observed:
            continue
        fallback = baseline_proc.get(pkey, float(np.median(observed)))
        proc_defaults[pkey] = fallback
        baseline_proc.setdefault(pkey, fallback)

    # Identify active (varying) controllable factors.
    factors: list[_FactorMeta] = []
    columns: list[list[float]] = []
    valid_form_indices = [i for i, m in enumerate(per_run_form) if m is not None]

    if primary_unit is not None and len(valid_form_indices) >= 2:
        for mat in ordered_materials:
            if mat == primary_matrix:
                continue
            observed_vals = [float(per_run_form[i].get(mat, 0.0)) for i in valid_form_indices]  # type: ignore[union-attr]
            if max(observed_vals) - min(observed_vals) <= _EPS:
                continue
            fill_val = baseline_form.get(mat, float(np.median(observed_vals)))
            col = [
                float(m.get(mat, 0.0)) if m is not None else float(fill_val)
                for m in per_run_form
            ]
            factors.append(
                _FactorMeta(
                    factor_key=f"form:{mat}",
                    factor_kind="formulation",
                    label=f"{mat} ({primary_unit})",
                    unit=primary_unit,
                    material_name=mat,
                )
            )
            columns.append(col)

    for pkey in all_proc_keys:
        raw_vals = proc_matrix_raw[pkey]
        observed = [v for v in raw_vals if v is not None]
        if len(observed) < 2:
            continue
        if max(observed) - min(observed) <= _EPS:
            continue
        fill = proc_defaults[pkey]
        col = [float(v if v is not None else fill) for v in raw_vals]
        unit = proc_units.get(pkey, "")
        param_name = pkey.split(".", 1)[1] if "." in pkey else pkey
        factors.append(
            _FactorMeta(
                factor_key=f"proc:{pkey}",
                factor_kind="process",
                label=pkey,
                unit=unit,
                process_key=pkey,
                is_temp_c=_is_temp_param(param_name, unit),
            )
        )
        columns.append(col)

    if not factors:
        return (
            [],
            np.zeros((len(active_runs), 0), dtype=float),
            baseline_form,
            baseline_proc,
            proc_defaults,
            proc_units,
        )

    x_mat = np.column_stack([np.asarray(col, dtype=float) for col in columns])
    return factors, x_mat, baseline_form, baseline_proc, proc_defaults, proc_units


def _extract_targets(
    snapshot: ProjectAnalysisSnapshot,
    active_runs: Sequence[RunSummary],
) -> list[_TargetMeta]:
    seen_keys: dict[str, int] = {}
    targets: list[_TargetMeta] = []

    for spec in snapshot.target_spec:
        prop_spec = PROPERTY_VOCABULARY.get(spec.property_name_std)
        is_enum = prop_spec is not None and prop_spec.is_enum
        base_key = spec.property_name_std
        if spec.condition_state != "unspecified":
            base_key = f"{spec.property_name_std}:{spec.condition_state}"
        count = seen_keys.get(base_key, 0)
        seen_keys[base_key] = count + 1
        target_key = base_key if count == 0 else f"{base_key}_{count + 1}"

        if spec.op in (">=", ">"):
            direction = 1.0
        elif spec.op in ("<=", "<"):
            direction = -1.0
        else:
            direction = 1.0 if is_enum else 0.0

        obs_indices: list[int] = []
        obs_values: list[float] = []

        if is_enum:
            canon = canonicalize_ul94_rating(spec.enum_value or "")
            target_val = float(_UL94_RANK.get(canon or "", 4))
            target_upper: float | None = None
            for idx, run in enumerate(active_runs):
                candidates = [p for p in run.properties if p.property_name_std == spec.property_name_std]
                if spec.condition_state != "unspecified":
                    candidates = [p for p in candidates if p.condition_state == spec.condition_state]
                if not candidates:
                    continue
                rating = _prop_enum_value(candidates[0])
                if rating is None or rating not in _UL94_RANK:
                    continue
                obs_indices.append(idx)
                obs_values.append(float(_UL94_RANK[rating]))
        else:
            t_val = _target_si_value(spec.property_name_std, spec.target_value, spec.unit)
            if t_val is None:
                continue
            target_val = float(t_val)
            t_hi = _target_si_value(spec.property_name_std, spec.target_upper, spec.unit)
            target_upper = float(t_hi) if t_hi is not None else None
            prefer = "high" if spec.op in (">=", ">") else ("low" if spec.op in ("<=", "<") else "mid")
            for idx, run in enumerate(active_runs):
                candidates = [p for p in run.properties if p.property_name_std == spec.property_name_std]
                if spec.condition_state != "unspecified":
                    candidates = [p for p in candidates if p.condition_state == spec.condition_state]
                if not candidates:
                    continue
                val = _prop_numeric_value(candidates[0], prefer=prefer)
                if val is None or not math.isfinite(val):
                    continue
                obs_indices.append(idx)
                obs_values.append(float(val))

        if len(obs_values) < 2:
            continue

        targets.append(
            _TargetMeta(
                target_key=target_key,
                spec=spec,
                is_enum=is_enum,
                direction=direction,
                target_val=target_val,
                target_upper=target_upper,
                weight=_PRIORITY_WEIGHT.get(spec.priority, 1.0),
                obs_indices=tuple(obs_indices),
                obs_values=tuple(obs_values),
            )
        )

    return targets


def _fit_ridge_linear(x_obs: np.ndarray, y_obs: np.ndarray) -> _LinearModel:
    x_mean = np.mean(x_obs, axis=0)
    x_std = np.std(x_obs, axis=0)
    active_mask = x_std > _EPS
    y_mean = float(np.mean(y_obs))
    y_std = float(np.std(y_obs))

    if not np.any(active_mask) or y_std <= _EPS or x_obs.shape[0] < 2:
        return _LinearModel(
            x_mean=x_mean,
            x_std=x_std,
            active_mask=active_mask,
            y_mean=y_mean,
            y_std=y_std,
            beta_std=np.zeros(int(np.sum(active_mask)), dtype=float),
        )

    z = (x_obs[:, active_mask] - x_mean[active_mask]) / x_std[active_mask]
    y_z = (y_obs - y_mean) / y_std
    k = z.shape[1]
    a_mat = z.T @ z + _RIDGE_LINEAR_ALPHA * np.eye(k)
    b_vec = z.T @ y_z
    try:
        beta = np.linalg.solve(a_mat, b_vec)
    except np.linalg.LinAlgError:
        beta, _, _, _ = np.linalg.lstsq(a_mat, b_vec, rcond=None)
    beta = np.where(np.isfinite(beta), beta, 0.0)
    return _LinearModel(
        x_mean=x_mean,
        x_std=x_std,
        active_mask=active_mask,
        y_mean=y_mean,
        y_std=y_std,
        beta_std=beta,
    )


def _quadratic_features(z: np.ndarray) -> np.ndarray:
    k = z.shape[0]
    feats: list[float] = [1.0]
    feats.extend(float(z[i]) for i in range(k))
    feats.extend(float(z[i] * z[i]) for i in range(k))
    for i in range(k):
        for j in range(i + 1, k):
            feats.append(float(z[i] * z[j]))
    return np.asarray(feats, dtype=float)


def _fit_ridge_quadratic(
    x_obs: np.ndarray,
    y_obs: np.ndarray,
    col_indices: tuple[int, ...],
    bounds: Sequence[tuple[float, float]],
) -> _QuadraticModel:
    sub = x_obs[:, list(col_indices)]
    lo = np.asarray([bounds[i][0] for i in col_indices], dtype=float)
    hi = np.asarray([bounds[i][1] for i in col_indices], dtype=float)
    mid = 0.5 * (lo + hi)
    half_range = np.maximum(0.5 * (hi - lo), 1e-6)
    z_mat = (sub - mid) / half_range
    phi = np.vstack([_quadratic_features(z_mat[row]) for row in range(z_mat.shape[0])])
    n_feat = phi.shape[1]
    reg = np.diag([0.0] + [_RIDGE_QUAD_ALPHA] * (n_feat - 1))
    a_mat = phi.T @ phi + reg
    b_vec = phi.T @ y_obs
    try:
        weights = np.linalg.solve(a_mat, b_vec)
    except np.linalg.LinAlgError:
        weights, _, _, _ = np.linalg.lstsq(a_mat, b_vec, rcond=None)
    weights = np.where(np.isfinite(weights), weights, 0.0)
    return _QuadraticModel(
        col_indices=col_indices,
        mid=mid,
        half_range=half_range,
        weights=weights,
        y_fallback=float(np.mean(y_obs)),
    )


def _classify_effect_direction(
    sensitivity_by_target: dict[str, float],
    target_map: dict[str, _TargetMeta],
) -> str:
    pos_strength = 0.0
    neg_strength = 0.0
    for t_key, coef in sensitivity_by_target.items():
        meta = target_map.get(t_key)
        if meta is None or meta.direction == 0.0:
            continue
        aligned = coef * meta.direction * meta.weight
        if aligned >= 0.15 * meta.weight:
            pos_strength += aligned
        elif aligned <= -0.15 * meta.weight:
            neg_strength += abs(aligned)
    if pos_strength > 0.0 and neg_strength > 0.0:
        return "tradeoff"
    if pos_strength > 0.0:
        return "positive"
    if neg_strength > 0.0:
        return "negative"
    return "neutral"


def _single_desirability(pred: float, meta: _TargetMeta) -> float:
    y_min = min(meta.obs_values)
    y_max = max(meta.obs_values)
    op = meta.spec.op
    t_val = meta.target_val

    if meta.is_enum:
        if op in (">=", ">", "=="):
            if pred >= t_val:
                return 1.0
            span = max(t_val - 1.0, 1.0)
            return float(np.clip((pred - 1.0) / span, 0.01, 1.0))
        if op in ("<=", "<"):
            if pred <= t_val:
                return 1.0
            span = max(6.0 - t_val, 1.0)
            return float(np.clip((6.0 - pred) / span, 0.01, 1.0))
        return 1.0 if abs(pred - t_val) < 0.25 else float(np.clip(1.0 - abs(pred - t_val) / 4.0, 0.01, 1.0))

    obs_span = max(y_max - y_min, abs(t_val) * 0.1, 1.0)
    if op in (">=", ">"):
        if pred >= t_val:
            return 1.0
        lo = min(y_min, t_val - obs_span)
        return float(np.clip((pred - lo) / max(t_val - lo, _EPS), 0.01, 1.0))
    if op in ("<=", "<"):
        if pred <= t_val:
            return 1.0
        hi = max(y_max, t_val + obs_span)
        return float(np.clip((hi - pred) / max(hi - t_val, _EPS), 0.01, 1.0))
    if op == "range" and meta.target_upper is not None:
        t_hi = meta.target_upper
        if t_val <= pred <= t_hi:
            return 1.0
        if pred < t_val:
            lo = min(y_min, t_val - obs_span)
            return float(np.clip((pred - lo) / max(t_val - lo, _EPS), 0.01, 1.0))
        hi = max(y_max, t_hi + obs_span)
        return float(np.clip((hi - pred) / max(hi - t_hi, _EPS), 0.01, 1.0))
    tol = max(abs(t_val) * 0.15, obs_span)
    return float(np.clip(1.0 - abs(pred - t_val) / tol, 0.01, 1.0))


def _composite_desirability(
    x_row: np.ndarray,
    targets: Sequence[_TargetMeta],
    predictors: dict[str, _LinearModel | _QuadraticModel],
) -> float:
    if not targets:
        return 0.5
    weighted_log = 0.0
    total_w = 0.0
    for meta in targets:
        model = predictors.get(meta.target_key)
        if model is None:
            continue
        pred = model.predict(x_row)
        d = _single_desirability(pred, meta)
        w = meta.weight
        weighted_log += w * math.log(max(d, 1e-4))
        total_w += w
    if total_w <= _EPS:
        return 0.5
    score = math.exp(weighted_log / total_w)
    return _clean_float(float(np.clip(score, 0.0, 1.0)), 4)


def _select_method(
    n_runs_used: int,
    n_factors: int,
    requested: str | None,
) -> DoeMethod:
    if n_runs_used < 2 or n_factors == 0:
        return "insufficient_data"
    if requested is not None and requested in _VALID_METHODS:
        if requested == "rsm_ccd" and n_factors == 1:
            return "steepest_ascent"
        return requested  # type: ignore[return-value]
    if n_factors == 1:
        return "steepest_ascent"
    if n_runs_used >= 5 and 2 <= n_factors <= 3:
        return "rsm_ccd"
    if n_factors >= 4:
        return "orthogonal_l8"
    if n_runs_used >= 3 and 2 <= n_factors <= 3:
        return "orthogonal_l9"
    return "orthogonal_l4"


def _confidence_level(n_runs_used: int) -> Literal["low", "medium", "high"]:
    if n_runs_used < 4:
        return "low"
    if n_runs_used < 8:
        return "medium"
    return "high"


def _build_blocker_profiles(
    snapshot: ProjectAnalysisSnapshot,
    blocker_codes: set[str],
    primary_unit: str | None,
    primary_matrix: str | None,
) -> tuple[list[dict[str, float]], list[tuple[str, float, set[float]]]]:
    """Return (blocker_run_settings, redline_additive_rules).

    Each redline rule is (material_name_lower, blocker_amount, safe_amounts_set).
    """

    primary_l = primary_unit.strip().lower() if primary_unit else None
    non_failed_amts: dict[tuple[str, str], set[float]] = {}
    for run in snapshot.runs:
        if run.overall_status in ("failed", "aborted"):
            continue
        if primary_unit is not None:
            norm_map, _status, _mat = _normalize_run_formulation(run, primary_unit)
            if norm_map is not None:
                for mat, amt in norm_map.items():
                    non_failed_amts.setdefault((mat.strip().lower(), primary_l or ""), set()).add(
                        round(float(amt), 4)
                    )
                continue
        for comp in run.formulation:
            key = (comp.material_name.strip().lower(), comp.amount_unit.strip().lower())
            non_failed_amts.setdefault(key, set()).add(round(float(comp.amount_value), 4))

    blocker_profiles: list[dict[str, float]] = []
    additive_rules: list[tuple[str, float, set[float]]] = []

    for run in snapshot.runs:
        if run.run_code not in blocker_codes:
            continue
        profile: dict[str, float] = {}
        matrix_names_lower = {
            c.material_name.strip().lower() for c in run.formulation if c.component_role == "matrix"
        }
        if primary_unit is not None:
            norm_map, _status, _mat = _normalize_run_formulation(run, primary_unit)
            if norm_map is not None:
                for mat, amt in norm_map.items():
                    mat_l = mat.strip().lower()
                    if not mat or mat == primary_matrix or mat_l in matrix_names_lower:
                        continue
                    profile[f"form:{mat}"] = float(amt)
                    safe_amts = non_failed_amts.get((mat_l, primary_l or ""), set())
                    if round(float(amt), 4) not in safe_amts:
                        additive_rules.append((mat_l, float(amt), safe_amts))
        else:
            for comp in run.formulation:
                mat = comp.material_name.strip()
                if not mat or mat == primary_matrix or comp.component_role == "matrix":
                    continue
                amt = float(comp.amount_value)
                profile[f"form:{mat}"] = amt
                unit_l = comp.amount_unit.strip().lower()
                safe_amts = non_failed_amts.get((mat.lower(), unit_l), set())
                if round(amt, 4) not in safe_amts:
                    additive_rules.append((mat.lower(), amt, safe_amts))
        for p in run.process_params:
            val = _parse_process_numeric(p.si_value, p.raw_value_str)
            if val is not None:
                profile[f"proc:{p.stage}.{p.param_name_std}"] = val
        if profile:
            blocker_profiles.append(profile)

    return blocker_profiles, additive_rules


def _avoids_blockers(
    factor_settings: dict[str, float],
    formulation_wt_pct: dict[str, float],
    blocker_profiles: Sequence[dict[str, float]],
    additive_rules: Sequence[tuple[str, float, set[float]]],
    factors: Sequence[_FactorMeta],
    baseline_form: dict[str, float] | None = None,
) -> bool:
    # Build unified formulation amount map so Rule 1 applies to both wt% and phr projects.
    proposed_amounts: dict[str, float] = {}
    if baseline_form:
        for mat_name, amt in baseline_form.items():
            proposed_amounts[mat_name.strip().lower()] = float(amt)
    for key, amt in factor_settings.items():
        if key.startswith("form:"):
            proposed_amounts[key[5:].strip().lower()] = float(amt)
    for mat_name, amt in formulation_wt_pct.items():
        proposed_amounts[mat_name.strip().lower()] = float(amt)

    # Rule 1: match advisor.py structured redline check so proposals stay warning-free.
    for mat_lower, blocker_amt, safe_amts in additive_rules:
        proposed_amt = proposed_amounts.get(mat_lower)
        if proposed_amt is None:
            continue
        if round(proposed_amt, 4) in safe_amts:
            continue
        if proposed_amt >= blocker_amt - _REDLINE_ADDITIVE_MARGIN:
            return False

    # Rule 2: avoid reproducing any failed blocker run's exact factor settings (5% tolerance).
    factor_map = {f.factor_key: f for f in factors}
    for profile in blocker_profiles:
        comparable = [k for k in factor_settings if k in profile]
        if not comparable:
            continue
        all_close = True
        for key in comparable:
            val = factor_settings[key]
            b_val = profile[key]
            tol = max(abs(b_val) * _BLOCKER_TOL_FRAC, 0.25 if factor_map[key].factor_kind == "formulation" else 1.0)
            if abs(val - b_val) > tol:
                all_close = False
                break
        if all_close:
            return False

    return True


def _safe_factor_levels(
    factors: Sequence[_FactorMeta],
    x_mat: np.ndarray,
    active_runs: Sequence[RunSummary],
    baseline_run: RunSummary | None,
    max_temp_c: float | None,
    additive_rules: Sequence[tuple[str, float, set[float]]],
    form_valid_indices: Sequence[int] | None = None,
) -> list[tuple[float, float, float]]:
    """Compute (low, mid, high) safe operating bounds per factor."""

    non_failed_indices = [
        i for i, r in enumerate(active_runs) if r.overall_status not in ("failed", "aborted")
    ]
    valid_form_set = set(form_valid_indices) if form_valid_indices is not None else None
    blocker_ceilings: dict[str, float] = {}
    for mat_lower, blocker_amt, safe_amts in additive_rules:
        safe_cap = blocker_amt - _REDLINE_ADDITIVE_MARGIN - 0.1
        if safe_amts and max(safe_amts) < blocker_amt:
            safe_cap = min(safe_cap, max(safe_amts))
        if safe_cap >= 0.0:
            prev = blocker_ceilings.get(mat_lower)
            blocker_ceilings[mat_lower] = safe_cap if prev is None else min(prev, safe_cap)

    baseline_idx: int | None = None
    if baseline_run is not None:
        for i, r in enumerate(active_runs):
            if r.run_code == baseline_run.run_code:
                baseline_idx = i
                break

    bounds: list[tuple[float, float, float]] = []
    for col_idx, meta in enumerate(factors):
        if meta.factor_kind == "formulation" and valid_form_set is not None and valid_form_set:
            obs_indices = sorted(valid_form_set)
            nf_indices = [i for i in non_failed_indices if i in valid_form_set]
        else:
            obs_indices = list(range(x_mat.shape[0]))
            nf_indices = non_failed_indices

        col = x_mat[:, col_idx]
        obs_col = col[obs_indices]
        obs_min = float(np.min(obs_col))
        obs_max = float(np.max(obs_col))
        lo = obs_min
        hi = obs_max

        if nf_indices:
            nf_vals = col[nf_indices]
            nf_min = float(np.min(nf_vals))
            nf_max = float(np.max(nf_vals))
            if nf_max < obs_max - _EPS:
                hi = nf_max
            if nf_min > obs_min + _EPS:
                lo = nf_min

        if meta.factor_kind == "formulation" and meta.material_name:
            ceil = blocker_ceilings.get(meta.material_name.strip().lower())
            if ceil is not None and hi > ceil:
                hi = max(lo, ceil)
            lo = max(0.0, lo)

        if meta.is_temp_c and max_temp_c is not None:
            max_native = _max_native_temp(max_temp_c, meta.unit)
            hi = min(hi, max_native)
            lo = min(lo, hi)

        if hi - lo <= _EPS:
            mid = _clean_float(lo, 2)
            bounds.append((mid, mid, mid))
            continue

        # Round gently: formulation additives to 0.5 or 0.1 steps? 2 decimals preserves precision.
        if baseline_idx is not None:
            base_val = float(col[baseline_idx])
            if lo < base_val < hi:
                mid = base_val
            else:
                mid = 0.5 * (lo + hi)
        else:
            mid = 0.5 * (lo + hi)

        bounds.append((_clean_float(lo, 2), _clean_float(mid, 2), _clean_float(hi, 2)))

    return bounds


def _build_candidate_recipe(
    x_row: np.ndarray,
    factors: Sequence[_FactorMeta],
    primary_unit: str | None,
    primary_matrix: str | None,
    baseline_form: dict[str, float],
    baseline_proc: dict[str, float],
    max_temp_c: float | None,
) -> tuple[dict[str, float], dict[str, float], dict[str, float], bool, bool] | None:
    """Return (factor_settings, formulation_wt_pct, process_settings, wt_sum_ok, feasible)."""

    factor_settings: dict[str, float] = {}
    form_values = dict(baseline_form)
    proc_values = dict(baseline_proc)

    for idx, meta in enumerate(factors):
        val = _clean_float(float(x_row[idx]), 2)
        if not math.isfinite(val):
            return None
        if meta.factor_kind == "formulation":
            if val < 0.0:
                return None
            if meta.material_name:
                form_values[meta.material_name] = val
        else:
            if meta.is_temp_c and max_temp_c is not None:
                temp_c = _to_celsius(val, meta.unit)
                if temp_c is not None and temp_c > max_temp_c + 1e-6:
                    return None
            if meta.process_key:
                proc_values[meta.process_key] = val
        factor_settings[meta.factor_key] = val

    formulation_wt_pct: dict[str, float] = {}
    wt_sum_ok = True
    if primary_unit == "wt%" and primary_matrix is not None:
        non_matrix_sum = 0.0
        for mat in sorted(form_values):
            if mat == primary_matrix:
                continue
            v = _clean_float(form_values[mat], 2)
            if v < 0.0:
                return None
            if v > 0.0 or mat in {f.material_name for f in factors if f.material_name}:
                formulation_wt_pct[mat] = v
                non_matrix_sum += v
        matrix_val = _clean_float(100.0 - non_matrix_sum, 2)
        if matrix_val < _MIN_MATRIX_WT_PCT:
            return None
        # Put primary matrix first for readability.
        ordered_wt: dict[str, float] = {primary_matrix: matrix_val}
        for mat in sorted(formulation_wt_pct):
            ordered_wt[mat] = formulation_wt_pct[mat]
        formulation_wt_pct = ordered_wt
        wt_sum_ok = abs(sum(formulation_wt_pct.values()) - 100.0) <= _WT_SUM_TOL
        if not wt_sum_ok:
            return None

    # Clean process settings (include active process factors, sorted).
    process_settings = {k: _clean_float(v, 2) for k, v in sorted(proc_values.items())}
    return factor_settings, formulation_wt_pct, process_settings, wt_sum_ok, True


def _generate_design_points(
    selected_method: DoeMethod,
    factors: Sequence[_FactorMeta],
    level_bounds: Sequence[tuple[float, float, float]],
    active_runs: Sequence[RunSummary],
    x_mat: np.ndarray,
    baseline_run: RunSummary | None,
    sensitivity_by_factor: Sequence[dict[str, float]],
    targets: Sequence[_TargetMeta],
    linear_models: dict[str, _LinearModel],
) -> tuple[list[tuple[np.ndarray, str]], dict[str, _LinearModel | _QuadraticModel], list[str]]:
    n_factors = len(factors)
    notes: list[str] = []
    predictors: dict[str, _LinearModel | _QuadraticModel] = dict(linear_models)
    raw_points: list[tuple[np.ndarray, str]] = []

    base_vec = np.asarray([b[1] for b in level_bounds], dtype=float)
    if baseline_run is not None:
        for i, r in enumerate(active_runs):
            if r.run_code == baseline_run.run_code:
                base_vec = np.asarray(x_mat[i], dtype=float).copy()
                break
    # Clamp every baseline entry into safe level bounds so held-constant factors
    # (e.g. non-top-3 high-temp factors in rsm_ccd) never drop all candidates.
    for pos in range(n_factors):
        lo, _mid, hi = level_bounds[pos]
        base_vec[pos] = _clean_float(float(np.clip(base_vec[pos], lo, hi)), 2)

    if selected_method == "rsm_ccd":
        # Pick up to 3 most influential factors for quadratic RSM.
        if n_factors <= 3:
            col_indices = tuple(range(n_factors))
        else:
            scored = sorted(
                range(n_factors),
                key=lambda i: (
                    -max((abs(v) for v in sensitivity_by_factor[i].values()), default=0.0),
                    factors[i].factor_key,
                ),
            )
            col_indices = tuple(sorted(scored[:3]))
            notes.append(
                "Active factor count exceeds 3; quadratic RSM focused on top-3 sensitive factors: "
                + ", ".join(factors[i].label for i in col_indices)
            )
        fit_bounds = [(b[0], b[2]) for b in level_bounds]
        for meta in targets:
            obs_idx = list(meta.obs_indices)
            obs_y = np.asarray(meta.obs_values, dtype=float)
            predictors[meta.target_key] = _fit_ridge_quadratic(
                x_mat[obs_idx], obs_y, col_indices, fit_bounds
            )

        k = len(col_indices)
        grid_levels = (-1.0, -0.5, 0.0, 0.5, 1.0) if k == 2 else (-1.0, 0.0, 1.0)
        for combo in itertools.product(grid_levels, repeat=k):
            vec = base_vec.copy()
            is_center = all(abs(c) < _EPS for c in combo)
            is_axial = sum(1 for c in combo if abs(c) > _EPS) == 1
            for pos, c in zip(col_indices, combo, strict=True):
                lo, _mid, hi = level_bounds[pos]
                mid = 0.5 * (lo + hi)
                half = 0.5 * (hi - lo)
                vec[pos] = _clean_float(mid + c * half, 2)
            tag = "rsm_center" if is_center else ("rsm_axial" if is_axial else "rsm_grid")
            raw_points.append((vec, tag))

    elif selected_method == "steepest_ascent":
        lo, mid, hi = level_bounds[0]
        span = hi - lo
        fractions = (0.25, 0.5, 0.75, 0.15, 0.85, 0.0, 1.0)
        for frac in fractions:
            vec = base_vec.copy()
            vec[0] = _clean_float(lo + frac * span, 2)
            raw_points.append((vec, "steepest_ascent"))
        if span <= _EPS:
            vec = base_vec.copy()
            vec[0] = _clean_float(mid, 2)
            raw_points.append((vec, "steepest_ascent"))
        notes.append("Single active factor detected; generated bracketed interior step candidates.")

    elif selected_method == "orthogonal_l9":
        if n_factors <= 4:
            col_indices = tuple(range(n_factors))
        else:
            scored = sorted(
                range(n_factors),
                key=lambda i: (
                    -max((abs(v) for v in sensitivity_by_factor[i].values()), default=0.0),
                    factors[i].factor_key,
                ),
            )
            col_indices = tuple(sorted(scored[:4]))
            notes.append(
                "Taguchi L9 supports up to 4 factors; remaining factors held at baseline."
            )
        for row in _ORTHOGONAL_L9:
            vec = base_vec.copy()
            for pos, f_idx in enumerate(col_indices):
                lo, mid, hi = level_bounds[f_idx]
                lvl = (lo, mid, hi)[row[pos]]
                vec[f_idx] = _clean_float(lvl, 2)
            raw_points.append((vec, "orthogonal_l9"))

    elif selected_method == "orthogonal_l8":
        if n_factors <= 7:
            col_indices = tuple(range(n_factors))
        else:
            scored = sorted(
                range(n_factors),
                key=lambda i: (
                    -max((abs(v) for v in sensitivity_by_factor[i].values()), default=0.0),
                    factors[i].factor_key,
                ),
            )
            col_indices = tuple(sorted(scored[:7]))
            notes.append(
                "Taguchi L8 supports up to 7 factors; remaining factors held at baseline."
            )
        for row in _ORTHOGONAL_L8:
            vec = base_vec.copy()
            for pos, f_idx in enumerate(col_indices):
                lo, _mid, hi = level_bounds[f_idx]
                lvl = (lo, hi)[row[pos]]
                vec[f_idx] = _clean_float(lvl, 2)
            raw_points.append((vec, "orthogonal_l8"))

    else:  # orthogonal_l4
        if n_factors <= 3:
            col_indices = tuple(range(n_factors))
        else:
            scored = sorted(
                range(n_factors),
                key=lambda i: (
                    -max((abs(v) for v in sensitivity_by_factor[i].values()), default=0.0),
                    factors[i].factor_key,
                ),
            )
            col_indices = tuple(sorted(scored[:3]))
            notes.append(
                "Taguchi L4 supports up to 3 factors; remaining factors held at baseline."
            )
        for row in _ORTHOGONAL_L4:
            vec = base_vec.copy()
            for pos, f_idx in enumerate(col_indices):
                lo, _mid, hi = level_bounds[f_idx]
                lvl = (lo, hi)[row[pos]]
                vec[f_idx] = _clean_float(lvl, 2)
            raw_points.append((vec, "orthogonal_l4"))

    return raw_points, predictors, notes


def _coded_distance(
    a: dict[str, float],
    b: dict[str, float],
    factors: Sequence[_FactorMeta],
    bounds: Sequence[tuple[float, float, float]],
) -> float:
    sq = 0.0
    for f, (lo, _mid, hi) in zip(factors, bounds, strict=True):
        span = max(hi - lo, _EPS)
        diff = (a.get(f.factor_key, 0.0) - b.get(f.factor_key, 0.0)) / span
        sq += diff * diff
    return math.sqrt(sq / max(len(factors), 1))


def _build_rationale(
    strategy: str,
    factor_settings: dict[str, float],
    factors: Sequence[_FactorMeta],
    has_blockers: bool,
    avoids_blockers: bool,
    baseline_code: str | None,
) -> str:
    parts: list[str] = []
    if strategy.startswith("rsm"):
        parts.append("二次响应面（RSM）网格寻优候选点")
    elif strategy == "orthogonal_l9":
        parts.append("Taguchi L9 正交三水平组合")
    elif strategy == "orthogonal_l8":
        parts.append("Taguchi L8 正交二水平组合")
    elif strategy == "orthogonal_l4":
        parts.append("Taguchi L4 正交二水平组合")
    else:
        parts.append("单因素区间插值探索点")

    if baseline_code:
        parts.append(f"锚定基准 {baseline_code}")

    if factors:
        top_labels = ", ".join(
            f"{f.label}={_fmt_num(factor_settings.get(f.factor_key, 0.0))}"
            for f in factors[:3]
        )
        parts.append(f"主要设定: {top_labels}")

    if has_blockers:
        parts.append("避开历史 blocker 红线" if avoids_blockers else "接近历史 blocker 需谨慎核查")

    return "；".join(parts) + "（[课题内推]）。"


def generate_doe_recommendation(
    snapshot: ProjectAnalysisSnapshot,
    *,
    method: str | None = None,
    max_candidates: int = 4,
) -> DoeRecommendation:
    """Generate deterministic statistical DoE factor summaries and candidate runs."""

    clamped_max = max(1, min(8, int(max_candidates)))
    active_runs = sorted(
        (r for r in snapshot.runs if r.overall_status != "aborted"),
        key=lambda r: (r.run_date or "", r.run_code),
    )
    n_runs_used = len(active_runs)
    confidence = _confidence_level(n_runs_used)

    if n_runs_used < 2:
        return DoeRecommendation(
            method="insufficient_data",
            confidence="low",
            n_runs_used=n_runs_used,
            active_factors=[],
            candidates=[],
            notes=[
                "至少需要 2 组非中止（non-aborted）实验数据才能估算敏感度并生成 DoE 候选方案。"
            ],
        )

    baseline_run = _select_baseline_run(snapshot, active_runs)
    primary_unit = _detect_primary_formulation_unit(active_runs)
    primary_matrix, median_form, per_run_form, ordered_materials, form_notes = (
        _extract_matrix_and_formulation(active_runs, primary_unit)
    )

    factors, x_mat, baseline_form, baseline_proc, _proc_defaults, proc_units = (
        _extract_factors_and_matrix(
            active_runs,
            baseline_run,
            primary_unit,
            primary_matrix,
            median_form,
            per_run_form,
            ordered_materials,
        )
    )

    if not factors:
        return DoeRecommendation(
            method="insufficient_data",
            confidence="low",
            n_runs_used=n_runs_used,
            active_factors=[],
            candidates=[],
            notes=[
                *form_notes,
                "当前历史实验中未检测到具有方差的可控配方或工艺数值变量，无法生成 DoE 矩阵。",
            ],
        )

    valid_form_indices = [i for i, m in enumerate(per_run_form) if m is not None]
    has_form_factors = any(f.factor_kind == "formulation" for f in factors)
    raw_targets = _extract_targets(snapshot, active_runs)
    targets: list[_TargetMeta] = []
    for meta in raw_targets:
        if has_form_factors and len(valid_form_indices) < len(active_runs):
            valid_set = set(valid_form_indices)
            kept = [
                (idx, val)
                for idx, val in zip(meta.obs_indices, meta.obs_values, strict=True)
                if idx in valid_set
            ]
            if len(kept) >= 2:
                targets.append(
                    _TargetMeta(
                        target_key=meta.target_key,
                        spec=meta.spec,
                        is_enum=meta.is_enum,
                        direction=meta.direction,
                        target_val=meta.target_val,
                        target_upper=meta.target_upper,
                        weight=meta.weight,
                        obs_indices=tuple(item[0] for item in kept),
                        obs_values=tuple(item[1] for item in kept),
                    )
                )
            continue
        targets.append(meta)
    target_map = {t.target_key: t for t in targets}

    # Fit Ridge-regularized standardized linear models per target.
    linear_models: dict[str, _LinearModel] = {}
    sensitivity_by_factor: list[dict[str, float]] = [{} for _ in factors]

    for meta in targets:
        obs_idx = list(meta.obs_indices)
        obs_y = np.asarray(meta.obs_values, dtype=float)
        model = _fit_ridge_linear(x_mat[obs_idx], obs_y)
        linear_models[meta.target_key] = model

        active_positions = np.flatnonzero(model.active_mask)
        for col_idx in range(len(factors)):
            if model.active_mask[col_idx]:
                pos = int(np.searchsorted(active_positions, col_idx))
                coef = _clean_float(float(model.beta_std[pos]), 4)
            else:
                coef = 0.0
            sensitivity_by_factor[col_idx][meta.target_key] = coef

    baseline_idx: int | None = None
    if baseline_run is not None:
        for i, r in enumerate(active_runs):
            if r.run_code == baseline_run.run_code:
                baseline_idx = i
                break

    active_factor_summaries: list[DoeFactorSummary] = []
    for col_idx, meta in enumerate(factors):
        col = x_mat[:, col_idx]
        obs_col = (
            col[valid_form_indices]
            if meta.factor_kind == "formulation" and valid_form_indices
            else col
        )
        if baseline_idx is not None and (
            meta.factor_kind != "formulation" or baseline_idx in valid_form_indices
        ):
            best_val = _clean_float(float(col[baseline_idx]), 2)
        else:
            best_val = None
        sens = sensitivity_by_factor[col_idx]
        direction = _classify_effect_direction(sens, target_map)
        active_factor_summaries.append(
            DoeFactorSummary(
                factor_key=meta.factor_key,
                factor_kind=meta.factor_kind,
                label=meta.label,
                unit=meta.unit,
                observed_min=_clean_float(float(np.min(obs_col)), 2),
                observed_max=_clean_float(float(np.max(obs_col)), 2),
                best_run_value=best_val,
                sensitivity_by_target=sens,
                effect_direction=direction,
            )
        )

    blocker_codes = _blocker_run_codes(snapshot)
    has_blockers = bool(blocker_codes)
    blocker_profiles, additive_rules = _build_blocker_profiles(
        snapshot, blocker_codes, primary_unit, primary_matrix
    )
    max_temp_c = _extract_temp_limit(snapshot)

    notes: list[str] = list(form_notes)
    # Clamp non-varying (and baseline) temperature parameters against max_temp_c.
    active_factor_keys = {f.factor_key for f in factors}
    if max_temp_c is not None:
        for pkey, raw_val in list(baseline_proc.items()):
            unit = proc_units.get(pkey, "")
            param_name = pkey.split(".", 1)[1] if "." in pkey else pkey
            if not _is_temp_param(param_name, unit):
                continue
            temp_c = _to_celsius(raw_val, unit)
            if temp_c is not None and temp_c > max_temp_c + 1e-6:
                clamped = _max_native_temp(max_temp_c, unit)
                baseline_proc[pkey] = clamped
                if f"proc:{pkey}" not in active_factor_keys:
                    unit_sfx = f" {unit}" if unit else ""
                    notes.append(
                        f"已将恒定超温参数 `{pkey}` 从 {_fmt_num(raw_val)}{unit_sfx} 钳位至 "
                        f"{_fmt_num(clamped)}{unit_sfx}（≤ {_fmt_num(max_temp_c)} °C）。"
                    )

    selected_method = _select_method(n_runs_used, len(factors), method)
    level_bounds = _safe_factor_levels(
        factors,
        x_mat,
        active_runs,
        baseline_run,
        max_temp_c,
        additive_rules,
        form_valid_indices=valid_form_indices,
    )

    if n_runs_used < 4:
        notes.append(f"样本量较小（n={n_runs_used}），敏感度系数仅作方向性参考（confidence=low）。")
    if max_temp_c is not None:
        notes.append(f"已应用温度上限硬约束：不超过 {_fmt_num(max_temp_c)} °C。")
    if has_blockers:
        codes_str = ", ".join(sorted(blocker_codes))
        notes.append(f"已对历史 blocker 失败轮次（{codes_str}）执行回避过滤。")
    if not targets:
        notes.append("未找到可量化目标（>=2 组观测值），合意度评分默认按 0.50 中性排序。")

    raw_points, predictors, design_notes = _generate_design_points(
        selected_method,
        factors,
        level_bounds,
        active_runs,
        x_mat,
        baseline_run,
        sensitivity_by_factor,
        targets,
        linear_models,
    )
    notes.extend(design_notes)

    scored_candidates: list[tuple[tuple[object, ...], DoeCandidateRun]] = []
    seen_sigs: set[tuple[float, ...]] = set()

    for vec, strategy in raw_points:
        recipe = _build_candidate_recipe(
            vec,
            factors,
            primary_unit,
            primary_matrix,
            baseline_form,
            baseline_proc,
            max_temp_c,
        )
        if recipe is None:
            continue
        factor_settings, formulation_wt_pct, process_settings, wt_sum_ok, _feasible = recipe
        sig = tuple(round(factor_settings[f.factor_key], 3) for f in factors)
        if sig in seen_sigs:
            continue
        seen_sigs.add(sig)

        avoids = _avoids_blockers(
            factor_settings,
            formulation_wt_pct,
            blocker_profiles,
            additive_rules,
            factors,
            baseline_form=baseline_form,
        )
        score_vec = np.asarray([factor_settings[f.factor_key] for f in factors], dtype=float)
        desirability = _composite_desirability(score_vec, targets, predictors)
        rationale = _build_rationale(
            strategy,
            factor_settings,
            factors,
            has_blockers,
            avoids,
            baseline_run.run_code if baseline_run is not None else None,
        )
        sort_key = (
            0 if avoids else 1,
            0 if wt_sum_ok else 1,
            -desirability,
            sig,
        )
        scored_candidates.append(
            (
                sort_key,
                DoeCandidateRun(
                    candidate_code="",
                    strategy=strategy,
                    factor_settings=factor_settings,
                    formulation_wt_pct=formulation_wt_pct,
                    process_settings=process_settings,
                    desirability_score=desirability,
                    rationale=rationale,
                    avoids_blockers=avoids,
                    wt_sum_ok=wt_sum_ok,
                ),
            )
        )

    scored_candidates.sort(key=lambda item: item[0])

    # Diverse greedy selection up to clamped_max.
    chosen: list[DoeCandidateRun] = []
    remaining: list[DoeCandidateRun] = [item[1] for item in scored_candidates]
    if remaining:
        chosen.append(remaining.pop(0))
        while len(chosen) < clamped_max and remaining:
            picked_idx = 0
            found_diverse = False
            for idx, cand in enumerate(remaining):
                min_dist = min(
                    _coded_distance(cand.factor_settings, prev.factor_settings, factors, level_bounds)
                    for prev in chosen
                )
                if min_dist >= 0.15 and cand.avoids_blockers == chosen[0].avoids_blockers:
                    picked_idx = idx
                    found_diverse = True
                    break
            if not found_diverse:
                picked_idx = 0
            chosen.append(remaining.pop(picked_idx))

    final_candidates = [
        cand.model_copy(update={"candidate_code": f"DoE-{idx:02d}"})
        for idx, cand in enumerate(chosen, start=1)
    ]

    if blocker_codes and final_candidates and not any(c.avoids_blockers for c in final_candidates):
        notes.append("警告：当前约束与区间内未能找到完全避开 blocker 的候选组合，请人工复核。")

    return DoeRecommendation(
        method=selected_method,
        confidence=confidence,
        n_runs_used=n_runs_used,
        active_factors=active_factor_summaries,
        candidates=final_candidates,
        notes=notes,
    )


def render_doe_markdown_section(doe: DoeRecommendation) -> str:
    """Render a deterministic Markdown DoE section safe under proposal guardrails."""

    lines: list[str] = [
        "## 5. 确定性统计 DoE 数值建议",
        f"- 推荐方法：`{doe.method}` | 置信度：`{doe.confidence}` | 有效轮次数：`{doe.n_runs_used}`",
        "- 说明：以下仅为基于历史数据的无量纲敏感度趋势与综合合意度（0~1）排序，不包含未来实验性能数值的预测。",
    ]

    if doe.notes:
        lines.append("- 提示：" + "；".join(doe.notes))

    if doe.active_factors:
        lines.extend(
            [
                "",
                "### 活跃因素与标准化敏感度",
                "| 因素 | 类型 | 观测区间 | 趋势方向 | 标准化敏感度系数 |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for factor in doe.active_factors:
            unit_sfx = f" {factor.unit}" if factor.unit else ""
            rng = f"{_fmt_num(factor.observed_min)}~{_fmt_num(factor.observed_max)}{unit_sfx}"
            sens_parts = [f"{k}:{v:+.2f}" for k, v in sorted(factor.sensitivity_by_target.items())]
            sens_str = ", ".join(sens_parts) if sens_parts else "n/a"
            lines.append(
                f"| `{factor.label}` | {factor.factor_kind} | {rng} | {factor.effect_direction} | {sens_str} |"
            )

    if doe.candidates:
        lines.extend(["", "### 推荐候选实验组合"])
        for cand in doe.candidates:
            blocker_tag = "避开红线" if cand.avoids_blockers else "接近红线"
            wt_tag = "质量分数合计 100%" if cand.wt_sum_ok else "需复核配比"
            lines.append(
                f"### {cand.candidate_code} ({cand.strategy}, 合意度 `{cand.desirability_score:.2f}`, {blocker_tag}, {wt_tag})"
            )
            if cand.formulation_wt_pct:
                recipe_str = " + ".join(
                    f"{mat} {_fmt_num(amt)} wt%"
                    for mat, amt in cand.formulation_wt_pct.items()
                )
                lines.append(f"- 配方: {recipe_str}")
            if cand.process_settings:
                proc_str = ", ".join(
                    f"{k}={_fmt_num(v)}" for k, v in sorted(cand.process_settings.items())
                )
                lines.append(f"- 工艺参数: {proc_str}")
            lines.append(f"- 依据: {cand.rationale}")
    else:
        lines.append("- 暂无可生成的候选组合。")

    return "\n".join(lines)


__all__ = [
    "generate_doe_recommendation",
    "render_doe_markdown_section",
]
