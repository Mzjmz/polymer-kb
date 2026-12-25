"""Deterministic L5 project experiment analytics (Wave 6 Track 3).

Pure SQL + deterministic math with zero LLM calls and strict ``scope_tag`` isolation.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from psycopg.rows import dict_row

from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    canonicalize_ul94_rating,
    normalize_property_value,
)
from polymer_kb.experiments.models import (
    FormulationComponentInput,
    OutcomeNoteInput,
    ProcessParamInput,
    ProjectAnalysisSnapshot,
    ProjectSpecInput,
    RedlineItem,
    RunDelta,
    RunPropertySummary,
    RunSummary,
    TargetGapItem,
    TargetSpecItem,
    normalize_project_code,
    project_scope_tag,
)

_UL94_RANK: dict[str, int] = {
    "HB": 1,
    "V-2": 2,
    "V-1": 3,
    "V-0": 4,
    "5VB": 5,
    "5VA": 6,
}

_FAILED_RUN_STATUSES = frozenset({"failed", "aborted"})
_SEVERITY_ORDER: dict[str, int] = {"blocker": 0, "warning": 1, "info": 2}
_EPS = 1e-6


def _fetchall(conn: Any, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, params)
        return list(cursor.fetchall())


def _fmt_num(value: float) -> str:
    rounded = round(float(value), 4)
    if rounded == int(rounded):
        return str(int(rounded))
    return f"{rounded:g}"


def _fmt_signed(delta: float) -> str:
    rounded = round(float(delta), 4)
    if rounded == 0:
        return "0"
    if rounded == int(rounded):
        return f"{int(rounded):+d}"
    return f"{rounded:+g}"


def _parse_json_value(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default
    return raw


def _target_si_value(
    property_name_std: str,
    value: float | None,
    unit: str | None,
) -> float | None:
    if value is None:
        return None
    if unit is None or property_name_std not in PROPERTY_VOCABULARY:
        return float(value)
    spec = PROPERTY_VOCABULARY[property_name_std]
    if unit == spec.si_unit:
        return float(value)
    try:
        norm = normalize_property_value(property_name_std, str(value), unit)
    except ValueError:
        return float(value)
    if norm.si_lower is not None:
        return float(norm.si_lower)
    return float(value)


def _format_target_display(spec: TargetSpecItem, si_unit: str | None) -> str:
    prop_spec = PROPERTY_VOCABULARY.get(spec.property_name_std)
    if prop_spec is not None and prop_spec.is_enum:
        enum_val = (
            canonicalize_ul94_rating(spec.enum_value) or spec.enum_value.strip()
            if spec.enum_value
            else ""
        )
        return f"{spec.op} {enum_val}".strip()
    unit_suffix = f" {si_unit}" if si_unit else (f" {spec.unit}" if spec.unit else "")
    if spec.op == "range":
        lo = _target_si_value(spec.property_name_std, spec.target_value, spec.unit)
        hi = _target_si_value(spec.property_name_std, spec.target_upper, spec.unit)
        lo_str = _fmt_num(lo) if lo is not None else "?"
        hi_str = _fmt_num(hi) if hi is not None else "?"
        return f"{lo_str} - {hi_str}{unit_suffix}"
    val = _target_si_value(spec.property_name_std, spec.target_value, spec.unit)
    val_str = _fmt_num(val) if val is not None else "?"
    return f"{spec.op} {val_str}{unit_suffix}"


def _prop_numeric_value(
    prop: RunPropertySummary,
    *,
    prefer: str = "mid",
) -> float | None:
    lo, hi = prop.si_lower, prop.si_upper
    if lo is None and hi is None and prop.raw_value_str is not None:
        prop_spec = PROPERTY_VOCABULARY.get(prop.property_name_std)
        if prop_spec is not None and not prop_spec.is_enum:
            try:
                norm = normalize_property_value(
                    prop.property_name_std,
                    prop.raw_value_str,
                    prop.raw_unit or prop.si_unit,
                )
            except ValueError:
                norm = None
            if norm is not None:
                lo, hi = norm.si_lower, norm.si_upper
    if lo is None and hi is None:
        return None
    if prefer == "high":
        return float(lo if lo is not None else hi)  # type: ignore[arg-type]
    if prefer == "low":
        return float(hi if hi is not None else lo)  # type: ignore[arg-type]
    if lo is not None and hi is not None:
        return (float(lo) + float(hi)) / 2.0
    return float(lo if lo is not None else hi)  # type: ignore[arg-type]


def _prop_enum_value(prop: RunPropertySummary) -> str | None:
    if prop.enum_value_std:
        return canonicalize_ul94_rating(prop.enum_value_std) or prop.enum_value_std.strip().upper()
    if prop.raw_value_str:
        return canonicalize_ul94_rating(prop.raw_value_str)
    return None


def _evaluate_target_gap(
    spec: TargetSpecItem,
    runs: Sequence[RunSummary],
) -> TargetGapItem:
    prop_spec = PROPERTY_VOCABULARY.get(spec.property_name_std)
    si_unit = (
        prop_spec.si_unit
        if prop_spec is not None and not prop_spec.is_enum
        else spec.unit
    )
    target_display = _format_target_display(spec, si_unit)

    all_candidates: list[tuple[RunSummary, RunPropertySummary]] = []
    for run in runs:
        for prop in run.properties:
            if prop.property_name_std == spec.property_name_std:
                all_candidates.append((run, prop))

    if not all_candidates:
        return TargetGapItem(
            property_name_std=spec.property_name_std,
            op=spec.op,
            target_display=target_display,
            priority=spec.priority,
            met=False,
            gap_unit=None if (prop_spec is not None and prop_spec.is_enum) else si_unit,
            status_note="no_measured_data",
        )

    if spec.condition_state != "unspecified":
        state_matched = [
            item for item in all_candidates if item[1].condition_state == spec.condition_state
        ]
        if not state_matched:
            available_states = sorted({item[1].condition_state for item in all_candidates})
            info_pool = [
                item for item in all_candidates if item[0].overall_status not in _FAILED_RUN_STATUSES
            ] or all_candidates
            info_run, info_prop = info_pool[0]
            info_val: str | None
            if prop_spec is not None and prop_spec.is_enum:
                info_val = _prop_enum_value(info_prop)
            else:
                num = _prop_numeric_value(info_prop)
                unit = info_prop.si_unit or si_unit
                info_val = (
                    (f"{_fmt_num(num)} {unit}".strip() if unit else _fmt_num(num))
                    if num is not None
                    else info_prop.raw_value_str
                )
            return TargetGapItem(
                property_name_std=spec.property_name_std,
                op=spec.op,
                target_display=target_display,
                priority=spec.priority,
                best_run_code=info_run.run_code,
                best_value_display=info_val,
                met=False,
                condition_mismatch=True,
                gap_value=None,
                gap_unit=None if (prop_spec is not None and prop_spec.is_enum) else si_unit,
                status_note=(
                    f"condition_state_mismatch: target requires {spec.condition_state}, "
                    f"available only {available_states}"
                ),
            )
        all_candidates = state_matched

    non_failed = [item for item in all_candidates if item[0].overall_status not in _FAILED_RUN_STATUSES]
    pool = non_failed if non_failed else all_candidates
    used_failed_only = not non_failed

    if prop_spec is not None and prop_spec.is_enum:
        return _evaluate_enum_gap(spec, target_display, pool, used_failed_only=used_failed_only)

    return _evaluate_numeric_gap(
        spec,
        target_display,
        si_unit,
        pool,
        abs_eps=prop_spec.abs_eps if prop_spec is not None and prop_spec.abs_eps is not None else 1e-4,
        used_failed_only=used_failed_only,
    )


def _evaluate_enum_gap(
    spec: TargetSpecItem,
    target_display: str,
    pool: Sequence[tuple[RunSummary, RunPropertySummary]],
    *,
    used_failed_only: bool,
) -> TargetGapItem:
    target_enum = (
        canonicalize_ul94_rating(spec.enum_value) or spec.enum_value.strip().upper()
        if spec.enum_value
        else ""
    )
    target_rank = _UL94_RANK.get(target_enum, 0)

    scored: list[tuple[int, str, str, RunSummary]] = []
    for run, prop in pool:
        val = _prop_enum_value(prop)
        if val is None:
            continue
        rank = _UL94_RANK.get(val, 0)
        scored.append((rank, run.run_code, val, run))

    if not scored:
        return TargetGapItem(
            property_name_std=spec.property_name_std,
            op=spec.op,
            target_display=target_display,
            priority=spec.priority,
            met=False,
            status_note="no_measured_data",
        )

    if spec.op in ("==", ""):
        exact = [item for item in scored if item[2] == target_enum]
        if exact:
            exact.sort(key=lambda item: item[1])
            best_rank, best_run_code, best_enum, best_run = exact[0]
            met = True
        else:
            scored.sort(key=lambda item: (-item[0], item[1]))
            best_rank, best_run_code, best_enum, best_run = scored[0]
            met = False
    elif spec.op == ">=":
        scored.sort(key=lambda item: (-item[0], item[1]))
        best_rank, best_run_code, best_enum, best_run = scored[0]
        met = best_rank >= target_rank
    elif spec.op == ">":
        scored.sort(key=lambda item: (-item[0], item[1]))
        best_rank, best_run_code, best_enum, best_run = scored[0]
        met = best_rank > target_rank
    elif spec.op == "<=":
        compliant = [item for item in scored if item[0] <= target_rank]
        if compliant:
            compliant.sort(key=lambda item: (-item[0], item[1]))
            best_rank, best_run_code, best_enum, best_run = compliant[0]
            met = True
        else:
            scored.sort(key=lambda item: (item[0], item[1]))
            best_rank, best_run_code, best_enum, best_run = scored[0]
            met = False
    elif spec.op == "<":
        compliant = [item for item in scored if item[0] < target_rank]
        if compliant:
            compliant.sort(key=lambda item: (-item[0], item[1]))
            best_rank, best_run_code, best_enum, best_run = compliant[0]
            met = True
        else:
            scored.sort(key=lambda item: (item[0], item[1]))
            best_rank, best_run_code, best_enum, best_run = scored[0]
            met = False
    else:
        exact = [item for item in scored if item[2] == target_enum]
        if exact:
            exact.sort(key=lambda item: item[1])
            best_rank, best_run_code, best_enum, best_run = exact[0]
            met = True
        else:
            scored.sort(key=lambda item: (-item[0], item[1]))
            best_rank, best_run_code, best_enum, best_run = scored[0]
            met = False

    if met:
        note = "met"
    else:
        note = f"mismatch: achieved {best_enum} vs target {target_enum}"
    if used_failed_only:
        if met:
            met = False
            note = "achieved_only_in_failed_run"
        else:
            note = f"{note} (from {best_run.overall_status} run)"

    return TargetGapItem(
        property_name_std=spec.property_name_std,
        op=spec.op,
        target_display=target_display,
        priority=spec.priority,
        best_run_code=best_run_code,
        best_value_display=best_enum,
        met=met,
        gap_value=None,
        gap_unit=None,
        status_note=note,
    )


def _evaluate_numeric_gap(
    spec: TargetSpecItem,
    target_display: str,
    si_unit: str | None,
    pool: Sequence[tuple[RunSummary, RunPropertySummary]],
    *,
    abs_eps: float,
    used_failed_only: bool,
) -> TargetGapItem:
    prefer = "mid"
    if spec.op in (">=", ">"):
        prefer = "high"
    elif spec.op in ("<=", "<"):
        prefer = "low"

    measured: list[tuple[float, RunSummary, RunPropertySummary]] = []
    for run, prop in pool:
        val = _prop_numeric_value(prop, prefer=prefer)
        if val is None:
            continue
        measured.append((val, run, prop))

    if not measured:
        return TargetGapItem(
            property_name_std=spec.property_name_std,
            op=spec.op,
            target_display=target_display,
            priority=spec.priority,
            met=False,
            gap_unit=si_unit,
            status_note="no_measured_data",
        )

    target_val = _target_si_value(spec.property_name_std, spec.target_value, spec.unit)
    target_upper = _target_si_value(spec.property_name_std, spec.target_upper, spec.unit)
    unit_suffix = f" {si_unit}" if si_unit else ""

    if target_val is None:
        return TargetGapItem(
            property_name_std=spec.property_name_std,
            op=spec.op,
            target_display=target_display,
            priority=spec.priority,
            met=False,
            gap_unit=si_unit,
            status_note="invalid_target_value",
        )

    if spec.op in (">=", ">"):
        measured.sort(key=lambda item: (-item[0], item[1].run_code))
        best_val, best_run, best_prop = measured[0]
        met = best_val >= target_val if spec.op == ">=" else best_val > target_val
        gap_value = round(best_val - target_val, 4)
        note = "met" if met else f"shortfall: {_fmt_num(gap_value)}{unit_suffix}"
    elif spec.op in ("<=", "<"):
        measured.sort(key=lambda item: (item[0], item[1].run_code))
        best_val, best_run, best_prop = measured[0]
        met = best_val <= target_val if spec.op == "<=" else best_val < target_val
        gap_value = round(target_val - best_val, 4)
        note = "met" if met else f"excess: {_fmt_num(gap_value)}{unit_suffix}"
    elif spec.op == "range" and target_upper is not None:
        def _dist(v: float) -> float:
            if target_val <= v <= target_upper:
                return 0.0
            return min(abs(v - target_val), abs(v - target_upper))

        measured.sort(key=lambda item: (_dist(item[0]), item[1].run_code))
        best_val, best_run, best_prop = measured[0]
        met = target_val <= best_val <= target_upper
        if met:
            gap_value = 0.0
            note = "met"
        elif best_val < target_val:
            gap_value = round(best_val - target_val, 4)
            note = f"shortfall: {_fmt_num(gap_value)}{unit_suffix}"
        else:
            gap_value = round(target_upper - best_val, 4)
            note = f"excess: {_fmt_num(gap_value)}{unit_suffix}"
    else:
        measured.sort(key=lambda item: (abs(item[0] - target_val), item[1].run_code))
        best_val, best_run, best_prop = measured[0]
        met = abs(best_val - target_val) <= abs_eps
        gap_value = round(best_val - target_val, 4)
        note = "met" if met else f"diff: {_fmt_signed(gap_value)}{unit_suffix}"

    if used_failed_only:
        if met:
            met = False
            note = "achieved_only_in_failed_run"
        else:
            note = f"{note} (from {best_run.overall_status} run)"

    display_unit = best_prop.si_unit or si_unit
    best_display = f"{_fmt_num(best_val)} {display_unit}".strip() if display_unit else _fmt_num(best_val)

    return TargetGapItem(
        property_name_std=spec.property_name_std,
        op=spec.op,
        target_display=target_display,
        priority=spec.priority,
        best_run_code=best_run.run_code,
        best_value_display=best_display,
        met=met,
        gap_value=gap_value,
        gap_unit=si_unit,
        status_note=note,
    )


def _format_param_value(param: ProcessParamInput) -> str:
    if param.si_value is not None:
        unit = f" {param.si_unit}" if param.si_unit else ""
        return f"{_fmt_num(param.si_value)}{unit}"
    return param.raw_value_str.strip()


def _diff_formulation(
    parent: Sequence[FormulationComponentInput],
    child: Sequence[FormulationComponentInput],
) -> list[str]:
    p_units = {comp.amount_unit for comp in parent if comp.amount_unit}
    c_units = {comp.amount_unit for comp in child if comp.amount_unit}
    if p_units and c_units and p_units != c_units:
        p_desc = "/".join(sorted(p_units))
        c_desc = "/".join(sorted(c_units))
        return [f"unit_system_changed: {p_desc} -> {c_desc} (direct delta not comparable)"]

    p_map: dict[tuple[str, str, str], float] = {}
    c_map: dict[tuple[str, str, str], float] = {}
    for comp in parent:
        key = (comp.component_role, comp.material_name.strip(), comp.amount_unit)
        p_map[key] = p_map.get(key, 0.0) + comp.amount_value
    for comp in child:
        key = (comp.component_role, comp.material_name.strip(), comp.amount_unit)
        c_map[key] = c_map.get(key, 0.0) + comp.amount_value

    changes: list[str] = []
    for key in sorted(set(p_map) | set(c_map)):
        role, material, unit = key
        p_val = p_map.get(key)
        c_val = c_map.get(key)
        if p_val is None and c_val is not None:
            changes.append(f"added {role} {material}: {_fmt_num(c_val)} {unit}")
        elif c_val is None and p_val is not None:
            changes.append(f"removed {role} {material}: {_fmt_num(p_val)} {unit}")
        elif p_val is not None and c_val is not None and abs(c_val - p_val) > _EPS:
            changes.append(
                f"{role} {material}: {_fmt_num(p_val)} -> {_fmt_num(c_val)} {unit} ({_fmt_signed(c_val - p_val)})"
            )
    return changes


def _diff_process(
    parent: Sequence[ProcessParamInput],
    child: Sequence[ProcessParamInput],
) -> list[str]:
    p_map = {(p.stage, p.param_name_std): p for p in parent}
    c_map = {(p.stage, p.param_name_std): p for p in child}

    changes: list[str] = []
    for key in sorted(set(p_map) | set(c_map)):
        stage, name = key
        p_param = p_map.get(key)
        c_param = c_map.get(key)
        label = f"{stage}.{name}"
        if p_param is None and c_param is not None:
            changes.append(f"added {label}: {_format_param_value(c_param)}")
        elif c_param is None and p_param is not None:
            changes.append(f"removed {label}: {_format_param_value(p_param)}")
        elif p_param is not None and c_param is not None:
            if p_param.si_value is not None and c_param.si_value is not None:
                if abs(c_param.si_value - p_param.si_value) > _EPS:
                    unit = c_param.si_unit or p_param.si_unit or ""
                    unit_suffix = f" {unit}" if unit else ""
                    changes.append(
                        f"{label}: {_fmt_num(p_param.si_value)} -> {_fmt_num(c_param.si_value)}{unit_suffix}"
                    )
            else:
                p_raw = p_param.raw_value_str.strip()
                c_raw = c_param.raw_value_str.strip()
                if p_raw != c_raw:
                    changes.append(f"{label}: {p_raw} -> {c_raw}")
    return changes


def _diff_properties(
    parent: Sequence[RunPropertySummary],
    child: Sequence[RunPropertySummary],
) -> list[str]:
    p_map = {(p.property_name_std, p.condition_state): p for p in parent}
    c_map = {(p.property_name_std, p.condition_state): p for p in child}

    changes: list[str] = []
    for key in sorted(set(p_map) | set(c_map)):
        prop_name, cond = key
        label = f"{prop_name} ({cond})" if cond != "unspecified" else prop_name
        p_prop = p_map.get(key)
        c_prop = c_map.get(key)
        if p_prop is None and c_prop is not None:
            enum_val = _prop_enum_value(c_prop)
            if enum_val is not None:
                changes.append(f"added {label}: {enum_val}")
            else:
                num_val = _prop_numeric_value(c_prop)
                unit = f" {c_prop.si_unit}" if c_prop.si_unit else ""
                val_str = f"{_fmt_num(num_val)}{unit}" if num_val is not None else (c_prop.raw_value_str or "")
                changes.append(f"added {label}: {val_str}")
        elif c_prop is None and p_prop is not None:
            enum_val = _prop_enum_value(p_prop)
            if enum_val is not None:
                changes.append(f"removed {label}: {enum_val}")
            else:
                num_val = _prop_numeric_value(p_prop)
                unit = f" {p_prop.si_unit}" if p_prop.si_unit else ""
                val_str = f"{_fmt_num(num_val)}{unit}" if num_val is not None else (p_prop.raw_value_str or "")
                changes.append(f"removed {label}: {val_str}")
        elif p_prop is not None and c_prop is not None:
            p_enum = _prop_enum_value(p_prop)
            c_enum = _prop_enum_value(c_prop)
            if p_enum is not None or c_enum is not None:
                if p_enum != c_enum:
                    changes.append(f"{label}: {p_enum or '?'} -> {c_enum or '?'}")
                continue
            p_num = _prop_numeric_value(p_prop)
            c_num = _prop_numeric_value(c_prop)
            if p_num is not None and c_num is not None and abs(c_num - p_num) > _EPS:
                unit = c_prop.si_unit or p_prop.si_unit or ""
                unit_suffix = f" {unit}" if unit else ""
                changes.append(
                    f"{label}: {_fmt_num(p_num)} -> {_fmt_num(c_num)}{unit_suffix} ({_fmt_signed(c_num - p_num)})"
                )
    return changes


def _formulation_hint(run: RunSummary) -> str:
    return " + ".join(
        f"{comp.material_name.strip()} {_fmt_num(comp.amount_value)} {comp.amount_unit}"
        for comp in run.formulation
    )


def _process_hint(run: RunSummary) -> str:
    return ", ".join(
        f"{param.stage}.{param.param_name_std}={_format_param_value(param)}"
        for param in run.process_params
    )


def _build_redlines(runs: Sequence[RunSummary]) -> list[RedlineItem]:
    redlines: list[RedlineItem] = []
    for run in runs:
        f_hint = _formulation_hint(run)
        p_hint = _process_hint(run)
        matched_any = False
        for note in run.outcomes:
            if note.severity in ("blocker", "warning") or note.outcome_type == "failure_mode":
                matched_any = True
                redlines.append(
                    RedlineItem(
                        run_code=run.run_code,
                        severity=note.severity,
                        failure_category=note.failure_category,
                        summary_text=note.summary_text.strip(),
                        formulation_hint=f_hint,
                        process_hint=p_hint,
                    )
                )
        if not matched_any and run.overall_status in _FAILED_RUN_STATUSES:
            info_summary = "; ".join(n.summary_text.strip() for n in run.outcomes if n.summary_text.strip())
            summary_text = info_summary or f"Run {run.run_code} ended with status '{run.overall_status}'"
            redlines.append(
                RedlineItem(
                    run_code=run.run_code,
                    severity="blocker" if run.overall_status == "failed" else "warning",
                    failure_category=None,
                    summary_text=summary_text,
                    formulation_hint=f_hint,
                    process_hint=p_hint,
                )
            )

    redlines.sort(key=lambda item: (_SEVERITY_ORDER.get(item.severity, 9), item.run_code, item.summary_text))
    return redlines


def list_projects_in_scope(
    conn: Any,
    *,
    caller_scope_filter: str,
) -> list[dict[str, Any]]:
    """List research projects strictly visible to ``caller_scope_filter``.

    Public or non-``project:`` callers immediately receive ``[]`` with zero DB queries.
    """

    scope = (caller_scope_filter or "").strip()
    if not scope.startswith("project:"):
        return []
    rows = _fetchall(
        conn,
        """
        SELECT
            rp.project_id,
            rp.project_code,
            rp.scope_tag,
            rp.title,
            rp.polymer_family,
            rp.status,
            COUNT(er.run_id) AS run_count
        FROM research_projects rp
        LEFT JOIN experiment_runs er ON er.project_id = rp.project_id
        WHERE rp.scope_tag = %(scope)s
        GROUP BY
            rp.project_id,
            rp.project_code,
            rp.scope_tag,
            rp.title,
            rp.polymer_family,
            rp.status
        ORDER BY rp.project_code
        """,
        {"scope": scope},
    )
    return [
        {
            "project_id": str(row["project_id"]),
            "project_code": str(row["project_code"]),
            "scope_tag": str(row["scope_tag"]),
            "title": str(row["title"]),
            "polymer_family": str(row["polymer_family"]),
            "status": str(row["status"]),
            "run_count": int(row["run_count"]),
        }
        for row in rows
    ]


def list_projects_for_scopes(
    conn: Any,
    *,
    allows_scope: Callable[[str], bool],
) -> list[dict[str, Any]]:
    """List research projects strictly authorized by ``allows_scope``.

    Only rows with a ``project:`` ``scope_tag`` for which
    ``allows_scope(scope_tag)`` returns ``True`` are returned.
    """

    rows = _fetchall(
        conn,
        """
        SELECT
            rp.project_id,
            rp.project_code,
            rp.scope_tag,
            rp.title,
            rp.polymer_family,
            rp.status,
            COUNT(er.run_id) AS run_count
        FROM research_projects rp
        LEFT JOIN experiment_runs er ON er.project_id = rp.project_id
        GROUP BY
            rp.project_id,
            rp.project_code,
            rp.scope_tag,
            rp.title,
            rp.polymer_family,
            rp.status
        ORDER BY rp.project_code ASC
        """,
        {},
    )
    authorized: list[dict[str, Any]] = []
    for row in rows:
        scope_tag = str(row["scope_tag"])
        if not scope_tag.startswith("project:") or not allows_scope(scope_tag):
            continue
        authorized.append(
            {
                "project_id": str(row["project_id"]),
                "project_code": str(row["project_code"]),
                "scope_tag": scope_tag,
                "title": str(row["title"]),
                "polymer_family": str(row["polymer_family"]),
                "status": str(row["status"]),
                "run_count": int(row["run_count"]),
            }
        )
    return authorized


def _compute_joint_feasibility(
    target_spec: Sequence[TargetSpecItem],
    target_gaps: Sequence[TargetGapItem],
    runs: Sequence[RunSummary],
) -> tuple[bool, str | None, int, int, str]:
    must_indices = [idx for idx, spec in enumerate(target_spec) if spec.priority == "must"]
    should_indices = [idx for idx, spec in enumerate(target_spec) if spec.priority == "should"]
    must_total = len(must_indices)

    non_failed = [
        (idx, run)
        for idx, run in enumerate(runs)
        if run.overall_status not in _FAILED_RUN_STATUSES
    ]

    if must_total == 0:
        return (False, None, 0, 0, "No 'must' targets defined.")

    if not non_failed:
        return (
            False,
            None,
            0,
            must_total,
            f"No non-failed runs available; 0/{must_total} must targets met.",
        )

    best_score: tuple[int, int, str, int, str] | None = None
    best_run: RunSummary | None = None
    best_must_met = 0
    best_missing_indices: list[int] = []

    for run_idx, run in non_failed:
        must_met = 0
        missing_indices: list[int] = []
        for idx in must_indices:
            if _evaluate_target_gap(target_spec[idx], [run]).met:
                must_met += 1
            else:
                missing_indices.append(idx)
        should_met = sum(
            1 for idx in should_indices if _evaluate_target_gap(target_spec[idx], [run]).met
        )
        score = (must_met, should_met, run.run_date or "", run_idx, run.run_code)
        if best_score is None or score > best_score:
            best_score = score
            best_run = run
            best_must_met = must_met
            best_missing_indices = missing_indices

    assert best_run is not None
    joint_feasible = best_must_met == must_total
    if joint_feasible:
        summary = (
            f"Feasible: {best_run.run_code} simultaneously meets all "
            f"{must_total}/{must_total} must targets."
        )
        return (True, best_run.run_code, best_must_met, must_total, summary)

    missing_props = [target_spec[idx].property_name_std for idx in best_missing_indices]
    missing_list = ", ".join(missing_props)

    individually_met_count = sum(
        1 for idx in must_indices if idx < len(target_gaps) and target_gaps[idx].met
    )
    tradeoff_notes: list[str] = []
    for idx in best_missing_indices:
        if idx < len(target_gaps) and target_gaps[idx].met and target_gaps[idx].best_run_code:
            tradeoff_notes.append(
                f"{target_spec[idx].property_name_std} met in {target_gaps[idx].best_run_code}"
            )

    if individually_met_count == must_total:
        detail = f" ({'; '.join(tradeoff_notes)})" if tradeoff_notes else ""
        summary = (
            f"Pareto trade-off: no single run meets all {must_total} must targets simultaneously; "
            f"closest is {best_run.run_code} ({best_must_met}/{must_total} must met, "
            f"missing: {missing_list}){detail}."
        )
    else:
        conflict = f" Pareto conflict: {'; '.join(tradeoff_notes)}." if tradeoff_notes else ""
        summary = (
            f"Not jointly feasible: no single run meets all {must_total} must targets; "
            f"closest is {best_run.run_code} ({best_must_met}/{must_total} must met, "
            f"missing: {missing_list}).{conflict}"
        )

    return (False, best_run.run_code, best_must_met, must_total, summary)


def compute_project_analysis(
    project: ProjectSpecInput,
    runs: Sequence[RunSummary],
    *,
    project_id: str,
    scope_tag: str,
) -> ProjectAnalysisSnapshot:
    """Compute deterministic Target Gaps, Lineage Deltas, and Failure Redlines."""

    run_list = list(runs)
    target_gaps = [_evaluate_target_gap(spec, run_list) for spec in project.target_spec]

    by_code = {run.run_code: run for run in run_list}
    lineage_deltas: list[RunDelta] = []
    for child in run_list:
        if not child.parent_run_code or child.parent_run_code not in by_code:
            continue
        parent = by_code[child.parent_run_code]
        lineage_deltas.append(
            RunDelta(
                parent_run_code=parent.run_code,
                child_run_code=child.run_code,
                formulation_changes=_diff_formulation(parent.formulation, child.formulation),
                process_changes=_diff_process(parent.process_params, child.process_params),
                property_changes=_diff_properties(parent.properties, child.properties),
                child_status=child.overall_status,
            )
        )

    redlines = _build_redlines(run_list)
    (
        joint_feasible,
        joint_best_run_code,
        joint_must_met_count,
        joint_must_total,
        joint_summary,
    ) = _compute_joint_feasibility(project.target_spec, target_gaps, run_list)

    return ProjectAnalysisSnapshot(
        project_id=project_id,
        project_code=project.project_code,
        scope_tag=scope_tag,
        title=project.title,
        polymer_family=project.polymer_family,
        status=project.status,
        target_spec=list(project.target_spec),
        constraints=dict(project.constraints),
        run_count=len(run_list),
        runs=run_list,
        target_gaps=target_gaps,
        lineage_deltas=lineage_deltas,
        redlines=redlines,
        joint_feasible=joint_feasible,
        joint_best_run_code=joint_best_run_code,
        joint_must_met_count=joint_must_met_count,
        joint_must_total=joint_must_total,
        joint_summary=joint_summary,
    )


def load_project_snapshot(
    conn: Any,
    project_code: str,
    *,
    caller_scope_filter: str,
) -> ProjectAnalysisSnapshot | None:
    """Load and analyze one project strictly gated by ``caller_scope_filter``.

    Returns ``None`` with zero database queries when ``project_code`` is invalid
    or ``caller_scope_filter`` does not exactly equal ``project:<project_code>``.
    """

    try:
        code = normalize_project_code(project_code)
    except ValueError:
        return None
    expected_scope = project_scope_tag(code)
    if caller_scope_filter != expected_scope:
        return None

    project_rows = _fetchall(
        conn,
        """
        SELECT
            project_id,
            project_code,
            scope_tag,
            title,
            polymer_family,
            status,
            target_spec_json,
            constraints_json,
            notes
        FROM research_projects
        WHERE project_code = %(code)s
          AND scope_tag = %(scope)s
        LIMIT 1
        """,
        {"code": code, "scope": expected_scope},
    )
    if not project_rows:
        return None
    p_row = project_rows[0]
    project_id = str(p_row["project_id"])
    raw_targets = _parse_json_value(p_row.get("target_spec_json"), [])
    target_spec = [TargetSpecItem.model_validate(item) for item in raw_targets]
    constraints = _parse_json_value(p_row.get("constraints_json"), {})
    if not isinstance(constraints, dict):
        constraints = {}

    project = ProjectSpecInput(
        project_code=str(p_row["project_code"]),
        title=str(p_row["title"]),
        polymer_family=str(p_row["polymer_family"]),
        status=str(p_row["status"]),  # type: ignore[arg-type]
        target_spec=target_spec,
        constraints=constraints,
        notes=p_row.get("notes"),
    )

    run_rows = _fetchall(
        conn,
        """
        SELECT
            run_id,
            run_code,
            parent_run_id,
            doc_id,
            run_date,
            operator,
            hypothesis_text,
            overall_status,
            changed_variables_json
        FROM experiment_runs
        WHERE project_id = %(project_id)s
        ORDER BY run_date ASC NULLS LAST, run_code ASC
        """,
        {"project_id": project_id},
    )

    if not run_rows:
        return compute_project_analysis(
            project,
            [],
            project_id=project_id,
            scope_tag=str(p_row["scope_tag"]),
        )

    run_ids = [str(row["run_id"]) for row in run_rows]
    doc_ids = [str(row["doc_id"]) for row in run_rows]
    id_to_code = {str(row["run_id"]): str(row["run_code"]) for row in run_rows}
    doc_to_run_id = {str(row["doc_id"]): str(row["run_id"]) for row in run_rows}

    formulation_by_run: dict[str, list[FormulationComponentInput]] = {rid: [] for rid in run_ids}
    for row in _fetchall(
        conn,
        """
        SELECT
            run_id,
            component_role,
            material_name,
            amount_value,
            amount_unit,
            grade_ref_id,
            lot_no,
            notes
        FROM formulation_components
        WHERE run_id = ANY(%(run_ids)s)
        ORDER BY component_id ASC
        """,
        {"run_ids": run_ids},
    ):
        formulation_by_run[str(row["run_id"])].append(
            FormulationComponentInput(
                component_role=str(row["component_role"]),
                material_name=str(row["material_name"]),
                amount_value=float(row["amount_value"]),
                amount_unit=str(row["amount_unit"]),
                grade_ref=row.get("grade_ref_id"),
                lot_no=row.get("lot_no"),
                notes=row.get("notes"),
            )
        )

    process_by_run: dict[str, list[ProcessParamInput]] = {rid: [] for rid in run_ids}
    for row in _fetchall(
        conn,
        """
        SELECT
            run_id,
            stage,
            param_name_std,
            param_name_raw,
            raw_value_str,
            si_value,
            si_unit,
            raw_json
        FROM process_parameters
        WHERE run_id = ANY(%(run_ids)s)
        ORDER BY param_id ASC
        """,
        {"run_ids": run_ids},
    ):
        raw_json = _parse_json_value(row.get("raw_json"), {})
        if not isinstance(raw_json, dict):
            raw_json = {}
        process_by_run[str(row["run_id"])].append(
            ProcessParamInput(
                stage=str(row["stage"]),
                param_name_std=str(row["param_name_std"]),
                param_name_raw=row.get("param_name_raw"),
                raw_value_str=str(row["raw_value_str"]),
                si_value=float(row["si_value"]) if row.get("si_value") is not None else None,
                si_unit=row.get("si_unit"),
                raw_json=raw_json,
            )
        )

    props_by_run: dict[str, list[RunPropertySummary]] = {rid: [] for rid in run_ids}
    for row in _fetchall(
        conn,
        """
        SELECT
            mp.prop_id,
            mp.doc_id,
            mp.property_name_std,
            mp.value_role,
            mp.raw_value_str,
            mp.raw_unit,
            mp.si_lower,
            mp.si_upper,
            mp.si_unit,
            mp.enum_value_std,
            mp.condition_state,
            mp.test_standard_raw,
            mp.specimen_code,
            mp.condition_temp_c,
            mp.condition_humidity_pct,
            mp.condition_frequency_hz,
            mp.condition_thickness_mm,
            mp.condition_load_mpa
        FROM material_properties mp
        WHERE mp.doc_id = ANY(%(doc_ids)s)
          AND mp.review_status IN ('auto_approved', 'approved')
          AND mp.is_latest_revision = TRUE
          AND mp.conflict_group_id IS NULL
        ORDER BY mp.prop_id ASC
        """,
        {"doc_ids": doc_ids},
    ):
        rid = doc_to_run_id.get(str(row["doc_id"]))
        if rid is None:
            continue
        props_by_run[rid].append(
            RunPropertySummary(
                prop_id=str(row["prop_id"]),
                property_name_std=str(row["property_name_std"]),
                value_role=str(row.get("value_role") or "typical"),
                raw_value_str=row.get("raw_value_str"),
                raw_unit=row.get("raw_unit"),
                si_lower=float(row["si_lower"]) if row.get("si_lower") is not None else None,
                si_upper=float(row["si_upper"]) if row.get("si_upper") is not None else None,
                si_unit=row.get("si_unit"),
                enum_value_std=row.get("enum_value_std"),
                condition_state=str(row.get("condition_state") or "unspecified"),
                test_standard_raw=row.get("test_standard_raw"),
                specimen_code=row.get("specimen_code"),
                condition_temp_c=(
                    float(row["condition_temp_c"])
                    if row.get("condition_temp_c") is not None
                    else None
                ),
                condition_humidity_pct=(
                    float(row["condition_humidity_pct"])
                    if row.get("condition_humidity_pct") is not None
                    else None
                ),
                condition_frequency_hz=(
                    float(row["condition_frequency_hz"])
                    if row.get("condition_frequency_hz") is not None
                    else None
                ),
                condition_thickness_mm=(
                    float(row["condition_thickness_mm"])
                    if row.get("condition_thickness_mm") is not None
                    else None
                ),
                condition_load_mpa=(
                    float(row["condition_load_mpa"])
                    if row.get("condition_load_mpa") is not None
                    else None
                ),
            )
        )

    outcomes_by_run: dict[str, list[OutcomeNoteInput]] = {rid: [] for rid in run_ids}
    for row in _fetchall(
        conn,
        """
        SELECT
            run_id,
            outcome_type,
            severity,
            failure_category,
            summary_text
        FROM experiment_outcomes
        WHERE run_id = ANY(%(run_ids)s)
        ORDER BY outcome_id ASC
        """,
        {"run_ids": run_ids},
    ):
        outcomes_by_run[str(row["run_id"])].append(
            OutcomeNoteInput(
                outcome_type=str(row["outcome_type"]),
                severity=str(row["severity"]),  # type: ignore[arg-type]
                failure_category=row.get("failure_category"),
                summary_text=str(row["summary_text"]),
            )
        )

    runs: list[RunSummary] = []
    for row in run_rows:
        rid = str(row["run_id"])
        parent_id = row.get("parent_run_id")
        parent_code = id_to_code.get(str(parent_id)) if parent_id is not None else None
        raw_date = row.get("run_date")
        run_date = raw_date.isoformat() if hasattr(raw_date, "isoformat") else (str(raw_date) if raw_date else None)
        changed = _parse_json_value(row.get("changed_variables_json"), [])
        if not isinstance(changed, list):
            changed = []
        runs.append(
            RunSummary(
                run_id=rid,
                run_code=str(row["run_code"]),
                parent_run_code=parent_code,
                run_date=run_date,
                operator=row.get("operator"),
                hypothesis_text=row.get("hypothesis_text"),
                overall_status=str(row["overall_status"]),
                changed_variables=[str(item) for item in changed],
                formulation=formulation_by_run[rid],
                process_params=process_by_run[rid],
                properties=props_by_run[rid],
                outcomes=outcomes_by_run[rid],
            )
        )

    return compute_project_analysis(
        project,
        runs,
        project_id=project_id,
        scope_tag=str(p_row["scope_tag"]),
    )
