"""Review queue service and ``python -m polymer_kb.ingestion.review_cli``.

``approve`` and ``edit-approve`` run defense B before any expert write.
``reject``, ``approve``, and ``edit-approve`` recheck the affected partition
and append ``property_card`` outbox events in the same transaction. None of
these functions commit; the CLI commits only after a successful command.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from polymer_kb.db.connection import connect
from polymer_kb.domain.properties import normalize_property_value
from polymer_kb.domain.standards import normalize_test_standard
from polymer_kb.ingestion.conflicts import (
    ConflictCheckSummary,
    ExpertConflictBlockedError,
    PropertyRowSnapshot,
    _atomic,
    _optional_009_columns,
    _resolve_open,
    _update_review,
    check_expert_approval_conflicts,
    enqueue_property_card_outbox,
    load_property_snapshot,
    reconcile_conflict_groups_and_partition,
    row_can_be_approved,
)

_ROLES = ("typical", "nominal", "min", "max", "unspecified")
_STATES = ("dry", "conditioned", "unspecified")
_DIRECTIONS = ("MD", "TD", "ISO")
_ABS_ZERO_C = -273.15
_CLEARABLE_FIELDS: frozenset[str] = frozenset(
    {
        "test_standard_raw",
        "condition_temp_c",
        "condition_thickness_mm",
        "condition_frequency_hz",
        "condition_load_mpa",
        "condition_load_kg",
        "condition_direction",
    }
)


@dataclass(frozen=True, slots=True)
class ReviewActionResult:
    """One approve, edit-approve, or reject after the transaction body succeeds."""

    prop_id: str
    review_status: str
    trust_level: str
    conflict_group_id: str | None
    summary: ConflictCheckSummary
    outbox_seq_ids: tuple[int, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "prop_id": self.prop_id,
            "review_status": self.review_status,
            "trust_level": self.trust_level,
            "conflict_group_id": self.conflict_group_id,
            "outbox_seq_ids": list(self.outbox_seq_ids),
            "rechecked_singleton_ids": list(self.summary.rechecked_singleton_ids),
            "restored_auto_approved_ids": list(self.summary.restored_auto_approved_ids),
            "demoted_pending_ids": list(self.summary.demoted_pending_ids),
            "secondary_conflict_groups": [
                {"conflict_group_id": group_id, "prop_ids": list(prop_ids)}
                for group_id, prop_ids in self.summary.secondary_conflict_groups
            ],
        }


def list_review_queue(
    conn: Connection[Any],
    *,
    status: str = "open",
    doc_id: str | None = None,
    safe_deferral_only: bool = False,
) -> list[dict[str, Any]]:
    """Return review-queue rows, newest id last, with the linked property fields."""

    if status not in {"open", "resolved", "dismissed"}:
        raise ValueError(f"unsupported review status: {status!r}")
    extra_009_cols = _optional_009_columns(conn)
    extra_select_parts = [
        "p.test_standard_raw",
        "p.test_standard_family",
        "p.condition_temp_c",
        "p.condition_thickness_mm",
        "p.condition_frequency_hz",
        "p.condition_load_mpa",
        "p.condition_extra_json",
    ]
    if "condition_load_kg" in extra_009_cols:
        extra_select_parts.append("p.condition_load_kg")
    if "condition_direction" in extra_009_cols:
        extra_select_parts.append("p.condition_direction")
    extra_select_sql = ", ".join(extra_select_parts)

    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            f"""
            SELECT
                q.review_id, q.prop_id, q.block_id, q.doc_id, q.reason_code,
                q.is_safe_deferral, q.status, q.reviewer_note, q.payload_json,
                q.created_at, q.resolved_at,
                p.grade_id, p.property_name_std, p.review_status, p.trust_level,
                p.raw_value_str, p.raw_unit, p.value_role, p.conflict_group_id,
                p.si_lower, p.si_upper,
                {extra_select_sql}
            FROM review_queue q
            LEFT JOIN material_properties p ON p.prop_id = q.prop_id
            WHERE q.status = %(status)s
              AND (%(doc_id)s::varchar IS NULL OR q.doc_id = %(doc_id)s)
              AND (%(safe_only)s = FALSE OR q.is_safe_deferral = TRUE)
            ORDER BY q.review_id
            """,
            {
                "status": status,
                "doc_id": doc_id,
                "safe_only": safe_deferral_only,
            },
        )
        return [_public_row(dict(row)) for row in cursor.fetchall()]


def approve_property(
    conn: Connection[Any],
    prop_id: str,
    *,
    reviewer_note: str = "",
    supersede_existing: Sequence[str] = (),
) -> ReviewActionResult:
    """Promote one row to ``approved (expert_verified)`` or refuse it.

    A value that fails the searchable CHECK, or ``value_role='unspecified'``,
    is rejected here. Use ``edit_approve_property`` to replace the value first.
    Defense B runs before the write. This function does not commit.
    """

    with _atomic(conn):
        current = load_property_snapshot(conn, prop_id, lock=True)
        _require_latest(current)
        if not row_can_be_approved(current):
            raise ValueError(
                f"prop {prop_id} cannot be approved directly "
                f"(value_role={current.value_role!r}, "
                f"value_relation={current.value_relation!r}); "
                "use edit-approve to submit a normalized searchable value"
            )
        return _commit_approval(
            conn,
            current,
            reviewer_note=reviewer_note,
            supersede_existing=supersede_existing,
        )


def edit_approve_property(
    conn: Connection[Any],
    prop_id: str,
    *,
    raw_value_str: str | None = None,
    raw_unit: str | None = None,
    value_role: str | None = None,
    condition_state: str | None = None,
    test_standard_raw: str | None = None,
    condition_temp_c: float | None = None,
    condition_thickness_mm: float | None = None,
    condition_frequency_hz: float | None = None,
    condition_load_mpa: float | None = None,
    condition_load_kg: float | None = None,
    condition_direction: str | None = None,
    clear_fields: Sequence[str] = (),
    reviewer_note: str = "",
    supersede_existing: Sequence[str] = (),
) -> ReviewActionResult:
    """Normalize an edited value, then follow the same approval transaction."""

    with _atomic(conn):
        current = load_property_snapshot(conn, prop_id, lock=True)
        _require_latest(current)
        edited = _with_edits(
            current,
            raw_value_str=raw_value_str,
            raw_unit=raw_unit,
            value_role=value_role,
            condition_state=condition_state,
            test_standard_raw=test_standard_raw,
            condition_temp_c=condition_temp_c,
            condition_thickness_mm=condition_thickness_mm,
            condition_frequency_hz=condition_frequency_hz,
            condition_load_mpa=condition_load_mpa,
            condition_load_kg=condition_load_kg,
            condition_direction=condition_direction,
            clear_fields=clear_fields,
        )
        _check_mandatory_conditions(edited)
        if not row_can_be_approved(edited):
            raise ValueError(
                f"prop {prop_id} is still not approvable after edit "
                f"(value_role={edited.value_role!r}, "
                f"value_relation={edited.value_relation!r}, "
                f"si=({edited.si_lower}, {edited.si_upper}))"
            )
        return _commit_approval(
            conn,
            edited,
            reviewer_note=reviewer_note,
            supersede_existing=supersede_existing,
        )


def reject_property(
    conn: Connection[Any],
    prop_id: str,
    *,
    reviewer_note: str = "",
) -> ReviewActionResult:
    """Reject one row, recheck its partition, and enqueue its property card."""

    with _atomic(conn):
        current = load_property_snapshot(conn, prop_id, lock=True)
        _update_review(
            conn,
            [current.prop_id],
            review_status="rejected",
            conflict_group_id=None,
        )
        _resolve_open(
            conn,
            current.prop_id,
            note=reviewer_note or "rejected",
            status="resolved",
        )
        summary = reconcile_conflict_groups_and_partition(conn, {current.partition})
        seq_ids = _enqueue_cards(
            conn,
            {(current.grade_id, current.doc_id), *summary.touched_cards},
        )
        refreshed = load_property_snapshot(conn, current.prop_id)
        return ReviewActionResult(
            prop_id=refreshed.prop_id,
            review_status=refreshed.review_status,
            trust_level=refreshed.trust_level,
            conflict_group_id=refreshed.conflict_group_id,
            summary=summary,
            outbox_seq_ids=seq_ids,
        )


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry. Returns 0, 2 when defense B blocks, or 1 on a bad request."""

    parser = _parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    with connect(args.database_url) as conn:
        try:
            payload = _dispatch(conn, args)
        except ExpertConflictBlockedError as exc:
            _emit(
                {
                    "ok": False,
                    "code": exc.code,
                    "conflicting_prop_ids": list(exc.conflicting_prop_ids),
                    "message": str(exc),
                },
                json_mode=args.json,
            )
            return 2
        except ValueError as exc:
            _emit(
                {"ok": False, "code": "INVALID_REVIEW_REQUEST", "message": str(exc)},
                json_mode=args.json,
            )
            return 1
    _emit(payload, json_mode=args.json)
    return 0


