"""Conflict closure for verified property rows (PRD §3.5).

Automatic extracts never downgrade an ``approved (expert_verified)`` row.
A second contradictory expert approval is refused unless the caller lists
every conflicting expert id in ``supersede_existing``. After a conflict group
shrinks to one latest row, that survivor is rechecked against the whole
same-key set, including expert rows. Restored ``auto_approved`` rows are
scanned again, in the same transaction, so two survivors cannot both become
searchable when they conflict with each other.

Empty numeric intervals are skipped before ``intervals_intersect``. That call
raises ``InvalidIntervalError`` on ``(NULL, NULL)`` and would abort the batch.
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import uuid
import weakref
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row, tuple_row
from psycopg.types.json import Jsonb

from polymer_kb.domain.conditions import TestCondition, conditions_equal, value_role_bucket
from polymer_kb.domain.intervals import NormalizedInterval, compute_tol, intervals_intersect
from polymer_kb.domain.properties import PROPERTY_VOCABULARY

logger = logging.getLogger(__name__)
_CENTER_CONFLICT_RATIO = 0.10
_UNSUPPORTED_RELATIONS = frozenset(
    {"plus_minus_unsupported", "bounded_open_unsupported"}
)
_MODEL_CONFLICT_STATUSES = frozenset({"auto_approved", "conflict"})
_INACTIVE_STATUSES = frozenset({"rejected", "superseded"})
_SAVEPOINTS = itertools.count(1)
_VALID_DIRECTIONS = frozenset({"MD", "TD", "ISO", "IN_PLANE", "THROUGH_PLANE"})
_OPTIONAL_009_COLUMNS = ("condition_load_kg", "condition_direction")
_CONN_009_COLUMNS_CACHE: weakref.WeakKeyDictionary[Any, dict[str, tuple[str, ...]]] = (
    weakref.WeakKeyDictionary()
)

_INSERT_COLUMNS = (
    "prop_id",
    "doc_id",
    "block_id",
    "grade_id",
    "property_category",
    "property_name_std",
    "property_name_raw",
    "value_role",
    "raw_value_str",
    "raw_unit",
    "value_relation",
    "si_lower",
    "si_lower_inclusive",
    "si_upper",
    "si_upper_inclusive",
    "is_approximate",
    "si_unit",
    "enum_value_std",
    "test_standard_raw",
    "test_standard_family",
    "specimen_code",
    "condition_state",
    "condition_temp_c",
    "condition_humidity_pct",
    "condition_frequency_hz",
    "condition_thickness_mm",
    "condition_load_mpa",
    "condition_extra_json",
    "source_row_idx",
    "source_col_idx",
    "bound_col_header",
    "bound_footnote_markers",
    "condition_provenance_json",
    "evidence_quote",
    "evidence_page",
    "evidence_bbox",
    "trust_level",
    "review_status",
    "conflict_group_id",
    "is_latest_revision",
    "verifier_report_json",
    "llm_self_note",
    "extraction_meta_json",
)


class ExpertConflictBlockedError(ValueError):
    """Defense B refused a contradictory expert approval.

    ``code`` stays ``EXPERT_CONFLICT_BLOCKED``. ``conflicting_prop_ids`` lists
    the active expert rows that were not named in ``supersede_existing``.
    """

    code = "EXPERT_CONFLICT_BLOCKED"

    def __init__(
        self,
        conflicting_prop_ids: Sequence[str],
        message: str | None = None,
    ) -> None:
        self.conflicting_prop_ids = tuple(conflicting_prop_ids)
        listed = ", ".join(self.conflicting_prop_ids) or "(none)"
        detail = message or (
            "EXPERT_CONFLICT_BLOCKED: approval contradicts active "
            f"expert_verified rows [{listed}]. Pass supersede_existing to "
            "reject those rows in the same transaction."
        )
        super().__init__(detail)


@dataclass(frozen=True, slots=True)
class PropertyRowSnapshot:
    """One ``material_properties`` row used for conflict comparison."""

    prop_id: str
    doc_id: str
    block_id: str
    grade_id: str
    property_category: str
    property_name_std: str
    property_name_raw: str | None
    value_role: str
    raw_value_str: str | None
    raw_unit: str | None
    value_relation: str
    si_lower: float | None
    si_lower_inclusive: bool
    si_upper: float | None
    si_upper_inclusive: bool
    is_approximate: bool
    si_unit: str | None
    enum_value_std: str | None
    test_standard_raw: str | None
    test_standard_family: str | None
    specimen_code: str | None
    condition_state: str
    condition_temp_c: float | None
    condition_humidity_pct: float | None
    condition_frequency_hz: float | None
    condition_thickness_mm: float | None
    condition_load_mpa: float | None
    condition_extra_json: dict[str, Any]
    source_row_idx: int | None
    source_col_idx: int | None
    bound_col_header: str | None
    bound_footnote_markers: tuple[Any, ...]
    evidence_quote: str | None
    evidence_page: int | None
    trust_level: str
    review_status: str
    conflict_group_id: str | None
    is_latest_revision: bool
    verifier_report_json: dict[str, Any] | None
    llm_self_note: str | None
    extraction_meta_json: dict[str, Any] | None
    condition_provenance_json: dict[str, Any] = field(default_factory=dict)
    evidence_bbox: Any = None
    condition_load_kg: float | None = None
    condition_direction: str | None = None

    @property
    def partition(self) -> tuple[str, str]:
        return (self.grade_id, self.property_name_std)

    def test_condition(self) -> TestCondition:
        state = self.condition_state or "unspecified"
        load_kg = self.condition_load_kg
        if load_kg is None and self.condition_extra_json:
            load_kg = _positive_float_or_none(self.condition_extra_json.get("load_kg"))
        direction = _direction_or_none(self.condition_direction)
        if direction is None and self.condition_extra_json:
            direction = _direction_or_none(self.condition_extra_json.get("direction"))
        return TestCondition(
            condition_state=state,  # type: ignore[arg-type]
            condition_temp_c=self.condition_temp_c,
            condition_humidity_pct=self.condition_humidity_pct,
            condition_thickness_mm=self.condition_thickness_mm,
            condition_load_mpa=self.condition_load_mpa,
            condition_load_kg=load_kg,
            condition_frequency_hz=self.condition_frequency_hz,
            condition_direction=direction,
            specimen_code=self.specimen_code,
            test_standard_family=self.test_standard_family,
        )

    def verifier_passed(self) -> bool:
        """Original deterministic check. A missing flag counts as passed."""

        report = self.verifier_report_json
        if not isinstance(report, dict):
            return True
        return bool(report.get("passed", True))


@dataclass(frozen=True, slots=True)
class ConflictCheckSummary:
    """Singleton recheck plus the secondary same-key scan.

    ``restored_auto_approved_ids`` records rows phase 1 returned to
    ``auto_approved``, including rows phase 2 immediately regrouped.
    ``secondary_conflict_groups`` is ``(new_group_id, prop_ids)`` for every
    component the closing scan created.
    """

    partitions: tuple[tuple[str, str], ...]
    rechecked_singleton_ids: tuple[str, ...]
    restored_auto_approved_ids: tuple[str, ...]
    demoted_pending_ids: tuple[str, ...]
    secondary_conflict_groups: tuple[tuple[str, tuple[str, ...]], ...]
    touched_cards: tuple[tuple[str, str], ...]


def is_double_null_numeric(row: Any) -> bool:
    """True for a non-enum row whose SI bounds are both NULL.

    Enum rows keep null bounds on purpose and are not skipped.
    """

    relation = _text(_get(row, "value_relation")) or "exact"
    if relation == "enum":
        return False
    return _get(row, "si_lower") is None and _get(row, "si_upper") is None


def same_conflict_key(a: Any, b: Any) -> bool:
    """True when two rows share a conflict-equivalence key.

    ``unspecified`` roles do not pair. ``typical`` and ``nominal`` share one
    bucket. ``ISO 527-2/1A`` and ``1B`` stay apart because ``specimen_code``
    fails ``conditions_equal``.
    """

    grade_a = _get(a, "grade_id")
    grade_b = _get(b, "grade_id")
    prop_a = _get(a, "property_name_std")
    prop_b = _get(b, "property_name_std")
    if not grade_a or not grade_b or grade_a != grade_b:
        return False
    if not prop_a or not prop_b or prop_a != prop_b:
        return False
    bucket_a = value_role_bucket(str(_get(a, "value_role") or "typical"))
    bucket_b = value_role_bucket(str(_get(b, "value_role") or "typical"))
    if bucket_a == "unspecified" or bucket_b == "unspecified":
        return False
    if bucket_a != bucket_b:
        return False
    return conditions_equal(_condition_of(a), _condition_of(b))


def values_conflict(a: Any, b: Any) -> bool:
    """True when same-key values exceed the PRD §3.5 conflict threshold.

    Double-null numeric rows return False and never call
    ``intervals_intersect``. Enum rows conflict when ``enum_value_std``
    differs. Numeric rows that still intersect do not conflict. A disjoint
    open or half-infinite side conflicts immediately. Two bounded intervals
    conflict only when the relative gap of their centers is greater than 10%.
    A gap of 10% or less is a legal multi-source difference.
    """

    if is_double_null_numeric(a) or is_double_null_numeric(b):
        return False
    relation_a = _text(_get(a, "value_relation")) or "exact"
    relation_b = _text(_get(b, "value_relation")) or "exact"
    if relation_a == "enum" or relation_b == "enum":
        return _get(a, "enum_value_std") != _get(b, "enum_value_std")

    interval_a = _interval_of(a)
    interval_b = _interval_of(b)
    if interval_a.is_empty_bounds or interval_b.is_empty_bounds:
        return False
    endpoints = [
        value
        for value in (
            interval_a.lower,
            interval_a.upper,
            interval_b.lower,
            interval_b.upper,
        )
        if value is not None
    ]
    scale = max((abs(value) for value in endpoints), default=0.0)
    property_name = str(_get(a, "property_name_std") or _get(b, "property_name_std"))
    tolerance = compute_tol(scale, property_name_std=property_name)
    if intervals_intersect(interval_a, interval_b, tolerance):
        return False
    unbounded = (
        interval_a.lower is None
        or interval_a.upper is None
        or interval_b.lower is None
        or interval_b.upper is None
    )
    if unbounded:
        return True
    center_a = (interval_a.lower + interval_a.upper) / 2.0
    center_b = (interval_b.lower + interval_b.upper) / 2.0
    relative = abs(center_a - center_b) / max(abs(center_a), abs(center_b), 1e-12)
    return relative > _CENTER_CONFLICT_RATIO


def persist_verified_properties(
    conn: Connection[Any],
    drafts: Sequence[Any],
) -> list[PropertyRowSnapshot]:
    """Insert verified drafts and close conflicts inside the caller transaction.

    Failed or double-null drafts land in ``pending_review``. An auto candidate
    that conflicts with an active expert row stays out of that expert's group
    and enters review as ``conflict_with_expert_verified``. Model rows that
    conflict, including siblings in the same batch, share one
    ``conflict_group_id``. This function does not commit.
    """

    with _atomic(conn):
        inserted: list[PropertyRowSnapshot] = []
        batch_prop_ids: set[str] = set()
        displaced_cards: set[tuple[str, str]] = set()
        for draft in drafts:
            snapshot = _snapshot_from_draft(draft)
            if not _auto_candidate(draft, snapshot):
                pending = replace(
                    snapshot,
                    review_status="pending_review",
                    trust_level="model_extracted",
                    conflict_group_id=None,
                )
                _require_check(pending)
                _insert_property(conn, pending)
                _open_review(
                    conn,
                    pending,
                    _draft_reason(draft, pending),
                    is_safe=bool(_get(draft, "is_safe_deferral")),
                )
                inserted.append(pending)
                batch_prop_ids.add(pending.prop_id)
                continue

            active = _lock_latest(conn, snapshot.grade_id, snapshot.property_name_std)
            expert_hits = _matching_conflicts(
                snapshot,
                active,
                statuses=frozenset({"approved"}),
                trust_levels=frozenset({"expert_verified"}),
            )
            if expert_hits:
                pending = replace(
                    snapshot,
                    review_status="pending_review",
                    trust_level="model_extracted",
                    conflict_group_id=None,
                )
                _require_check(pending)
                _insert_property(conn, pending)
                _open_review(
                    conn,
                    pending,
                    "conflict_with_expert_verified",
                    is_safe=False,
                    payload={"expert_prop_ids": [row.prop_id for row in expert_hits]},
                )
                inserted.append(pending)
                batch_prop_ids.add(pending.prop_id)
                continue

            model_hits = _matching_conflicts(
                snapshot,
                active,
                statuses=_MODEL_CONFLICT_STATUSES,
                trust_levels=frozenset({"model_extracted"}),
            )
            if model_hits:
                grouped = _with_group_members(model_hits, active)
                group_id = _choose_group_id(
                    [row.conflict_group_id for row in grouped]
                )
                peer_ids = [row.prop_id for row in grouped]
                if peer_ids:
                    _update_review(
                        conn,
                        peer_ids,
                        review_status="conflict",
                        conflict_group_id=group_id,
                        trust_level="model_extracted",
                    )
                    peer_set = set(peer_ids)
                    inserted = [
                        replace(
                            item,
                            review_status="conflict",
                            trust_level="model_extracted",
                            conflict_group_id=group_id,
                        )
                        if item.prop_id in peer_set
                        else item
                        for item in inserted
                    ]
                for peer in grouped:
                    if (
                        peer.review_status == "auto_approved"
                        and peer.prop_id not in batch_prop_ids
                    ):
                        displaced_cards.add((peer.grade_id, peer.doc_id))
                    if peer.review_status != "conflict":
                        _open_review(
                            conn,
                            peer,
                            "property_value_conflict",
                            is_safe=False,
                            payload={"conflict_group_id": group_id},
                        )
                conflicted = replace(
                    snapshot,
                    review_status="conflict",
                    trust_level="model_extracted",
                    conflict_group_id=group_id,
                )
                _require_check(conflicted)
                _insert_property(conn, conflicted)
                _open_review(
                    conn,
                    conflicted,
                    "property_value_conflict",
                    is_safe=False,
                    payload={"conflict_group_id": group_id},
                )
                inserted.append(conflicted)
                batch_prop_ids.add(conflicted.prop_id)
                continue

            admitted = replace(
                snapshot,
                review_status="auto_approved",
                trust_level="model_extracted",
                conflict_group_id=None,
            )
            _require_check(admitted)
            _insert_property(conn, admitted)
            inserted.append(admitted)
            batch_prop_ids.add(admitted.prop_id)
        for grade_id, doc_id in sorted(displaced_cards):
            enqueue_property_card_outbox(conn, grade_id, doc_id, "UPSERT")
        return inserted


def check_expert_approval_conflicts(
    conn: Connection[Any],
    target_row: Any,
    *,
    supersede_existing: Sequence[str] = (),
) -> list[str]:
    """Return expert ids covered by ``supersede_existing``.

    Raises ``ExpertConflictBlockedError`` when any same-key active expert row
    still conflicts and was not listed. Every listed id must already be an
    active ``approved (expert_verified)`` row.
    """

    snapshot = _as_snapshot(target_row)
    requested = _dedupe_text(supersede_existing)
    if snapshot.prop_id in requested:
        raise ValueError(
            f"supersede_existing cannot include the target row {snapshot.prop_id}"
        )
    _require_active_experts(conn, requested)
    experts = _lock_experts(conn, snapshot.grade_id, snapshot.property_name_std)
    covered: list[str] = []
    uncovered: list[str] = []
    requested_set = set(requested)
    for expert in experts:
        if expert.prop_id == snapshot.prop_id:
            continue
        if expert.prop_id in requested_set:
            if same_conflict_key(snapshot, expert) and values_conflict(snapshot, expert):
                covered.append(expert.prop_id)
            continue
        if same_conflict_key(snapshot, expert) and values_conflict(snapshot, expert):
            uncovered.append(expert.prop_id)
    if uncovered:
        raise ExpertConflictBlockedError(uncovered)
    return covered


def reconcile_conflict_groups_and_partition(
    conn: Connection[Any],
    affected_partitions: set[tuple[str, str]] | Sequence[tuple[str, str]],
) -> ConflictCheckSummary:
    """Recheck singleton conflict groups, then scan restored rows again.

    Phase 2 runs only after every singleton in the requested partitions has
    been rechecked. That ordering is what catches a ``100 MPa`` survivor and
    a ``200 MPa`` survivor from two different groups before commit.
    """

    partitions = _partition_set(affected_partitions)
    with _atomic(conn):
        rechecked: list[str] = []
        restored: list[str] = []
        demoted: list[str] = []
        touched: set[tuple[str, str]] = set()
        for grade_id, property_name in sorted(partitions):
            outcome = _recheck_partition(conn, grade_id, property_name)
            rechecked.extend(outcome[0])
            restored.extend(outcome[1])
            demoted.extend(outcome[2])
            touched.update(outcome[3])
        secondary: list[tuple[str, tuple[str, ...]]] = []
        for grade_id, property_name in sorted(partitions):
            scan = _secondary_scan(conn, grade_id, property_name)
            demoted.extend(scan[0])
            secondary.extend(scan[1])
            touched.update(scan[2])
        return ConflictCheckSummary(
            partitions=tuple(sorted(partitions)),
            rechecked_singleton_ids=tuple(rechecked),
            restored_auto_approved_ids=tuple(restored),
            demoted_pending_ids=tuple(demoted),
            secondary_conflict_groups=tuple(secondary),
            touched_cards=tuple(sorted(touched)),
        )


def supersede_document_revision(
    conn: Connection[Any],
    revision_group_key: str,
    new_doc_id: str,
) -> ConflictCheckSummary:
    """Retire older documents in one revision group and recheck conflicts.

    Old property rows become ``superseded`` with a null conflict group. The
    new document does not keep that old group id. Open review items on the
    old documents are dismissed. The same transaction deletes old property
    cards and old ``parsed_chunk`` rows, then upserts the cards that remain.
    This function does not commit.
    """

    with _atomic(conn):
        new_doc = _lock_document(conn, new_doc_id)
        if new_doc is None:
            raise ValueError(f"new_doc_id {new_doc_id!r} does not exist")
        if new_doc["revision_group_key"] != revision_group_key:
            raise ValueError(
                f"document {new_doc_id!r} is not in revision group "
                f"{revision_group_key!r}"
            )
        old_docs = _lock_old_documents(conn, revision_group_key, new_doc_id)
        old_ids = [row["doc_id"] for row in old_docs]
        inherited_groups: set[str] = set()
        old_pairs: set[tuple[str, str]] = set()
        partitions: set[tuple[str, str]] = set()
        if old_ids:
            old_props = _lock_properties_for_docs(conn, old_ids)
            for prop in old_props:
                partitions.add((prop["grade_id"], prop["property_name_std"]))
                old_pairs.add((prop["grade_id"], prop["doc_id"]))
                if prop["conflict_group_id"]:
                    inherited_groups.add(prop["conflict_group_id"])
            _execute(
                conn,
                """
                UPDATE raw_documents
                SET is_latest_revision = FALSE, updated_at = NOW()
                WHERE doc_id = ANY(%(doc_ids)s)
                """,
                {"doc_ids": old_ids},
            )
            _execute(
                conn,
                """
                UPDATE material_properties
                SET review_status = 'superseded',
                    is_latest_revision = FALSE,
                    conflict_group_id = NULL,
                    updated_at = NOW()
                WHERE doc_id = ANY(%(doc_ids)s)
                """,
                {"doc_ids": old_ids},
            )
            note = f"superseded_by:{new_doc_id}"
            _execute(
                conn,
                """
                UPDATE review_queue
                SET status = 'dismissed',
                    reviewer_note = %(note)s,
                    resolved_at = NOW()
                WHERE doc_id = ANY(%(doc_ids)s)
                  AND status = 'open'
                """,
                {"doc_ids": old_ids, "note": note},
            )
        _execute(
            conn,
            """
            UPDATE raw_documents
            SET is_latest_revision = TRUE, updated_at = NOW()
            WHERE doc_id = %(doc_id)s
            """,
            {"doc_id": new_doc_id},
        )
        new_props = _lock_properties_for_docs(conn, [new_doc_id])
        for prop in new_props:
            partitions.add((prop["grade_id"], prop["property_name_std"]))
        _rotate_inherited_groups(conn, inherited_groups)
        summary = reconcile_conflict_groups_and_partition(conn, partitions)
        live_pairs = _latest_card_pairs(conn, partitions)
        for prop in new_props:
            live_pairs.add((prop["grade_id"], prop["doc_id"]))
        for grade_id, doc_id in sorted(old_pairs):
            enqueue_property_card_outbox(conn, grade_id, doc_id, "DELETE")
        _enqueue_parsed_chunk_deletes(conn, old_ids)
        for grade_id, doc_id in sorted(live_pairs - old_pairs):
            enqueue_property_card_outbox(conn, grade_id, doc_id, "UPSERT")
        return summary


def load_property_snapshot(
    conn: Connection[Any],
    prop_id: str,
    *,
    lock: bool = False,
) -> PropertyRowSnapshot:
    """Load one property row. ``lock`` takes ``FOR UPDATE``."""

    sql = "SELECT * FROM material_properties WHERE prop_id = %(prop_id)s"
    if lock:
        sql += " FOR UPDATE"
    row = _fetchone(conn, sql, {"prop_id": prop_id})
    if row is None:
        raise ValueError(f"prop_id {prop_id!r} not found")
    return _snapshot_from_record(row)


def _enqueue_parsed_chunk_deletes(
    conn: Connection[Any],
    doc_ids: Sequence[str],
) -> None:
    """Delete every parsed block of the retired documents from the outbox."""

    if not doc_ids:
        return
    blocks = _fetchall(
        conn,
        """
        SELECT block_id, doc_id
        FROM parsed_blocks
        WHERE doc_id = ANY(%(doc_ids)s)
        ORDER BY block_id
        """,
        {"doc_ids": list(doc_ids)},
    )
    for block in blocks:
        conn.execute(
            """
            INSERT INTO milvus_sync_outbox (
                chunk_id, chunk_kind, doc_id, grade_id, op_type
            ) VALUES (
                %(chunk_id)s, 'parsed_chunk', %(doc_id)s, NULL, 'DELETE'
            )
            """,
            {"chunk_id": block["block_id"], "doc_id": block["doc_id"]},
        )


def enqueue_property_card_outbox(
    conn: Connection[Any],
    grade_id: str,
    doc_id: str,
    op_type: str,
) -> int:
    """Append one ``property_card`` outbox event and return its ``seq_id``."""

    if op_type not in {"UPSERT", "DELETE"}:
        raise ValueError(f"unsupported outbox op_type: {op_type!r}")
    cursor = conn.execute(
        """
        INSERT INTO milvus_sync_outbox (
            chunk_id, chunk_kind, doc_id, grade_id, op_type
        ) VALUES (%(chunk_id)s, 'property_card', %(doc_id)s, %(grade_id)s, %(op_type)s)
        RETURNING seq_id
        """,
        {
            "chunk_id": property_card_chunk_id(grade_id, doc_id),
            "doc_id": doc_id,
            "grade_id": grade_id,
            "op_type": op_type,
        },
    )
    return int(cursor.fetchone()[0])


def property_card_chunk_id(grade_id: str, doc_id: str) -> str:
    """Return ``card_{grade_id}_{doc_id}``, shortened only if it exceeds 110."""

    chunk_id = f"card_{grade_id}_{doc_id}"
    if len(chunk_id) <= 110:
        return chunk_id
    digest = hashlib.sha256(chunk_id.encode("utf-8")).hexdigest()
    return f"card_{digest}"


def searchable_value_valid(row: Any) -> bool:
    """Mirror ``chk_mp_searchable_value_valid`` for one value payload."""

    relation = _text(_get(row, "value_relation")) or ""
    lower = _float_or_none(_get(row, "si_lower"))
    upper = _float_or_none(_get(row, "si_upper"))
    lower_inc = bool(_get(row, "si_lower_inclusive", True))
    upper_inc = bool(_get(row, "si_upper_inclusive", True))
    approximate = bool(_get(row, "is_approximate", False))
    enum_value = _get(row, "enum_value_std")
    if relation == "enum":
        return enum_value is not None and lower is None and upper is None
    if relation == "exact":
        return (
            lower is not None
            and upper == lower
            and lower_inc
            and upper_inc
        )
    if relation == "range_closed":
        return lower is not None and upper is not None and lower_inc and upper_inc
    if relation == "plus_minus":
        return (
            lower is not None
            and upper is not None
            and lower <= upper
            and lower_inc
            and upper_inc
        )
    if relation == "gt":
        return lower is not None and not lower_inc and upper is None
    if relation == "gte":
        return lower is not None and lower_inc and upper is None
    if relation == "lt":
        return lower is None and upper is not None and not upper_inc
    if relation == "lte":
        return lower is None and upper is not None and upper_inc
    if relation == "approx":
        return lower is not None and upper == lower and approximate
    return False


def row_can_be_approved(row: Any) -> bool:
    """True when the row may enter ``approved (expert_verified)``."""

    role = _text(_get(row, "value_role")) or ""
    relation = _text(_get(row, "value_relation")) or ""
    if role == "unspecified" or role not in {
        "typical",
        "nominal",
        "min",
        "max",
    }:
        return False
    if relation in _UNSUPPORTED_RELATIONS:
        return False
    return searchable_value_valid(row)


@contextmanager
def _atomic(conn: Connection[Any]) -> Iterator[None]:
    """Savepoint around one public write. The caller still owns the commit."""

    name = f"pkb_{next(_SAVEPOINTS)}"
    conn.execute(f"SAVEPOINT {name}")
    try:
        yield
    except BaseException:
        conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
        conn.execute(f"RELEASE SAVEPOINT {name}")
        raise
    else:
        conn.execute(f"RELEASE SAVEPOINT {name}")


def _recheck_partition(
    conn: Connection[Any],
    grade_id: str,
    property_name: str,
) -> tuple[list[str], list[str], list[str], set[tuple[str, str]]]:
    rows = _lock_latest(conn, grade_id, property_name)
    groups: dict[str, list[PropertyRowSnapshot]] = defaultdict(list)
    for row in rows:
        if row.review_status == "conflict" and row.conflict_group_id:
            groups[row.conflict_group_id].append(row)
    rechecked: list[str] = []
    restored: list[str] = []
    demoted: list[str] = []
    touched: set[tuple[str, str]] = set()
    for members in groups.values():
        if len(members) != 1:
            continue
        survivor = members[0]
        rechecked.append(survivor.prop_id)
        decision = _singleton_decision(survivor, rows)
        if decision == "pending_expert":
            _update_review(
                conn,
                [survivor.prop_id],
                review_status="pending_review",
                conflict_group_id=None,
                trust_level="model_extracted",
            )
            refreshed = replace(
                survivor,
                review_status="pending_review",
                conflict_group_id=None,
                trust_level="model_extracted",
            )
            _open_review(
                conn,
                refreshed,
                "conflict_with_expert_verified",
                is_safe=False,
            )
            demoted.append(survivor.prop_id)
        elif decision == "restore":
            _update_review(
                conn,
                [survivor.prop_id],
                review_status="auto_approved",
                conflict_group_id=None,
                trust_level="model_extracted",
            )
            _resolve_open(
                conn,
                survivor.prop_id,
                note="singleton_recheck_restored",
                status="resolved",
            )
            restored.append(survivor.prop_id)
        else:
            _update_review(
                conn,
                [survivor.prop_id],
                review_status="pending_review",
                conflict_group_id=None,
                trust_level="model_extracted",
            )
            refreshed = replace(
                survivor,
                review_status="pending_review",
                conflict_group_id=None,
                trust_level="model_extracted",
            )
            _open_review(
                conn,
                refreshed,
                "singleton_recheck_not_admissible",
                is_safe=False,
            )
            demoted.append(survivor.prop_id)
        touched.add((survivor.grade_id, survivor.doc_id))
    return rechecked, restored, demoted, touched


def _singleton_decision(
    survivor: PropertyRowSnapshot,
    partition_rows: Sequence[PropertyRowSnapshot],
) -> str:
    """Return ``pending_expert``, ``restore``, or ``pending_hold``."""

    peers = [
        row
        for row in partition_rows
        if row.prop_id != survivor.prop_id and row.review_status not in _INACTIVE_STATUSES
    ]
    for peer in peers:
        if not same_conflict_key(survivor, peer):
            continue
        if peer.review_status != "approved" or peer.trust_level != "expert_verified":
            continue
        if values_conflict(survivor, peer):
            return "pending_expert"
    if _can_restore_model_row(survivor):
        return "restore"
    return "pending_hold"


def _can_restore_model_row(row: PropertyRowSnapshot) -> bool:
    return (
        row.trust_level == "model_extracted"
        and row.value_role != "unspecified"
        and row.value_relation not in _UNSUPPORTED_RELATIONS
        and row.verifier_passed()
        and searchable_value_valid(row)
        and row.is_latest_revision
    )


def _secondary_scan(
    conn: Connection[Any],
    grade_id: str,
    property_name: str,
) -> tuple[list[str], list[tuple[str, tuple[str, ...]]], set[tuple[str, str]]]:
    """Demote expert clashes, then close conflicts against active model rows.

    The pool includes both ``auto_approved`` and ``conflict`` rows. A restored
    ``100 MPa`` row must join an existing ``{200, 50}`` conflict group instead
    of staying searchable beside it. A component that is already one conflict
    group is left unchanged.
    """

    rows = _lock_latest(conn, grade_id, property_name)
    experts = [
        row
        for row in rows
        if row.review_status == "approved" and row.trust_level == "expert_verified"
    ]
    demoted: list[str] = []
    touched: set[tuple[str, str]] = set()
    for model in rows:
        if model.review_status != "auto_approved" or model.trust_level != "model_extracted":
            continue
        if not any(
            same_conflict_key(model, expert) and values_conflict(model, expert)
            for expert in experts
        ):
            continue
        _update_review(
            conn,
            [model.prop_id],
            review_status="pending_review",
            conflict_group_id=None,
            trust_level="model_extracted",
        )
        _open_review(
            conn,
            replace(model, review_status="pending_review", conflict_group_id=None),
            "conflict_with_expert_verified",
            is_safe=False,
        )
        demoted.append(model.prop_id)
        touched.add((model.grade_id, model.doc_id))

    fresh = _lock_latest(conn, grade_id, property_name)
    pool = [
        row
        for row in fresh
        if row.trust_level == "model_extracted"
        and row.review_status in _MODEL_CONFLICT_STATUSES
    ]
    groups: list[tuple[str, tuple[str, ...]]] = []
    for component in _conflict_components(pool):
        if len(component) < 2:
            continue
        if _stable_conflict_component(component):
            continue
        group_id = _new_group_id()
        prop_ids = tuple(row.prop_id for row in component)
        _update_review(
            conn,
            prop_ids,
            review_status="conflict",
            conflict_group_id=group_id,
            trust_level="model_extracted",
        )
        for row in component:
            group_changed = row.conflict_group_id != group_id
            newly_conflicted = row.review_status != "conflict"
            if newly_conflicted or group_changed:
                _open_review(
                    conn,
                    replace(row, review_status="conflict", conflict_group_id=group_id),
                    "secondary_scan_conflict",
                    is_safe=False,
                    payload={"conflict_group_id": group_id},
                )
            touched.add((row.grade_id, row.doc_id))
        groups.append((group_id, prop_ids))
    return demoted, groups, touched


def _stable_conflict_component(component: Sequence[PropertyRowSnapshot]) -> bool:
    """True when every member is already in the same non-null conflict group."""

    group_ids = {row.conflict_group_id for row in component}
    if len(group_ids) != 1 or None in group_ids:
        return False
    return all(row.review_status == "conflict" for row in component)


def _conflict_components(
    rows: Sequence[PropertyRowSnapshot],
) -> list[list[PropertyRowSnapshot]]:
    parent = list(range(len(rows)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left: int, right: int) -> None:
        root_left = find(left)
        root_right = find(right)
        if root_left != root_right:
            parent[root_right] = root_left

    for left in range(len(rows)):
        for right in range(left + 1, len(rows)):
            if same_conflict_key(rows[left], rows[right]) and values_conflict(
                rows[left], rows[right]
            ):
                union(left, right)
    grouped: dict[int, list[PropertyRowSnapshot]] = defaultdict(list)
    for index, row in enumerate(rows):
        grouped[find(index)].append(row)
    return list(grouped.values())


def _matching_conflicts(
    candidate: PropertyRowSnapshot,
    active: Sequence[PropertyRowSnapshot],
    *,
    statuses: frozenset[str],
    trust_levels: frozenset[str],
) -> list[PropertyRowSnapshot]:
    hits: list[PropertyRowSnapshot] = []
    for row in active:
        if row.prop_id == candidate.prop_id:
            continue
        if row.review_status not in statuses or row.trust_level not in trust_levels:
            continue
        if row.review_status in _INACTIVE_STATUSES:
            continue
        if same_conflict_key(candidate, row) and values_conflict(candidate, row):
            hits.append(row)
    return hits


def _with_group_members(
    hits: Sequence[PropertyRowSnapshot],
    active: Sequence[PropertyRowSnapshot],
) -> list[PropertyRowSnapshot]:
    group_ids = {row.conflict_group_id for row in hits if row.conflict_group_id}
    hit_ids = {row.prop_id for row in hits}
    chosen: dict[str, PropertyRowSnapshot] = {}
    for row in list(hits) + list(active):
        in_group = bool(row.conflict_group_id and row.conflict_group_id in group_ids)
        if row.prop_id in hit_ids or (
            in_group
            and row.review_status == "conflict"
            and row.trust_level == "model_extracted"
        ):
            chosen[row.prop_id] = row
    return [chosen[key] for key in sorted(chosen)]


def _choose_group_id(existing: Sequence[str | None]) -> str:
    present = sorted({group_id for group_id in existing if group_id})
    if not present:
        return _new_group_id()
    return present[0]


def _rotate_inherited_groups(conn: Connection[Any], group_ids: set[str]) -> None:
    """Give surviving multi-member groups a new id so the new doc drops the old one."""

    for group_id in sorted(group_ids):
        rows = _fetchall(
            conn,
            """
            SELECT prop_id
            FROM material_properties
            WHERE conflict_group_id = %(group_id)s
              AND is_latest_revision = TRUE
              AND review_status = 'conflict'
            ORDER BY prop_id
            FOR UPDATE
            """,
            {"group_id": group_id},
        )
        if len(rows) < 2:
            continue
        _update_review(
            conn,
            [row["prop_id"] for row in rows],
            review_status="conflict",
            conflict_group_id=_new_group_id(),
            trust_level="model_extracted",
        )


def _new_group_id() -> str:
    return "cg-" + uuid.uuid4().hex


def _new_prop_id() -> str:
    return "mp-" + uuid.uuid4().hex


def _auto_candidate(draft: Any, snapshot: PropertyRowSnapshot) -> bool:
    if _get(draft, "review_status") != "auto_approved":
        return False
    trust = _get(draft, "trust_level") or "model_extracted"
    if trust != "model_extracted":
        return False
    if is_double_null_numeric(snapshot):
        return False
    if snapshot.value_role == "unspecified":
        return False
    if snapshot.value_relation in _UNSUPPORTED_RELATIONS:
        return False
    return searchable_value_valid(snapshot)


def _draft_reason(draft: Any, snapshot: PropertyRowSnapshot) -> str:
    reasons = _reason_list(_get(draft, "reason_codes"))
    report = _get(draft, "verifier_report_json")
    if not reasons and isinstance(report, dict):
        reasons = _reason_list(report.get("reason_codes"))
    if reasons:
        return reasons[0]
    if snapshot.value_relation in _UNSUPPORTED_RELATIONS:
        return snapshot.value_relation
    if is_double_null_numeric(snapshot):
        return "empty_interval"
    if snapshot.value_role == "unspecified":
        return "value_role_unspecified"
    return "verifier_failed"


def _reason_list(value: Any) -> list[str]:
    if not value:
        return []
    return [str(item) for item in value if item]


def _as_snapshot(row: Any) -> PropertyRowSnapshot:
    if isinstance(row, PropertyRowSnapshot):
        return row
    if isinstance(row, Mapping) and "prop_id" in row and "block_id" in row:
        return _snapshot_from_record(row)
    raise TypeError("target_row must be a PropertyRowSnapshot or a full property mapping")


def _snapshot_from_draft(draft: Any) -> PropertyRowSnapshot:
    property_name = _text(_get(draft, "property_name_std"))
    doc_id = _text(_get(draft, "doc_id"))
    block_id = _text(_get(draft, "block_id"))
    grade_id = _text(_get(draft, "grade_id"))
    if not property_name or not doc_id or not block_id or not grade_id:
        raise ValueError(
            "verified draft requires doc_id, block_id, grade_id, and property_name_std"
        )
    spec = PROPERTY_VOCABULARY.get(property_name)
    if spec is None:
        raise ValueError(f"unknown property_name_std: {property_name!r}")
    category = _text(_get(draft, "property_category")) or spec.category
    report = _object_or_none(_get(draft, "verifier_report_json"))
    relation = _text(_get(draft, "value_relation")) or "exact"
    role = _text(_get(draft, "value_role")) or "typical"
    state = _text(_get(draft, "condition_state")) or "unspecified"
    if state not in {"dry", "conditioned", "unspecified"}:
        raise ValueError(f"unsupported condition_state: {state!r}")
    page = _get(draft, "evidence_page")
    evidence_page = int(page) if isinstance(page, int) and page >= 1 else None
    markers = _get(draft, "bound_footnote_markers") or ()
    extra = _object(_get(draft, "condition_extra_json"))
    load_kg = _positive_float_or_none(_get(draft, "condition_load_kg"))
    if load_kg is None:
        load_kg = _positive_float_or_none(extra.get("load_kg"))
    direction = _direction_or_none(_get(draft, "condition_direction"))
    if direction is None:
        direction = _direction_or_none(extra.get("direction"))
    if load_kg is not None:
        extra.setdefault("load_kg", load_kg)
    if direction is not None:
        extra.setdefault("direction", direction)
    return PropertyRowSnapshot(
        prop_id=_text(_get(draft, "prop_id")) or _new_prop_id(),
        doc_id=doc_id,
        block_id=block_id,
        grade_id=grade_id,
        property_category=category,
        property_name_std=property_name,
        property_name_raw=_text(_get(draft, "property_name_raw")),
        value_role=role,
        raw_value_str=_text(_get(draft, "raw_value_str")),
        raw_unit=_text(_get(draft, "raw_unit")),
        value_relation=relation,
        si_lower=_float_or_none(_get(draft, "si_lower")),
        si_lower_inclusive=bool(_get(draft, "si_lower_inclusive", True)),
        si_upper=_float_or_none(_get(draft, "si_upper")),
        si_upper_inclusive=bool(_get(draft, "si_upper_inclusive", True)),
        is_approximate=bool(_get(draft, "is_approximate", False)),
        si_unit=_text(_get(draft, "si_unit")),
        enum_value_std=_text(_get(draft, "enum_value_std")),
        test_standard_raw=_text(_get(draft, "test_standard_raw")),
        test_standard_family=_text(_get(draft, "test_standard_family")),
        specimen_code=_text(_get(draft, "specimen_code")),
        condition_state=state,
        condition_temp_c=_float_or_none(_get(draft, "condition_temp_c")),
        condition_humidity_pct=_float_or_none(_get(draft, "condition_humidity_pct")),
        condition_frequency_hz=_float_or_none(_get(draft, "condition_frequency_hz")),
        condition_thickness_mm=_float_or_none(_get(draft, "condition_thickness_mm")),
        condition_load_mpa=_float_or_none(_get(draft, "condition_load_mpa")),
        condition_extra_json=extra,
        source_row_idx=_int_or_none(_get(draft, "source_row_idx")),
        source_col_idx=_int_or_none(_get(draft, "source_col_idx")),
        bound_col_header=_text(_get(draft, "bound_col_header")),
        bound_footnote_markers=tuple(markers),
        condition_provenance_json=_object(_get(draft, "condition_provenance_json")),
        evidence_quote=_text(_get(draft, "evidence_quote")),
        evidence_page=evidence_page,
        evidence_bbox=_json_or_none(_get(draft, "evidence_bbox")),
        trust_level=_text(_get(draft, "trust_level")) or "model_extracted",
        review_status=_text(_get(draft, "review_status")) or "pending_review",
        conflict_group_id=_text(_get(draft, "conflict_group_id")),
        is_latest_revision=bool(_get(draft, "is_latest_revision", True)),
        verifier_report_json=report,
        llm_self_note=_text(_get(draft, "llm_self_note")),
        extraction_meta_json=_object_or_none(_get(draft, "extraction_meta_json")),
        condition_load_kg=load_kg,
        condition_direction=direction,
    )


def _snapshot_from_record(record: Mapping[str, Any]) -> PropertyRowSnapshot:
    markers = record.get("bound_footnote_markers") or ()
    if isinstance(markers, str):
        markers = []
    page = record.get("evidence_page")
    evidence_page = int(page) if page is not None and int(page) >= 1 else None
    extra = _object(record.get("condition_extra_json"))
    load_kg = _positive_float_or_none(record.get("condition_load_kg"))
    if load_kg is None:
        load_kg = _positive_float_or_none(extra.get("load_kg"))
    direction = _direction_or_none(record.get("condition_direction"))
    if direction is None:
        direction = _direction_or_none(extra.get("direction"))
    return PropertyRowSnapshot(
        prop_id=str(record["prop_id"]),
        doc_id=str(record["doc_id"]),
        block_id=str(record["block_id"]),
        grade_id=str(record["grade_id"]),
        property_category=str(record["property_category"]),
        property_name_std=str(record["property_name_std"]),
        property_name_raw=_text(record.get("property_name_raw")),
        value_role=str(record["value_role"]),
        raw_value_str=_text(record.get("raw_value_str")),
        raw_unit=_text(record.get("raw_unit")),
        value_relation=str(record["value_relation"]),
        si_lower=_float_or_none(record.get("si_lower")),
        si_lower_inclusive=bool(record.get("si_lower_inclusive", True)),
        si_upper=_float_or_none(record.get("si_upper")),
        si_upper_inclusive=bool(record.get("si_upper_inclusive", True)),
        is_approximate=bool(record.get("is_approximate", False)),
        si_unit=_text(record.get("si_unit")),
        enum_value_std=_text(record.get("enum_value_std")),
        test_standard_raw=_text(record.get("test_standard_raw")),
        test_standard_family=_text(record.get("test_standard_family")),
        specimen_code=_text(record.get("specimen_code")),
        condition_state=str(record.get("condition_state") or "unspecified"),
        condition_temp_c=_float_or_none(record.get("condition_temp_c")),
        condition_humidity_pct=_float_or_none(record.get("condition_humidity_pct")),
        condition_frequency_hz=_float_or_none(record.get("condition_frequency_hz")),
        condition_thickness_mm=_float_or_none(record.get("condition_thickness_mm")),
        condition_load_mpa=_float_or_none(record.get("condition_load_mpa")),
        condition_extra_json=extra,
        source_row_idx=_int_or_none(record.get("source_row_idx")),
        source_col_idx=_int_or_none(record.get("source_col_idx")),
        bound_col_header=_text(record.get("bound_col_header")),
        bound_footnote_markers=tuple(markers or ()),
        condition_provenance_json=_object(record.get("condition_provenance_json")),
        evidence_quote=_text(record.get("evidence_quote")),
        evidence_page=evidence_page,
        evidence_bbox=_json_or_none(record.get("evidence_bbox")),
        trust_level=str(record["trust_level"]),
        review_status=str(record["review_status"]),
        conflict_group_id=_text(record.get("conflict_group_id")),
        is_latest_revision=bool(record.get("is_latest_revision", True)),
        verifier_report_json=_object_or_none(record.get("verifier_report_json")),
        llm_self_note=_text(record.get("llm_self_note")),
        extraction_meta_json=_object_or_none(record.get("extraction_meta_json")),
        condition_load_kg=load_kg,
        condition_direction=direction,
    )


def _row_first_col(row: Any) -> str | None:
    if row is None:
        return None
    if isinstance(row, Mapping):
        for val in row.values():
            return str(val) if val is not None else None
        return None
    if isinstance(row, (tuple, list)) and row:
        return str(row[0]) if row[0] is not None else None
    return str(row)


def _optional_009_columns(conn: Any) -> tuple[str, ...]:
    """Detect whether sql/009 columns exist on ``material_properties`` (dual-DB safe).

    Uses ``tuple_row`` and a savepoint (via ``conn.transaction()``) when probing
    psycopg connections so ``dict_row`` default connections never raise
    ``KeyError: 0`` and probe errors never abort an outer transaction.
    Caches results per ``(connection, current_schema)``.
    """

    if not isinstance(conn, Connection):
        return ()

    def _probe() -> tuple[str, ...]:
        with conn.cursor(row_factory=tuple_row) as cursor:
            cursor.execute("SELECT current_schema()")
            schema_name = _row_first_col(cursor.fetchone()) or "public"
            per_conn = _CONN_009_COLUMNS_CACHE.get(conn)
            if per_conn is not None and schema_name in per_conn:
                return per_conn[schema_name]
            cursor.execute(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = %s "
                "AND table_name = 'material_properties' "
                "AND column_name = ANY(%s)",
                (schema_name, list(_OPTIONAL_009_COLUMNS)),
            )
            present = {
                name
                for row in cursor.fetchall()
                if (name := _row_first_col(row)) is not None
            }
            resolved = tuple(c for c in _OPTIONAL_009_COLUMNS if c in present)
            if per_conn is None:
                per_conn = {}
                _CONN_009_COLUMNS_CACHE[conn] = per_conn
            per_conn[schema_name] = resolved
            return resolved

    try:
        tx_fn = getattr(conn, "transaction", None)
        autocommit = bool(getattr(conn, "autocommit", False))
        if callable(tx_fn) and not autocommit:
            with tx_fn():
                return _probe()
        return _probe()
    except Exception as exc:  # noqa: BLE001 - fall back to v1 column set safely
        logger.warning(
            "Failed to probe sql/009 columns on material_properties; "
            "falling back to v1 column set: %s",
            exc,
        )
        return ()


def _insert_property(conn: Connection[Any], row: PropertyRowSnapshot) -> None:
    if (
        row.si_lower is not None
        and row.si_upper is not None
        and row.si_lower > row.si_upper
    ):
        raise ValueError(
            f"reversed SI interval on {row.prop_id}: {row.si_lower} > {row.si_upper}"
        )
    extra_cols = _optional_009_columns(conn)
    all_cols = _INSERT_COLUMNS + extra_cols
    params = _insert_params(row)
    if "condition_load_kg" in extra_cols:
        params["condition_load_kg"] = row.condition_load_kg
    if "condition_direction" in extra_cols:
        params["condition_direction"] = row.condition_direction
    columns = ", ".join(all_cols)
    placeholders = ", ".join(f"%({column})s" for column in all_cols)
    conn.execute(
        f"INSERT INTO material_properties ({columns}) VALUES ({placeholders})",
        params,
    )


def _insert_params(row: PropertyRowSnapshot) -> dict[str, Any]:
    return {
        "prop_id": row.prop_id,
        "doc_id": row.doc_id,
        "block_id": row.block_id,
        "grade_id": row.grade_id,
        "property_category": row.property_category,
        "property_name_std": row.property_name_std,
        "property_name_raw": row.property_name_raw,
        "value_role": row.value_role,
        "raw_value_str": row.raw_value_str,
        "raw_unit": row.raw_unit,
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
        "condition_humidity_pct": row.condition_humidity_pct,
        "condition_frequency_hz": row.condition_frequency_hz,
        "condition_thickness_mm": row.condition_thickness_mm,
        "condition_load_mpa": row.condition_load_mpa,
        "condition_extra_json": Jsonb(row.condition_extra_json),
        "source_row_idx": row.source_row_idx,
        "source_col_idx": row.source_col_idx,
        "bound_col_header": row.bound_col_header,
        "bound_footnote_markers": Jsonb(list(row.bound_footnote_markers)),
        "condition_provenance_json": Jsonb(dict(row.condition_provenance_json))
        if row.condition_provenance_json
        else Jsonb({}),
        "evidence_quote": row.evidence_quote,
        "evidence_page": row.evidence_page,
        "evidence_bbox": Jsonb(row.evidence_bbox)
        if row.evidence_bbox is not None
        else None,
        "trust_level": row.trust_level,
        "review_status": row.review_status,
        "conflict_group_id": row.conflict_group_id,
        "is_latest_revision": row.is_latest_revision,
        "verifier_report_json": Jsonb(row.verifier_report_json)
        if row.verifier_report_json is not None
        else None,
        "llm_self_note": row.llm_self_note,
        "extraction_meta_json": Jsonb(row.extraction_meta_json)
        if row.extraction_meta_json is not None
        else None,
    }


def _require_check(row: PropertyRowSnapshot) -> None:
    """Refuse a write that ``chk_mp_state_trust_matrix`` or the value CHECK would reject."""

    status = row.review_status
    trust = row.trust_level
    group_id = row.conflict_group_id
    searchable = searchable_value_valid(row)
    legal = False
    if status == "auto_approved":
        legal = (
            trust in {"model_extracted", "raw_fact"}
            and group_id is None
            and row.value_role != "unspecified"
            and row.value_relation not in _UNSUPPORTED_RELATIONS
            and searchable
        )
    elif status == "approved":
        legal = (
            trust == "expert_verified"
            and group_id is None
            and row.value_role != "unspecified"
            and row.value_relation not in _UNSUPPORTED_RELATIONS
            and searchable
        )
    elif status == "pending_review":
        legal = trust == "model_extracted"
    elif status == "conflict":
        legal = trust == "model_extracted" and group_id is not None
    elif status == "rejected":
        legal = trust in {"model_extracted", "expert_verified", "raw_fact"}
    elif status == "superseded":
        legal = group_id is None
    if not legal:
        raise ValueError(
            "refusing write that would violate material_properties CHECKs: "
            f"status={status} trust={trust} group={group_id} "
            f"role={row.value_role} relation={row.value_relation}"
        )


def _update_review(
    conn: Connection[Any],
    prop_ids: Sequence[str],
    *,
    review_status: str,
    conflict_group_id: str | None,
    trust_level: str | None = None,
    is_latest_revision: bool | None = None,
) -> None:
    ids = list(prop_ids)
    if not ids:
        return
    conn.execute(
        """
        UPDATE material_properties
        SET review_status = %(review_status)s,
            conflict_group_id = %(conflict_group_id)s,
            trust_level = COALESCE(%(trust_level)s, trust_level),
            is_latest_revision = COALESCE(%(is_latest_revision)s, is_latest_revision),
            updated_at = NOW()
        WHERE prop_id = ANY(%(prop_ids)s)
        """,
        {
            "review_status": review_status,
            "conflict_group_id": conflict_group_id,
            "trust_level": trust_level,
            "is_latest_revision": is_latest_revision,
            "prop_ids": ids,
        },
    )


def _open_review(
    conn: Connection[Any],
    row: PropertyRowSnapshot,
    reason_code: str,
    *,
    is_safe: bool,
    payload: dict[str, Any] | None = None,
    note: str | None = None,
) -> None:
    current = _fetchone(
        conn,
        """
        SELECT review_id, reason_code
        FROM review_queue
        WHERE prop_id = %(prop_id)s AND status = 'open'
        ORDER BY review_id DESC
        LIMIT 1
        """,
        {"prop_id": row.prop_id},
    )
    if current is not None and current["reason_code"] == reason_code:
        return
    if current is not None:
        _resolve_open(conn, row.prop_id, note=note or reason_code, status="resolved")
    body = {"prop_id": row.prop_id, "reason_code": reason_code}
    if payload:
        body.update(payload)
    conn.execute(
        """
        INSERT INTO review_queue (
            prop_id, block_id, doc_id, reason_code, is_safe_deferral,
            status, reviewer_note, payload_json
        ) VALUES (
            %(prop_id)s, %(block_id)s, %(doc_id)s, %(reason_code)s, %(is_safe)s,
            'open', %(note)s, %(payload)s
        )
        """,
        {
            "prop_id": row.prop_id,
            "block_id": row.block_id,
            "doc_id": row.doc_id,
            "reason_code": reason_code,
            "is_safe": is_safe,
            "note": note,
            "payload": Jsonb(body),
        },
    )


def _resolve_open(
    conn: Connection[Any],
    prop_id: str,
    *,
    note: str | None,
    status: str,
) -> None:
    conn.execute(
        """
        UPDATE review_queue
        SET status = %(status)s,
            reviewer_note = COALESCE(%(note)s, reviewer_note),
            resolved_at = NOW()
        WHERE prop_id = %(prop_id)s AND status = 'open'
        """,
        {"prop_id": prop_id, "note": note, "status": status},
    )


def _lock_latest(
    conn: Connection[Any],
    grade_id: str,
    property_name: str,
) -> list[PropertyRowSnapshot]:
    rows = _fetchall(
        conn,
        """
        SELECT *
        FROM material_properties
        WHERE grade_id = %(grade_id)s
          AND property_name_std = %(property_name)s
          AND is_latest_revision = TRUE
        ORDER BY prop_id
        FOR UPDATE
        """,
        {"grade_id": grade_id, "property_name": property_name},
    )
    return [_snapshot_from_record(row) for row in rows]


def _lock_experts(
    conn: Connection[Any],
    grade_id: str,
    property_name: str,
) -> list[PropertyRowSnapshot]:
    rows = _fetchall(
        conn,
        """
        SELECT *
        FROM material_properties
        WHERE grade_id = %(grade_id)s
          AND property_name_std = %(property_name)s
          AND is_latest_revision = TRUE
          AND review_status = 'approved'
          AND trust_level = 'expert_verified'
        ORDER BY prop_id
        FOR UPDATE
        """,
        {"grade_id": grade_id, "property_name": property_name},
    )
    return [_snapshot_from_record(row) for row in rows]


def _require_active_experts(conn: Connection[Any], prop_ids: Sequence[str]) -> None:
    if not prop_ids:
        return
    rows = _fetchall(
        conn,
        """
        SELECT prop_id, review_status, trust_level, is_latest_revision
        FROM material_properties
        WHERE prop_id = ANY(%(prop_ids)s)
        ORDER BY prop_id
        FOR UPDATE
        """,
        {"prop_ids": list(prop_ids)},
    )
    found = {row["prop_id"]: row for row in rows}
    missing = [prop_id for prop_id in prop_ids if prop_id not in found]
    if missing:
        raise ValueError(
            "supersede_existing ids not found: " + ", ".join(missing)
        )
    bad: list[str] = []
    for prop_id in prop_ids:
        row = found[prop_id]
        active = (
            row["review_status"] == "approved"
            and row["trust_level"] == "expert_verified"
            and bool(row["is_latest_revision"])
        )
        if not active:
            bad.append(
                f"{prop_id} (status={row['review_status']}, "
                f"trust={row['trust_level']}, latest={row['is_latest_revision']})"
            )
    if bad:
        raise ValueError(
            "supersede_existing ids must be active approved expert_verified rows; "
            + "; ".join(bad)
        )


def _lock_document(conn: Connection[Any], doc_id: str) -> dict[str, Any] | None:
    return _fetchone(
        conn,
        """
        SELECT doc_id, revision_group_key, is_latest_revision
        FROM raw_documents
        WHERE doc_id = %(doc_id)s
        FOR UPDATE
        """,
        {"doc_id": doc_id},
    )


def _lock_old_documents(
    conn: Connection[Any],
    revision_group_key: str,
    new_doc_id: str,
) -> list[dict[str, Any]]:
    return _fetchall(
        conn,
        """
        SELECT doc_id
        FROM raw_documents
        WHERE revision_group_key = %(group_key)s
          AND doc_id <> %(new_doc_id)s
        ORDER BY doc_id
        FOR UPDATE
        """,
        {"group_key": revision_group_key, "new_doc_id": new_doc_id},
    )


def _lock_properties_for_docs(
    conn: Connection[Any],
    doc_ids: Sequence[str],
) -> list[dict[str, Any]]:
    if not doc_ids:
        return []
    return _fetchall(
        conn,
        """
        SELECT prop_id, doc_id, grade_id, property_name_std, conflict_group_id,
               review_status, is_latest_revision
        FROM material_properties
        WHERE doc_id = ANY(%(doc_ids)s)
        ORDER BY prop_id
        FOR UPDATE
        """,
        {"doc_ids": list(doc_ids)},
    )


def _latest_card_pairs(
    conn: Connection[Any],
    partitions: set[tuple[str, str]],
) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for grade_id, property_name in partitions:
        rows = _fetchall(
            conn,
            """
            SELECT DISTINCT mp.grade_id, mp.doc_id
            FROM material_properties mp
            JOIN raw_documents rd ON rd.doc_id = mp.doc_id
            WHERE mp.grade_id = %(grade_id)s
              AND mp.property_name_std = %(property_name)s
              AND mp.is_latest_revision = TRUE
              AND rd.is_latest_revision = TRUE
            """,
            {"grade_id": grade_id, "property_name": property_name},
        )
        for row in rows:
            pairs.add((row["grade_id"], row["doc_id"]))
    return pairs


def _partition_set(
    partitions: set[tuple[str, str]] | Sequence[tuple[str, str]],
) -> set[tuple[str, str]]:
    return {(str(grade_id), str(property_name)) for grade_id, property_name in partitions}


def _condition_of(row: Any) -> TestCondition:
    if isinstance(row, PropertyRowSnapshot):
        return row.test_condition()
    state = _text(_get(row, "condition_state")) or "unspecified"
    extra = _object(_get(row, "condition_extra_json"))
    load_kg = _positive_float_or_none(_get(row, "condition_load_kg"))
    if load_kg is None:
        load_kg = _positive_float_or_none(extra.get("load_kg"))
    direction = _direction_or_none(_get(row, "condition_direction"))
    if direction is None:
        direction = _direction_or_none(extra.get("direction"))
    return TestCondition(
        condition_state=state,  # type: ignore[arg-type]
        condition_temp_c=_float_or_none(_get(row, "condition_temp_c")),
        condition_humidity_pct=_float_or_none(_get(row, "condition_humidity_pct")),
        condition_thickness_mm=_float_or_none(_get(row, "condition_thickness_mm")),
        condition_load_mpa=_float_or_none(_get(row, "condition_load_mpa")),
        condition_load_kg=load_kg,
        condition_frequency_hz=_float_or_none(_get(row, "condition_frequency_hz")),
        condition_direction=direction,
        specimen_code=_text(_get(row, "specimen_code")),
        test_standard_family=_text(_get(row, "test_standard_family")),
    )


def _interval_of(row: Any) -> NormalizedInterval:
    lower_inc = _get(row, "si_lower_inclusive", True)
    upper_inc = _get(row, "si_upper_inclusive", True)
    return NormalizedInterval(
        lower=_float_or_none(_get(row, "si_lower")),
        lower_inc=True if lower_inc is None else bool(lower_inc),
        upper=_float_or_none(_get(row, "si_upper")),
        upper_inc=True if upper_inc is None else bool(upper_inc),
        is_approximate=bool(_get(row, "is_approximate", False)),
        value_relation=_text(_get(row, "value_relation")),
    )


def _execute(conn: Connection[Any], sql: str, params: Mapping[str, Any]) -> None:
    conn.execute(sql, params)


def _fetchone(
    conn: Connection[Any],
    sql: str,
    params: Mapping[str, Any],
) -> dict[str, Any] | None:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
    return dict(row) if row is not None else None


def _fetchall(
    conn: Connection[Any],
    sql: str,
    params: Mapping[str, Any],
) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, params)
        return [dict(row) for row in cursor.fetchall()]


def _get(row: Any, name: str, default: Any = None) -> Any:
    if isinstance(row, Mapping):
        return row.get(name, default)
    return getattr(row, name, default)


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if text != "" else None


def _float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    return float(value)


def _positive_float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if num > 0 else None


def _direction_or_none(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().upper()
    return text if text in _VALID_DIRECTIONS else None


def _int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    return int(value)


def _object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    return {}


def _object_or_none(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return dict(value)
    return None


def _json_or_none(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, list):
        return list(value)
    return None


def _dedupe_text(values: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return tuple(ordered)