def _commit_approval(
    conn: Connection[Any],
    target: PropertyRowSnapshot,
    *,
    reviewer_note: str,
    supersede_existing: Sequence[str],
) -> ReviewActionResult:
    covered = check_expert_approval_conflicts(
        conn,
        target,
        supersede_existing=supersede_existing,
    )
    superseded_cards, superseded_partitions = _reject_superseded_experts(
        conn,
        supersede_existing,
        reviewer_note=reviewer_note,
        covered_ids=covered,
    )
    _write_approved_row(conn, target)
    _resolve_open(
        conn,
        target.prop_id,
        note=reviewer_note,
        status="resolved",
    )
    summary = reconcile_conflict_groups_and_partition(
        conn,
        {target.partition, *superseded_partitions},
    )
    seq_ids = _enqueue_cards(
        conn,
        {
            (target.grade_id, target.doc_id),
            *superseded_cards,
            *summary.touched_cards,
        },
    )
    refreshed = load_property_snapshot(conn, target.prop_id)
    return ReviewActionResult(
        prop_id=refreshed.prop_id,
        review_status=refreshed.review_status,
        trust_level=refreshed.trust_level,
        conflict_group_id=refreshed.conflict_group_id,
        summary=summary,
        outbox_seq_ids=seq_ids,
    )


def _validate_positive_finite(name: str, value: float | None) -> float | None:
    if value is None:
        return None
    fval = math.nan if isinstance(value, bool) else float(value)
    if not math.isfinite(fval) or fval <= 0:
        raise ValueError(f"{name} must be a finite positive number, got {value!r}")
    return fval


def _validate_temp_c(value: float | None) -> float | None:
    if value is None:
        return None
    fval = math.nan if isinstance(value, bool) else float(value)
    if not math.isfinite(fval) or fval < _ABS_ZERO_C:
        raise ValueError(f"condition_temp_c must be finite and >= -273.15, got {value!r}")
    return fval


def _validate_direction(value: str | None) -> str | None:
    if value is None:
        return None
    if value not in _DIRECTIONS:
        raise ValueError(
            f"unsupported condition_direction: {value!r}; allowed values are MD, TD, ISO"
        )
    return value


def _check_mandatory_conditions(row: PropertyRowSnapshot) -> None:
    """Enforce mandatory physical test conditions from ``verifier._MANDATORY``."""

    from polymer_kb.ingestion.verifier import _MANDATORY

    required_fields = _MANDATORY.get(row.property_name_std)
    if not required_fields:
        return
    extra = row.condition_extra_json if isinstance(row.condition_extra_json, dict) else {}
    missing: list[str] = []
    for field_name in required_fields:
        if field_name == "condition_load_kg":
            value = (
                row.condition_load_kg
                if row.condition_load_kg is not None
                else extra.get("load_kg")
            )
        else:
            value = getattr(row, field_name, None)
        if value is None:
            missing.append(field_name)
    if missing:
        raise ValueError(
            f"missing_mandatory_condition: {row.property_name_std} requires "
            + ", ".join(missing)
        )


def _with_edits(
    row: PropertyRowSnapshot,
    *,
    raw_value_str: str | None,
    raw_unit: str | None,
    value_role: str | None,
    condition_state: str | None,
    test_standard_raw: str | None = None,
    condition_temp_c: float | None = None,
    condition_thickness_mm: float | None = None,
    condition_frequency_hz: float | None = None,
    condition_load_mpa: float | None = None,
    condition_load_kg: float | None = None,
    condition_direction: str | None = None,
    clear_fields: Sequence[str] = (),
) -> PropertyRowSnapshot:
    clear_list = list(dict.fromkeys(clear_fields))
    for field_name in clear_list:
        if field_name not in _CLEARABLE_FIELDS:
            raise ValueError(f"unsupported clear_fields entry: {field_name!r}")
    supplied_clearable: dict[str, Any] = {
        "test_standard_raw": test_standard_raw,
        "condition_temp_c": condition_temp_c,
        "condition_thickness_mm": condition_thickness_mm,
        "condition_frequency_hz": condition_frequency_hz,
        "condition_load_mpa": condition_load_mpa,
        "condition_load_kg": condition_load_kg,
        "condition_direction": condition_direction,
    }
    for field_name in clear_list:
        if supplied_clearable[field_name] is not None:
            raise ValueError(
                f"field {field_name!r} cannot be both set and included in clear_fields"
            )
    clear_set = set(clear_list)

    updated = row
    if raw_value_str is not None or raw_unit is not None:
        value_text = row.raw_value_str if raw_value_str is None else raw_value_str
        unit_text = row.raw_unit if raw_unit is None else raw_unit
        if not value_text:
            raise ValueError("raw_value_str is required to normalize an edited value")
        result = normalize_property_value(row.property_name_std, value_text, unit_text)
        if not result.ok:
            raise ValueError(
                "edited value is not approvable: "
                f"{result.failure_code}: {result.failure_reason}"
            )
        updated = replace(
            updated,
            raw_value_str=result.raw_value_str,
            raw_unit=result.raw_unit,
            value_relation=result.value_relation,
            si_lower=result.si_lower,
            si_upper=result.si_upper,
            si_lower_inclusive=result.si_lower_inclusive,
            si_upper_inclusive=result.si_upper_inclusive,
            is_approximate=result.is_approximate,
            si_unit=result.si_unit,
            enum_value_std=result.enum_value_std,
        )
    if value_role is not None:
        if value_role not in _ROLES:
            raise ValueError(f"unsupported value_role: {value_role!r}")
        updated = replace(updated, value_role=value_role)
    if condition_state is not None:
        if condition_state not in _STATES:
            raise ValueError(f"unsupported condition_state: {condition_state!r}")
        updated = replace(updated, condition_state=condition_state)
    if "test_standard_raw" in clear_set:
        updated = replace(
            updated,
            test_standard_raw=None,
            test_standard_family=None,
            specimen_code=None,
        )
    elif test_standard_raw is not None:
        if "\x00" in test_standard_raw:
            raise ValueError("test_standard_raw must not contain NUL bytes")
        stripped_std = test_standard_raw.strip()
        if not stripped_std:
            raise ValueError("test_standard_raw must not be blank")
        norm = normalize_test_standard(stripped_std)
        updated = replace(
            updated,
            test_standard_raw=norm.raw,
            test_standard_family=norm.family,
            specimen_code=(
                norm.specimen_code if norm.specimen_code is not None else updated.specimen_code
            ),
        )
    if "condition_temp_c" in clear_set:
        updated = replace(updated, condition_temp_c=None)
    else:
        temp_val = _validate_temp_c(condition_temp_c)
        if temp_val is not None:
            updated = replace(updated, condition_temp_c=temp_val)
    if "condition_thickness_mm" in clear_set:
        updated = replace(updated, condition_thickness_mm=None)
    else:
        thickness_val = _validate_positive_finite("condition_thickness_mm", condition_thickness_mm)
        if thickness_val is not None:
            updated = replace(updated, condition_thickness_mm=thickness_val)
    if "condition_frequency_hz" in clear_set:
        updated = replace(updated, condition_frequency_hz=None)
    else:
        freq_val = _validate_positive_finite("condition_frequency_hz", condition_frequency_hz)
        if freq_val is not None:
            updated = replace(updated, condition_frequency_hz=freq_val)
    if "condition_load_mpa" in clear_set:
        updated = replace(updated, condition_load_mpa=None)
    else:
        load_mpa_val = _validate_positive_finite("condition_load_mpa", condition_load_mpa)
        if load_mpa_val is not None:
            updated = replace(updated, condition_load_mpa=load_mpa_val)
    load_kg_val = _validate_positive_finite("condition_load_kg", condition_load_kg)
    dir_val = _validate_direction(condition_direction)
    clearing_load_kg = "condition_load_kg" in clear_set
    clearing_dir = "condition_direction" in clear_set
    if load_kg_val is not None or dir_val is not None or clearing_load_kg or clearing_dir:
        extra = dict(updated.condition_extra_json or {})
        if clearing_load_kg:
            extra.pop("load_kg", None)
            updated = replace(updated, condition_load_kg=None)
        elif load_kg_val is not None:
            extra["load_kg"] = load_kg_val
            updated = replace(updated, condition_load_kg=load_kg_val)
        if clearing_dir:
            extra.pop("direction", None)
            updated = replace(updated, condition_direction=None)
        elif dir_val is not None:
            extra["direction"] = dir_val
            updated = replace(updated, condition_direction=dir_val)
        updated = replace(updated, condition_extra_json=extra)
    return updated


def _write_approved_row(conn: Connection[Any], row: PropertyRowSnapshot) -> None:
    extra_cols = _optional_009_columns(conn)
    set_clauses = [
        "raw_value_str = %(raw_value_str)s",
        "raw_unit = %(raw_unit)s",
        "value_role = %(value_role)s",
        "value_relation = %(value_relation)s",
        "si_lower = %(si_lower)s",
        "si_lower_inclusive = %(si_lower_inclusive)s",
        "si_upper = %(si_upper)s",
        "si_upper_inclusive = %(si_upper_inclusive)s",
        "is_approximate = %(is_approximate)s",
        "si_unit = %(si_unit)s",
        "enum_value_std = %(enum_value_std)s",
        "test_standard_raw = %(test_standard_raw)s",
        "test_standard_family = %(test_standard_family)s",
        "specimen_code = %(specimen_code)s",
        "condition_state = %(condition_state)s",
        "condition_temp_c = %(condition_temp_c)s",
        "condition_thickness_mm = %(condition_thickness_mm)s",
        "condition_frequency_hz = %(condition_frequency_hz)s",
        "condition_load_mpa = %(condition_load_mpa)s",
        "condition_extra_json = %(condition_extra_json)s",
    ]
    params: dict[str, Any] = {
        "prop_id": row.prop_id,
        "raw_value_str": row.raw_value_str,
        "raw_unit": row.raw_unit,
        "value_role": row.value_role,
        "value_relation": row.value_relation,
        "si_lower": row.si_lower,
        "si_lower_inclusive": row.si_lower_inclusive,
        "si_upper": row.si_upper,
        "si_upper_inclusive": row.si_upper_inclusive,
        "is_approximate": row.is_approximate,
        "si_unit": row.si_unit,
        "enum_value_std": row.enum_value_std,
        "test_standard_raw": row.test_standard_raw,
        "test_standard_family": row.test_standard_family,
        "specimen_code": row.specimen_code,
        "condition_state": row.condition_state,
        "condition_temp_c": row.condition_temp_c,
        "condition_thickness_mm": row.condition_thickness_mm,
        "condition_frequency_hz": row.condition_frequency_hz,
        "condition_load_mpa": row.condition_load_mpa,
        "condition_extra_json": Jsonb(row.condition_extra_json or {}),
    }
    if "condition_load_kg" in extra_cols:
        set_clauses.append("condition_load_kg = %(condition_load_kg)s")
        params["condition_load_kg"] = row.condition_load_kg
    if "condition_direction" in extra_cols:
        set_clauses.append("condition_direction = %(condition_direction)s")
        params["condition_direction"] = row.condition_direction
    set_clauses.extend(
        [
            "trust_level = 'expert_verified'",
            "review_status = 'approved'",
            "conflict_group_id = NULL",
            "updated_at = NOW()",
        ]
    )
    set_sql = ",\n            ".join(set_clauses)
    conn.execute(
        f"""
        UPDATE material_properties
        SET {set_sql}
        WHERE prop_id = %(prop_id)s
        """,
        params,
    )


def _reject_superseded_experts(
    conn: Connection[Any],
    prop_ids: Sequence[str],
    *,
    reviewer_note: str,
    covered_ids: Sequence[str],
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """Reject listed experts and return their card pairs and partitions."""

    cards: set[tuple[str, str]] = set()
    partitions: set[tuple[str, str]] = set()
    ordered = list(dict.fromkeys(prop_ids))
    if not ordered:
        return cards, partitions
    _update_review(
        conn,
        ordered,
        review_status="rejected",
        conflict_group_id=None,
    )
    for prop_id in ordered:
        row = load_property_snapshot(conn, prop_id)
        cards.add((row.grade_id, row.doc_id))
        partitions.add(row.partition)
        _resolve_open(conn, prop_id, note=reviewer_note, status="resolved")
        conn.execute(
            """
            INSERT INTO review_queue (
                prop_id, block_id, doc_id, reason_code, is_safe_deferral,
                status, reviewer_note, payload_json, resolved_at
            ) VALUES (
                %(prop_id)s, %(block_id)s, %(doc_id)s, 'expert_row_superseded',
                FALSE, 'resolved', %(note)s, %(payload)s, NOW()
            )
            """,
            {
                "prop_id": row.prop_id,
                "block_id": row.block_id,
                "doc_id": row.doc_id,
                "note": reviewer_note,
                "payload": Jsonb(
                    {
                        "prop_id": row.prop_id,
                        "reason_code": "expert_row_superseded",
                        "covered_conflict": prop_id in set(covered_ids),
                    }
                ),
            },
        )
    return cards, partitions


def _enqueue_cards(
    conn: Connection[Any],
    pairs: set[tuple[str, str]],
) -> tuple[int, ...]:
    seq_ids: list[int] = []
    for grade_id, doc_id in sorted(pairs):
        seq_ids.append(enqueue_property_card_outbox(conn, grade_id, doc_id, "UPSERT"))
    return tuple(seq_ids)


def _require_latest(row: PropertyRowSnapshot) -> None:
    if not row.is_latest_revision:
        raise ValueError(
            f"prop {row.prop_id} is not the latest revision and cannot be approved"
        )


def _public_row(row: Mapping[str, Any]) -> dict[str, Any]:
    public: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, datetime | date):
            public[key] = value.isoformat()
        else:
            public[key] = value
    extra = public.pop("condition_extra_json", None)
    extra_dict = extra if isinstance(extra, dict) else {}
    if public.get("condition_load_kg") is None:
        raw_load_kg = extra_dict.get("load_kg")
        if raw_load_kg is not None and not isinstance(raw_load_kg, bool):
            try:
                fval = float(raw_load_kg)
                public["condition_load_kg"] = fval if math.isfinite(fval) else None
            except (TypeError, ValueError):
                public["condition_load_kg"] = None
        else:
            public.setdefault("condition_load_kg", None)
    if public.get("condition_direction") is None:
        raw_dir = extra_dict.get("direction")
        public["condition_direction"] = raw_dir if raw_dir in _DIRECTIONS else None
    return public


def _dispatch(conn: Connection[Any], args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "list":
        items = list_review_queue(
            conn,
            status=args.status,
            doc_id=args.doc_id,
            safe_deferral_only=args.safe_deferral_only,
        )
        return {"ok": True, "command": "list", "items": items}
    supersede = tuple(getattr(args, "supersede_existing", None) or [])
    if args.command == "approve":
        result = approve_property(
            conn,
            args.prop_id,
            reviewer_note=args.reviewer_note,
            supersede_existing=supersede,
        )
        return {"ok": True, "command": "approve", **result.as_dict()}
    if args.command == "edit-approve":
        raw_value = args.raw_value_str if args.raw_value_str is not None else args.raw_value
        clear_fields = tuple(getattr(args, "clear_fields", None) or ())
        result = edit_approve_property(
            conn,
            args.prop_id,
            raw_value_str=raw_value,
            raw_unit=args.raw_unit,
            value_role=args.value_role,
            condition_state=args.condition_state,
            test_standard_raw=args.test_standard_raw,
            condition_temp_c=args.condition_temp_c,
            condition_thickness_mm=args.condition_thickness_mm,
            condition_frequency_hz=args.condition_frequency_hz,
            condition_load_mpa=args.condition_load_mpa,
            condition_load_kg=args.condition_load_kg,
            condition_direction=args.condition_direction,
            clear_fields=clear_fields,
            reviewer_note=args.reviewer_note,
            supersede_existing=supersede,
        )
        return {"ok": True, "command": "edit-approve", **result.as_dict()}
    if args.command == "reject":
        result = reject_property(
            conn,
            args.prop_id,
            reviewer_note=args.reviewer_note,
        )
        return {"ok": True, "command": "reject", **result.as_dict()}
    raise ValueError(f"unsupported command: {args.command!r}")


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--database-url", default=None)
    common.add_argument("--json", action="store_true")
    parser = argparse.ArgumentParser(
        prog="polymer_kb.ingestion.review_cli",
        parents=[common],
        description="Review extracted polymer properties.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    listing = commands.add_parser("list", parents=[common], help="list review queue rows")
    listing.add_argument("--status", default="open")
    listing.add_argument("--doc-id", default=None)
    listing.add_argument("--safe-deferral-only", action="store_true")

    approve = commands.add_parser("approve", parents=[common], help="approve one property")
    approve.add_argument("prop_id")
    approve.add_argument("--reviewer-note", default="")
    approve.add_argument("--supersede-existing", action="append", default=None)

    edit = commands.add_parser(
        "edit-approve",
        parents=[common],
        help="edit a value and approve it",
    )
    edit.add_argument("prop_id")
    edit.add_argument("--raw-value-str", default=None)
    edit.add_argument("--raw-value", default=None)
    edit.add_argument("--raw-unit", default=None)
    edit.add_argument("--value-role", default=None, choices=_ROLES)
    edit.add_argument("--condition-state", default=None, choices=_STATES)
    edit.add_argument("--test-standard-raw", default=None)
    edit.add_argument("--condition-temp-c", type=float, default=None)
    edit.add_argument("--condition-thickness-mm", type=float, default=None)
    edit.add_argument("--condition-frequency-hz", type=float, default=None)
    edit.add_argument("--condition-load-mpa", type=float, default=None)
    edit.add_argument("--condition-load-kg", type=float, default=None)
    edit.add_argument("--condition-direction", default=None, choices=_DIRECTIONS)
    edit.add_argument(
        "--clear-field",
        dest="clear_fields",
        action="append",
        choices=sorted(_CLEARABLE_FIELDS),
        default=None,
    )
    edit.add_argument("--reviewer-note", default="")
    edit.add_argument("--supersede-existing", action="append", default=None)

    reject = commands.add_parser("reject", parents=[common], help="reject one property")
    reject.add_argument("prop_id")
    reject.add_argument("--reviewer-note", default="")
    return parser


def _emit(payload: Mapping[str, Any], *, json_mode: bool) -> None:
    if json_mode:
        print(json.dumps(payload, ensure_ascii=False, default=_json_default))
        return
    if payload.get("ok") is False:
        print(payload.get("message") or payload.get("code"))
        return
    command = payload.get("command")
    if command == "list":
        items = payload.get("items") or []
        if not items:
            print("review queue is empty")
            return
        for item in items:
            print(
                f"{item.get('review_id')} {item.get('prop_id')} "
                f"{item.get('reason_code')} {item.get('status')}"
            )
        return
    print(
        f"{command} {payload.get('prop_id')} -> "
        f"{payload.get('review_status')} {payload.get('trust_level')}"
    )


def _json_default(value: Any) -> str:
    if isinstance(value, datetime | date):
        return value.isoformat()
    return str(value)


if __name__ == "__main__":
    sys.exit(main())
