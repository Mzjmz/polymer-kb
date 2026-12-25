"""Real PostgreSQL checks for conflict closure, expert guards, and review CLI."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from polymer_kb.db.connection import connect
from polymer_kb.db.migrate import apply_migrations
from polymer_kb.domain.intervals import (
    InvalidIntervalError,
    NormalizedInterval,
    intervals_intersect,
)
from polymer_kb.domain.properties import UnsupportedUnitError, normalize_property_value
from polymer_kb.ingestion.conflicts import (
    ExpertConflictBlockedError,
    is_double_null_numeric,
    persist_verified_properties,
    same_conflict_key,
    supersede_document_revision,
    values_conflict,
)
from polymer_kb.ingestion.review_cli import (
    approve_property,
    edit_approve_property,
    main,
    reject_property,
)
from polymer_kb.ingestion.verifier import VerifiedPropertyDraft
from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate
from polymer_kb.query.pg_gate import execute_pg_gate
from tests._pg_test_target import non_frozen_test_database_url

PREFIX = "s203-%"
ROOT = Path(__file__).resolve().parents[1]


def test_conflict_predicates_skip_empty_intervals_and_use_the_ten_percent_rule() -> None:
    left = _ns(si_lower=180, si_upper=180)
    near = _ns(si_lower=190, si_upper=190)
    edge = _ns(si_lower=200, si_upper=200)
    far = _ns(si_lower=210, si_upper=210)
    assert values_conflict(left, near) is False
    assert values_conflict(left, edge) is False
    assert values_conflict(left, far) is True

    opened = _ns(
        value_relation="gt",
        si_lower=220,
        si_upper=None,
        si_lower_inclusive=False,
        si_upper_inclusive=False,
    )
    assert values_conflict(opened, _ns(si_lower=100, si_upper=100)) is True
    assert values_conflict(opened, _ns(si_lower=250, si_upper=250)) is False

    empty = _ns(
        value_relation="plus_minus_unsupported",
        si_lower=None,
        si_upper=None,
    )
    assert is_double_null_numeric(empty) is True
    assert values_conflict(empty, left) is False
    with pytest.raises(InvalidIntervalError):
        intervals_intersect(
            NormalizedInterval(None, False, None, False),
            NormalizedInterval(180, True, 180, True),
            1e-4,
        )

    v0 = _ns(
        property_name_std="ul94_rating",
        value_relation="enum",
        si_lower=None,
        si_upper=None,
        enum_value_std="V-0",
    )
    v1 = _ns(
        property_name_std="ul94_rating",
        value_relation="enum",
        si_lower=None,
        si_upper=None,
        enum_value_std="V-1",
    )
    assert is_double_null_numeric(v0) is False
    assert values_conflict(v0, v1) is True
    assert values_conflict(v0, v0) is False

    assert same_conflict_key(left, _ns(value_role="nominal")) is True
    assert same_conflict_key(left, _ns(value_role="min")) is False
    assert same_conflict_key(left, _ns(value_role="unspecified")) is False
    assert same_conflict_key(left, _ns(specimen_code="1B")) is False
    assert same_conflict_key(left, _ns(specimen_code="1A")) is True


def test_review_cli_help_does_not_warn_about_a_double_import() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "polymer_kb.ingestion.review_cli", "--help"],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        env=env,
    )
    assert proc.returncode == 0
    assert "found in sys.modules" not in proc.stderr
    assert "edit-approve" in proc.stdout


def test_unit_rejections_and_specimen_codes_do_not_conflict(db: str) -> None:
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("notched_impact_kj_m2", "12", "J/m")
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("notched_impact_j_m", "8", "kJ/m²")
    with pytest.raises(UnsupportedUnitError):
        normalize_property_value("cte", "70", "1/K")

    with connect(db) as conn:
        grade_id, doc_id, block_id = _parents(conn, "units")
        rejected = [
            _pending_draft(
                doc_id,
                block_id,
                grade_id,
                property_name_std="notched_impact_kj_m2",
                raw_value_str="12",
                raw_unit="J/m",
                reason="unsupported_unit",
            ),
            _pending_draft(
                doc_id,
                block_id,
                grade_id,
                property_name_std="notched_impact_j_m",
                raw_value_str="8",
                raw_unit="kJ/m²",
                reason="unsupported_unit",
            ),
            _pending_draft(
                doc_id,
                block_id,
                grade_id,
                property_name_std="cte",
                property_category="Thermal",
                raw_value_str="70",
                raw_unit="1/K",
                reason="cte_scale_missing",
            ),
        ]
        persist_verified_properties(conn, rejected)
        stored = _props(conn, grade_id)
        assert {row["review_status"] for row in stored} == {"pending_review"}
        reasons = {row["reason_code"] for row in _queue_rows(conn, doc_id)}
        assert reasons == {"unsupported_unit", "cte_scale_missing"}

        same, other = _parents_on(conn, grade_id, doc_id, "spec")
        persist_verified_properties(
            conn,
            [
                _exact(doc_id, block_id, grade_id, 180, specimen_code="1A"),
                _exact(
                    doc_id,
                    other,
                    grade_id,
                    250,
                    specimen_code="1B",
                    test_standard_raw="ISO 527-2/1B",
                ),
                _exact(doc_id, same, grade_id, 250, specimen_code="1A"),
            ],
        )
        rows = _props(conn, grade_id)
        specimen_b = _match(rows, specimen_code="1B", si_lower=250)
        assert specimen_b["review_status"] == "auto_approved"
        assert specimen_b["conflict_group_id"] is None
        specimen_a = [row for row in rows if row["specimen_code"] == "1A"]
        assert len(specimen_a) == 2
        assert {row["review_status"] for row in specimen_a} == {"conflict"}
        assert specimen_a[0]["conflict_group_id"] == specimen_a[1]["conflict_group_id"]
        assert specimen_a[0]["conflict_group_id"]


def test_conflict_scan_skips_double_null_intervals(db: str) -> None:
    with connect(db) as conn:
        grade_id, doc_id, block_id = _parents(conn, "nulls")
        _insert_row(
            conn,
            prop_id="s203-p-null-conflict",
            doc_id=doc_id,
            block_id=block_id,
            grade_id=grade_id,
            si=None,
            raw_value="185 ± 5",
            relation="plus_minus_unsupported",
            status="conflict",
            group_id="s203-cg-null",
            report={"passed": False, "reason_codes": ["plus_minus_unsupported"]},
        )
        inserted = persist_verified_properties(
            conn,
            [
                _pending_draft(
                    doc_id,
                    block_id,
                    grade_id,
                    raw_value_str="185 ± 5",
                    raw_unit="MPa",
                    value_relation="plus_minus_unsupported",
                    reason="plus_minus_unsupported",
                ),
                _exact(doc_id, block_id, grade_id, 185),
            ],
        )
        assert [row.review_status for row in inserted] == [
            "pending_review",
            "auto_approved",
        ]
        rows = _props(conn, grade_id)
        assert _match(rows, prop_id="s203-p-null-conflict")["review_status"] == "conflict"
        good = _match(rows, si_lower=185, value_relation="exact")
        assert good["review_status"] == "auto_approved"
        assert good["conflict_group_id"] is None
        deferred = _match(rows, raw_value_str="185 ± 5", review_status="pending_review")
        queue = _queue_rows(conn, doc_id, prop_id=deferred["prop_id"])
        assert queue[0]["reason_code"] == "plus_minus_unsupported"
        assert queue[0]["status"] == "open"


def test_defense_a_keeps_the_expert_row(db: str) -> None:
    with connect(db) as conn:
        grade_id, doc_id, block_id = _parents(conn, "defense-a")
        expert = persist_verified_properties(
            conn, [_exact(doc_id, block_id, grade_id, 180)]
        )[0]
        approve_property(conn, expert.prop_id, reviewer_note="seed expert")
        before = _match(_props(conn, grade_id), prop_id=expert.prop_id)
        incoming = persist_verified_properties(
            conn, [_exact(doc_id, block_id, grade_id, 220)]
        )[0]
        after = _match(_props(conn, grade_id), prop_id=expert.prop_id)
        assert _state(before) == _state(after)
        assert after["review_status"] == "approved"
        assert after["trust_level"] == "expert_verified"
        assert incoming.review_status == "pending_review"
        assert incoming.conflict_group_id is None
        queue = _queue_rows(conn, doc_id, prop_id=incoming.prop_id)
        assert queue[0]["reason_code"] == "conflict_with_expert_verified"
        assert queue[0]["status"] == "open"


def test_singleton_recheck_sees_expert_and_restores_without_one(db: str) -> None:
    with connect(db) as conn:
        grade_id, doc_id, block_id = _parents(conn, "singleton")
        first, second = persist_verified_properties(
            conn,
            [
                _exact(doc_id, block_id, grade_id, 210),
                _exact(doc_id, block_id, grade_id, 120),
            ],
        )
        assert first.review_status == "conflict"
        assert second.conflict_group_id == first.conflict_group_id
        expert = persist_verified_properties(
            conn, [_exact(doc_id, block_id, grade_id, 180)]
        )[0]
        assert expert.conflict_group_id == first.conflict_group_id
        approve_property(conn, expert.prop_id, reviewer_note="promote 180")
        reject_property(conn, second.prop_id, reviewer_note="drop 120")
        rows = _props(conn, grade_id)
        kept = _match(rows, prop_id=first.prop_id)
        dropped = _match(rows, prop_id=second.prop_id)
        expert_row = _match(rows, prop_id=expert.prop_id)
        assert expert_row["review_status"] == "approved"
        assert expert_row["trust_level"] == "expert_verified"
        assert dropped["review_status"] == "rejected"
        assert dropped["conflict_group_id"] is None
        assert kept["review_status"] == "pending_review"
        assert kept["conflict_group_id"] is None
        open_queue = _queue_rows(
            conn, doc_id, prop_id=kept["prop_id"], status="open"
        )
        assert open_queue[0]["reason_code"] == "conflict_with_expert_verified"

        other_grade, other_doc, other_block = _parents(conn, "restore")
        low, high = persist_verified_properties(
            conn,
            [
                _exact(other_doc, other_block, other_grade, 100),
                _exact(other_doc, other_block, other_grade, 250),
            ],
        )
        reject_property(conn, high.prop_id, reviewer_note="drop the partner")
        restored = _match(_props(conn, other_grade), prop_id=low.prop_id)
        removed = _match(_props(conn, other_grade), prop_id=high.prop_id)
        assert removed["review_status"] == "rejected"
        assert restored["review_status"] == "auto_approved"
        assert restored["trust_level"] == "model_extracted"
        assert restored["conflict_group_id"] is None


def test_defense_b_blocks_a_second_expert_until_supersede(db: str) -> None:
    with connect(db) as conn:
        grade_id, doc_id, block_id = _parents(conn, "defense-b")
        expert = persist_verified_properties(
            conn, [_exact(doc_id, block_id, grade_id, 180)]
        )[0]
        approve_property(conn, expert.prop_id, reviewer_note="first expert")
        pending = persist_verified_properties(
            conn, [_exact(doc_id, block_id, grade_id, 220)]
        )[0]
        edited = persist_verified_properties(
            conn, [_exact(doc_id, block_id, grade_id, 240)]
        )[0]
        before = _fingerprint(conn, grade_id)
        with pytest.raises(ExpertConflictBlockedError) as blocked:
            approve_property(conn, pending.prop_id, reviewer_note="no supersede")
        assert blocked.value.code == "EXPERT_CONFLICT_BLOCKED"
        assert expert.prop_id in blocked.value.conflicting_prop_ids
        assert _fingerprint(conn, grade_id) == before

        with pytest.raises(ExpertConflictBlockedError) as edited_block:
            edit_approve_property(
                conn,
                edited.prop_id,
                raw_value_str="400",
                raw_unit="MPa",
                reviewer_note="edited but still contradictory",
            )
        assert edited_block.value.code == "EXPERT_CONFLICT_BLOCKED"
        assert _fingerprint(conn, grade_id) == before
        assert _match(_props(conn, grade_id), prop_id=edited.prop_id)["raw_value_str"] == "240"

        approve_property(
            conn,
            pending.prop_id,
            reviewer_note="replace 180",
            supersede_existing=[expert.prop_id],
        )
        rows = _props(conn, grade_id)
        assert _match(rows, prop_id=expert.prop_id)["review_status"] == "rejected"
        promoted = _match(rows, prop_id=pending.prop_id)
        assert promoted["review_status"] == "approved"
        assert promoted["trust_level"] == "expert_verified"
        assert promoted["si_lower"] == 220
        assert promoted["conflict_group_id"] is None

        edit_approve_property(
            conn,
            edited.prop_id,
            raw_value_str="400",
            raw_unit="MPa",
            reviewer_note="replace 220",
            supersede_existing=[pending.prop_id],
        )
        rows = _props(conn, grade_id)
        assert _match(rows, prop_id=pending.prop_id)["review_status"] == "rejected"
        final = _match(rows, prop_id=edited.prop_id)
        assert final["review_status"] == "approved"
        assert final["trust_level"] == "expert_verified"
        assert final["si_lower"] == 400
        assert final["raw_value_str"] == "400"


def test_secondary_scan_regroups_after_two_rejects(db: str) -> None:
    with connect(db) as conn:
        grade_id, doc_id, block_id = _parents(conn, "scan-reject")
        _seed_group(conn, doc_id, block_id, grade_id, "s203-cg-r1", (100, 260))
        _seed_group(conn, doc_id, block_id, grade_id, "s203-cg-r2", (200, 50))
        reject_property(conn, "s203-p-scan-reject-260", reviewer_note="drop 260")
        reject_property(conn, "s203-p-scan-reject-50", reviewer_note="drop 50")
        rows = {row["prop_id"]: row for row in _props(conn, grade_id)}
        assert rows["s203-p-scan-reject-260"]["review_status"] == "rejected"
        assert rows["s203-p-scan-reject-50"]["review_status"] == "rejected"
        survivor_a = rows["s203-p-scan-reject-100"]
        survivor_b = rows["s203-p-scan-reject-200"]
        assert survivor_a["review_status"] == "conflict"
        assert survivor_b["review_status"] == "conflict"
        assert survivor_a["conflict_group_id"] == survivor_b["conflict_group_id"]
        assert survivor_a["conflict_group_id"] not in {"s203-cg-r1", "s203-cg-r2"}
        for prop_id in (survivor_a["prop_id"], survivor_b["prop_id"]):
            assert _queue_rows(conn, doc_id, prop_id=prop_id)[0]["reason_code"] == (
                "secondary_scan_conflict"
            )


def test_secondary_scan_regroups_when_one_revision_drops_both_groups(db: str) -> None:
    with connect(db) as conn:
        grade_id = _grade(conn, "s203-g-scan-rev", "s203-Grade scan rev")
        old_doc, old_block = _doc_block(conn, "s203-d-scan-old", group="s203-rev-scan")
        new_doc, _new_block = _doc_block(conn, "s203-d-scan-new", group="s203-rev-scan")
        peer_doc, peer_block = _doc_block(conn, "s203-d-scan-peer", group="s203-rev-peer")
        _seed_group(
            conn,
            old_doc,
            old_block,
            grade_id,
            "s203-cg-v1",
            (260,),
            id_prefix="s203-p-scan-old",
        )
        _seed_group(
            conn,
            peer_doc,
            peer_block,
            grade_id,
            "s203-cg-v1",
            (100,),
            id_prefix="s203-p-scan-peer",
        )
        _seed_group(
            conn,
            old_doc,
            old_block,
            grade_id,
            "s203-cg-v2",
            (50,),
            id_prefix="s203-p-scan-old2",
        )
        _seed_group(
            conn,
            peer_doc,
            peer_block,
            grade_id,
            "s203-cg-v2",
            (200,),
            id_prefix="s203-p-scan-peer2",
        )
        supersede_document_revision(conn, "s203-rev-scan", new_doc)
        rows = {row["prop_id"]: row for row in _props(conn, grade_id)}
        assert rows["s203-p-scan-old-260"]["review_status"] == "superseded"
        assert rows["s203-p-scan-old2-50"]["review_status"] == "superseded"
        assert rows["s203-p-scan-old-260"]["conflict_group_id"] is None
        assert rows["s203-p-scan-old-260"]["is_latest_revision"] is False
        left = rows["s203-p-scan-peer-100"]
        right = rows["s203-p-scan-peer2-200"]
        assert left["review_status"] == "conflict"
        assert right["review_status"] == "conflict"
        assert left["conflict_group_id"] == right["conflict_group_id"]
        assert left["conflict_group_id"] not in {"s203-cg-v1", "s203-cg-v2"}
        assert _doc_latest(conn, old_doc) is False
        assert _doc_latest(conn, new_doc) is True
        outbox = _outbox(conn)
        assert ("DELETE", old_doc, "property_card") in {
            (row["op_type"], row["doc_id"], row["chunk_kind"]) for row in outbox
        }
        assert ("UPSERT", peer_doc, "property_card") in {
            (row["op_type"], row["doc_id"], row["chunk_kind"]) for row in outbox
        }
        parsed_deletes = [
            row
            for row in outbox
            if row["op_type"] == "DELETE"
            and row["chunk_kind"] == "parsed_chunk"
            and row["doc_id"] == old_doc
        ]
        assert ("DELETE", old_doc, "parsed_chunk") in {
            (row["op_type"], row["doc_id"], row["chunk_kind"]) for row in outbox
        }
        assert {row["chunk_id"] for row in parsed_deletes} == {old_block}
        assert all(row["grade_id"] is None for row in parsed_deletes)
        assert all(row["status"] == "pending" for row in parsed_deletes)


def test_partial_reject_regroups_the_survivor_with_the_other_conflict_group(
    db: str,
) -> None:
    with connect(db) as conn:
        grade_id, doc_id, block_id = _parents(conn, "partial")
        _seed_group(conn, doc_id, block_id, grade_id, "s203-cg-p1", (100, 260))
        _seed_group(conn, doc_id, block_id, grade_id, "s203-cg-p2", (200, 50))
        reject_property(conn, "s203-p-partial-260", reviewer_note="drop only 260")
        rows = {row["prop_id"]: row for row in _props(conn, grade_id)}
        assert rows["s203-p-partial-260"]["review_status"] == "rejected"
        members = [
            rows["s203-p-partial-100"],
            rows["s203-p-partial-200"],
            rows["s203-p-partial-50"],
        ]
        assert {row["review_status"] for row in members} == {"conflict"}
        group_ids = {row["conflict_group_id"] for row in members}
        assert len(group_ids) == 1
        fresh_group = group_ids.pop()
        assert fresh_group not in {"s203-cg-p1", "s203-cg-p2"}
        assert rows["s203-p-partial-100"]["prop_id"] not in _searchable_ids(conn, grade_id)
        open_queue = _queue_rows(
            conn, doc_id, prop_id="s203-p-partial-100", status="open"
        )
        assert open_queue[0]["reason_code"] == "secondary_scan_conflict"


def test_displaced_auto_peer_enqueues_the_other_documents_card(db: str) -> None:
    with connect(db) as conn:
        grade_id = _grade(conn, "s203-g-displace", "s203-Grade displace")
        doc_a, block_a = _doc_block(conn, "s203-d-displace-a", group="s203-rev-displace-a")
        doc_b, block_b = _doc_block(conn, "s203-d-displace-b", group="s203-rev-displace-b")
        kept = persist_verified_properties(
            conn, [_exact(doc_a, block_a, grade_id, 180)]
        )[0]
        assert kept.review_status == "auto_approved"
        assert _outbox(conn) == []
        incoming = persist_verified_properties(
            conn, [_exact(doc_b, block_b, grade_id, 250)]
        )[0]
        assert incoming.review_status == "conflict"
        stored = _match(_props(conn, grade_id), prop_id=kept.prop_id)
        assert stored["review_status"] == "conflict"
        events = {
            (row["op_type"], row["doc_id"], row["chunk_kind"], row["grade_id"])
            for row in _outbox(conn)
        }
        assert ("UPSERT", doc_a, "property_card", grade_id) in events


def test_superseded_expert_on_another_document_enqueues_both_cards(db: str) -> None:
    with connect(db) as conn:
        grade_id = _grade(conn, "s203-g-xdoc", "s203-Grade xdoc")
        doc_1, block_1 = _doc_block(conn, "s203-d-xdoc-1", group="s203-rev-xdoc-1")
        doc_2, block_2 = _doc_block(conn, "s203-d-xdoc-2", group="s203-rev-xdoc-2")
        expert = persist_verified_properties(
            conn, [_exact(doc_1, block_1, grade_id, 180)]
        )[0]
        approve_property(conn, expert.prop_id, reviewer_note="expert on doc 1")
        pending = persist_verified_properties(
            conn, [_exact(doc_2, block_2, grade_id, 220)]
        )[0]
        assert pending.review_status == "pending_review"
        before = {row["seq_id"] for row in _outbox(conn)}
        approve_property(
            conn,
            pending.prop_id,
            reviewer_note="replace the other document",
            supersede_existing=[expert.prop_id],
        )
        rows = _props(conn, grade_id)
        assert _match(rows, prop_id=expert.prop_id)["review_status"] == "rejected"
        promoted = _match(rows, prop_id=pending.prop_id)
        assert promoted["review_status"] == "approved"
        assert promoted["trust_level"] == "expert_verified"
        cards = {
            (row["op_type"], row["doc_id"], row["chunk_kind"], row["grade_id"])
            for row in _outbox(conn)
            if row["chunk_kind"] == "property_card" and row["seq_id"] not in before
        }
        assert ("UPSERT", doc_1, "property_card", grade_id) in cards
        assert ("UPSERT", doc_2, "property_card", grade_id) in cards


def test_revision_does_not_inherit_old_conflict_groups(db: str) -> None:
    with connect(db) as conn:
        grade_id = _grade(conn, "s203-g-rev", "s203-Grade revision")
        old_doc, old_block = _doc_block(conn, "s203-d-rev-old", group="s203-rev-main")
        new_doc, new_block = _doc_block(conn, "s203-d-rev-new", group="s203-rev-main")
        other_doc, other_block = _doc_block(conn, "s203-d-rev-other", group="s203-rev-other")
        persist_verified_properties(
            conn,
            [
                _exact(old_doc, old_block, grade_id, 250, specimen_code="1B"),
                _exact(other_doc, other_block, grade_id, 100, specimen_code="1B"),
                _exact(old_doc, old_block, grade_id, 250, specimen_code="1A"),
                _exact(other_doc, other_block, grade_id, 300, specimen_code="1A"),
                _exact(new_doc, new_block, grade_id, 100, specimen_code="1A"),
            ],
        )
        before = _props(conn, grade_id)
        old_group = _match(before, doc_id=old_doc, specimen_code="1A")["conflict_group_id"]
        assert old_group
        assert _match(before, doc_id=new_doc, specimen_code="1A")["conflict_group_id"] == (
            old_group
        )
        supersede_document_revision(conn, "s203-rev-main", new_doc)
        rows = _props(conn, grade_id)
        assert _doc_latest(conn, old_doc) is False
        assert _doc_latest(conn, new_doc) is True
        for row in rows:
            if row["doc_id"] == old_doc:
                assert row["review_status"] == "superseded"
                assert row["is_latest_revision"] is False
                assert row["conflict_group_id"] is None
        fresh = _match(rows, doc_id=new_doc, specimen_code="1A")
        partner = _match(rows, doc_id=other_doc, specimen_code="1A", si_lower=300)
        assert fresh["conflict_group_id"] != old_group
        assert fresh["conflict_group_id"] == partner["conflict_group_id"]
        assert fresh["review_status"] == "conflict"
        restored = _match(rows, doc_id=other_doc, specimen_code="1B")
        assert restored["review_status"] == "auto_approved"
        assert restored["conflict_group_id"] is None
        notes = [
            row["reviewer_note"]
            for row in _queue_rows(conn, old_doc)
            if row["status"] == "dismissed"
        ]
        assert f"superseded_by:{new_doc}" in notes
        assert _queue_rows(conn, old_doc, status="open") == []


def test_same_bucket_within_ten_percent_is_fully_listed(db: str) -> None:
    with connect(db) as conn:
        canonical = "s203-Zytel 70G33L"
        grade_id = _grade(conn, "s203-g-bucket", canonical)
        doc_id, block_id = _doc_block(conn, "s203-d-bucket", group="s203-rev-bucket")
        common = {
            "condition_temp_c": 23,
            "condition_humidity_pct": 50,
            "specimen_code": "1A",
            "test_standard_family": "ISO 527",
            "test_standard_raw": "ISO 527-2/1A",
            "condition_state": "dry",
        }
        persist_verified_properties(
            conn,
            [
                _exact(doc_id, block_id, grade_id, 180, **common),
                _exact(doc_id, block_id, grade_id, 190, **common),
            ],
        )
        first = _query_tensile(conn, canonical)
        assert first.abstained is False
        assert first.multi_source_values is True
        assert first.multi_condition_bucket_warning is False
        assert len(first.buckets) == 1
        bucket = first.buckets[0]
        assert bucket.multi_source_values is True
        assert len(bucket.facts) == 2
        assert {fact.si_lower for fact in bucket.facts} == {180, 190}
        echo = bucket.conditions
        assert echo.condition_state == "dry"
        assert echo.condition_temp_c == 23
        assert echo.condition_humidity_pct == 50
        assert echo.specimen_code == "1A"
        assert echo.test_standard_family == "ISO 527"
        assert echo.test_standard_raw == "ISO 527-2/1A"
        assert echo.condition_load_mpa is None
        assert echo.condition_thickness_mm is None
        assert echo.condition_frequency_hz is None
        assert {fact.review_status for fact in first.rows} == {"auto_approved"}

        persist_verified_properties(
            conn,
            [
                _exact(
                    doc_id,
                    block_id,
                    grade_id,
                    185,
                    **{**common, "condition_state": "conditioned"},
                )
            ],
        )
        second = _query_tensile(conn, canonical)
        assert second.multi_source_values is True
        assert second.multi_condition_bucket_warning is True
        assert len(second.buckets) == 2
        assert {bucket.conditions.condition_state for bucket in second.buckets} == {
            "dry",
            "conditioned",
        }
        assert len(second.rows) == 3


def test_review_cli_list_approve_edit_reject_and_outbox(db: str, capsys: Any) -> None:
    grade_id = "s203-g-cli"
    doc_id = "s203-d-cli"
    with connect(db) as conn:
        _grade(conn, grade_id, "s203-Grade cli")
        _doc_block(conn, doc_id, group="s203-rev-cli")
        block_id = "s203-b-cli"
        low, high = persist_verified_properties(
            conn,
            [
                _exact(doc_id, block_id, grade_id, 100),
                _exact(doc_id, block_id, grade_id, 260),
            ],
        )
        conn.commit()

    listed = _cli(db, ["list", "--doc-id", doc_id], capsys)
    assert listed["ok"] is True
    assert {item["reason_code"] for item in listed["items"]} == {"property_value_conflict"}
    assert {item["prop_id"] for item in listed["items"]} == {low.prop_id, high.prop_id}

    rejected = _cli(
        db,
        ["reject", high.prop_id, "--reviewer-note", "drop 260"],
        capsys,
    )
    assert rejected["review_status"] == "rejected"
    with connect(db) as conn:
        restored = _match(_props(conn, grade_id), prop_id=low.prop_id)
    assert restored["review_status"] == "auto_approved"

    approved = _cli(db, ["approve", low.prop_id, "--reviewer-note", "make expert"], capsys)
    assert approved["review_status"] == "approved"
    assert approved["trust_level"] == "expert_verified"

    with connect(db) as conn:
        pending = persist_verified_properties(
            conn, [_exact(doc_id, block_id, grade_id, 220)]
        )[0]
        conn.commit()
        before = _fingerprint(conn, grade_id)
        outbox_before = len(_outbox(conn))

    blocked = _cli(db, ["approve", pending.prop_id, "--json"], capsys, ok_codes=(2,))
    assert blocked["code"] == "EXPERT_CONFLICT_BLOCKED"
    assert low.prop_id in blocked["conflicting_prop_ids"]
    with connect(db) as conn:
        assert _fingerprint(conn, grade_id) == before
        assert len(_outbox(conn)) == outbox_before

    still_blocked = _cli(
        db,
        [
            "edit-approve",
            pending.prop_id,
            "--raw-value-str",
            "300",
            "--raw-unit",
            "MPa",
            "--reviewer-note",
            "still contradictory",
        ],
        capsys,
        ok_codes=(2,),
    )
    assert still_blocked["code"] == "EXPERT_CONFLICT_BLOCKED"
    with connect(db) as conn:
        assert _match(_props(conn, grade_id), prop_id=pending.prop_id)["raw_value_str"] == "220"

    replaced = _cli(
        db,
        [
            "edit-approve",
            pending.prop_id,
            "--raw-value-str",
            "300",
            "--raw-unit",
            "MPa",
            "--supersede-existing",
            low.prop_id,
            "--reviewer-note",
            "replace expert",
        ],
        capsys,
    )
    assert replaced["review_status"] == "approved"
    assert replaced["trust_level"] == "expert_verified"
    with connect(db) as conn:
        rows = _props(conn, grade_id)
        assert _match(rows, prop_id=low.prop_id)["review_status"] == "rejected"
        assert _match(rows, prop_id=pending.prop_id)["si_lower"] == 300
        challenger = persist_verified_properties(
            conn, [_exact(doc_id, block_id, grade_id, 40)]
        )[0]
        conn.commit()

    refused = _cli(db, ["reject", challenger.prop_id, "--reviewer-note", "no"], capsys)
    assert refused["review_status"] == "rejected"
    with connect(db) as conn:
        events = _outbox(conn)
    cards = [row for row in events if row["chunk_kind"] == "property_card"]
    assert cards
    assert {row["op_type"] for row in cards} == {"UPSERT"}
    assert f"card_{grade_id}_{doc_id}" in {row["chunk_id"] for row in cards}
    assert all(row["status"] == "pending" for row in cards)


@pytest.fixture
def db() -> Any:
    url = non_frozen_test_database_url()
    apply_migrations(url)
    with connect(url) as conn:
        _purge(conn)
        conn.commit()
        assert _residue(conn) == {}
    yield url
    with connect(url) as conn:
        _purge(conn)
        conn.commit()
        assert _residue(conn) == {}


def _cli(
    url: str,
    args: list[str],
    capsys: Any,
    *,
    ok_codes: tuple[int, ...] = (0,),
) -> dict[str, Any]:
    code = main([*args, "--database-url", url, "--json"])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert code in ok_codes
    if code == 0:
        assert payload["ok"] is True
    return payload


def _query_tensile(conn: Any, canonical: str) -> Any:
    query = MultiPropertyFilterQuery(
        grade=canonical,
        predicates=[
            PropertyPredicate(
                property_name_std="tensile_strength",
                comparator="gte",
                value_si=100,
            )
        ],
    )
    return execute_pg_gate(query, conn=conn)


def _ns(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "grade_id": "g",
        "property_name_std": "tensile_strength",
        "value_role": "typical",
        "value_relation": "exact",
        "si_lower": 180.0,
        "si_upper": 180.0,
        "si_lower_inclusive": True,
        "si_upper_inclusive": True,
        "is_approximate": False,
        "enum_value_std": None,
        "condition_state": "dry",
        "condition_temp_c": None,
        "condition_humidity_pct": None,
        "condition_thickness_mm": None,
        "condition_load_mpa": None,
        "condition_frequency_hz": None,
        "specimen_code": "1A",
        "test_standard_family": "ISO 527",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _parents(conn: Any, slug: str) -> tuple[str, str, str]:
    grade_id = f"s203-g-{slug}"
    doc_id = f"s203-d-{slug}"
    _grade(conn, grade_id, f"s203-Grade {slug}")
    _doc_block(conn, doc_id, group=f"s203-group-{slug}")
    return grade_id, doc_id, f"s203-b-{slug}"


def _parents_on(conn: Any, grade_id: str, doc_id: str, slug: str) -> tuple[str, str]:
    block_id = f"s203-b-{slug}"
    conn.execute(
        """
        INSERT INTO parsed_blocks (
            block_id, doc_id, parser_run_id, page_no, reading_order_idx,
            block_type, content_text, content_hash
        ) VALUES (%s, %s, 's203', 1, 1, 'text', %s, %s)
        """,
        (block_id, doc_id, slug, _sha("block:" + block_id)),
    )
    return block_id, block_id


def _grade(conn: Any, grade_id: str, canonical: str) -> str:
    conn.execute(
        """
        INSERT INTO material_grades (
            grade_id, canonical_grade, polymer_family, manufacturer
        ) VALUES (%s, %s, 'PA66', 'DuPont')
        """,
        (grade_id, canonical),
    )
    return grade_id


def _doc_block(conn: Any, doc_id: str, *, group: str) -> tuple[str, str]:
    conn.execute(
        """
        INSERT INTO raw_documents (
            doc_id, sha256, revision_group_key, doc_revision, is_latest_revision,
            doc_type, polymer_family, manufacturer, scope_tag, parse_status
        ) VALUES (
            %s, %s, %s, '2024-03', TRUE,
            'TDS', 'PA66', 'DuPont', 'public', 'ready_for_index'
        )
        """,
        (doc_id, _sha("doc:" + doc_id), group),
    )
    block_id = "s203-b-" + doc_id.removeprefix("s203-d-")
    conn.execute(
        """
        INSERT INTO parsed_blocks (
            block_id, doc_id, parser_run_id, page_no, reading_order_idx,
            block_type, content_text, content_hash
        ) VALUES (%s, %s, 's203', 1, 0, 'text', %s, %s)
        """,
        (block_id, doc_id, doc_id, _sha("block:" + block_id)),
    )
    return doc_id, block_id


def _exact(doc_id: str, block_id: str, grade_id: str, value: float, **overrides: Any) -> VerifiedPropertyDraft:
    payload: dict[str, Any] = {
        "doc_id": doc_id,
        "block_id": block_id,
        "grade_id": grade_id,
        "property_category": "Mechanical",
        "property_name_std": "tensile_strength",
        "property_name_raw": "Tensile Strength",
        "value_role": "typical",
        "raw_value_str": str(value),
        "raw_unit": "MPa",
        "value_relation": "exact",
        "si_lower": float(value),
        "si_upper": float(value),
        "si_lower_inclusive": True,
        "si_upper_inclusive": True,
        "is_approximate": False,
        "si_unit": "MPa",
        "condition_state": "dry",
        "test_standard_raw": "ISO 527-2/1A",
        "test_standard_family": "ISO 527",
        "specimen_code": "1A",
        "trust_level": "model_extracted",
        "review_status": "auto_approved",
        "verifier_report_json": {"passed": True, "reason_codes": []},
        "evidence_quote": f"{value} MPa",
        "evidence_page": 1,
    }
    payload.update(overrides)
    return VerifiedPropertyDraft(**payload)


def _pending_draft(
    doc_id: str,
    block_id: str,
    grade_id: str,
    *,
    reason: str,
    property_name_std: str = "tensile_strength",
    property_category: str | None = None,
    raw_value_str: str = "10",
    raw_unit: str = "MPa",
    value_relation: str = "exact",
) -> VerifiedPropertyDraft:
    return VerifiedPropertyDraft(
        doc_id=doc_id,
        block_id=block_id,
        grade_id=grade_id,
        property_category=property_category,
        property_name_std=property_name_std,
        raw_value_str=raw_value_str,
        raw_unit=raw_unit,
        value_relation=value_relation,  # type: ignore[arg-type]
        si_lower=None,
        si_upper=None,
        review_status="pending_review",
        trust_level="model_extracted",
        reason_codes=[reason],
        verifier_report_json={"passed": False, "reason_codes": [reason]},
        evidence_page=1,
    )


def _seed_group(
    conn: Any,
    doc_id: str,
    block_id: str,
    grade_id: str,
    group_id: str,
    values: tuple[float, ...],
    *,
    id_prefix: str | None = None,
) -> None:
    prefix = id_prefix or ("s203-p-" + doc_id.removeprefix("s203-d-"))
    for value in values:
        number = int(value) if float(value).is_integer() else value
        _insert_row(
            conn,
            prop_id=f"{prefix}-{number}",
            doc_id=doc_id,
            block_id=block_id,
            grade_id=grade_id,
            si=float(value),
            status="conflict",
            group_id=group_id,
        )


def _insert_row(
    conn: Any,
    *,
    prop_id: str,
    doc_id: str,
    block_id: str,
    grade_id: str,
    si: float | None,
    status: str,
    group_id: str | None,
    raw_value: str | None = None,
    relation: str = "exact",
    report: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO material_properties (
            prop_id, doc_id, block_id, grade_id,
            property_category, property_name_std, property_name_raw,
            value_role, raw_value_str, raw_unit, value_relation,
            si_lower, si_lower_inclusive, si_upper, si_upper_inclusive,
            is_approximate, si_unit,
            test_standard_raw, test_standard_family, specimen_code,
            condition_state, condition_extra_json, bound_footnote_markers,
            evidence_quote, evidence_page,
            trust_level, review_status, conflict_group_id, is_latest_revision,
            verifier_report_json
        ) VALUES (
            %(prop_id)s, %(doc_id)s, %(block_id)s, %(grade_id)s,
            'Mechanical', 'tensile_strength', 'Tensile Strength',
            'typical', %(raw)s, 'MPa', %(relation)s,
            %(si)s, TRUE, %(si)s, TRUE,
            FALSE, 'MPa',
            'ISO 527-2/1A', 'ISO 527', '1A',
            'dry', %(extra)s, %(markers)s,
            %(quote)s, 1,
            'model_extracted', %(status)s, %(group_id)s, TRUE,
            %(report)s
        )
        """,
        {
            "prop_id": prop_id,
            "doc_id": doc_id,
            "block_id": block_id,
            "grade_id": grade_id,
            "si": si,
            "raw": raw_value if raw_value is not None else ("" if si is None else str(si)),
            "quote": raw_value if raw_value is not None else ("" if si is None else str(si)),
            "relation": relation,
            "status": status,
            "group_id": group_id,
            "extra": Jsonb({}),
            "markers": Jsonb([]),
            "report": Jsonb(report or {"passed": True}),
        },
    )


def _props(conn: Any, grade_id: str) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            SELECT prop_id, doc_id, raw_value_str, si_lower, review_status,
                   trust_level, conflict_group_id, is_latest_revision,
                   specimen_code, value_relation, property_name_std
            FROM material_properties
            WHERE grade_id = %s
            ORDER BY prop_id
            """,
            (grade_id,),
        )
        return [dict(row) for row in cursor.fetchall()]


def _queue_rows(
    conn: Any,
    doc_id: str,
    *,
    prop_id: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            SELECT review_id, prop_id, doc_id, reason_code, status,
                   reviewer_note, is_safe_deferral
            FROM review_queue
            WHERE doc_id = %s
              AND (%s::varchar IS NULL OR prop_id = %s)
              AND (%s::varchar IS NULL OR status = %s)
            ORDER BY review_id
            """,
            (doc_id, prop_id, prop_id, status, status),
        )
        return [dict(row) for row in cursor.fetchall()]


def _searchable_ids(conn: Any, grade_id: str) -> set[str]:
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT prop_id FROM v_searchable_properties WHERE grade_id = %s",
            (grade_id,),
        )
        return {row[0] for row in cursor.fetchall()}


def _outbox(conn: Any) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(
            """
            SELECT seq_id, chunk_id, chunk_kind, doc_id, grade_id, op_type, status
            FROM milvus_sync_outbox
            WHERE doc_id LIKE 's203-%' OR chunk_id LIKE 'card_s203-%'
            ORDER BY seq_id
            """
        )
        return [dict(row) for row in cursor.fetchall()]


def _doc_latest(conn: Any, doc_id: str) -> bool:
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT is_latest_revision FROM raw_documents WHERE doc_id = %s",
            (doc_id,),
        )
        return bool(cursor.fetchone()[0])


def _match(rows: list[dict[str, Any]], **expected: Any) -> dict[str, Any]:
    found = [
        row
        for row in rows
        if all(row[key] == value for key, value in expected.items())
    ]
    assert len(found) == 1, (expected, rows)
    return found[0]


def _state(row: dict[str, Any]) -> tuple[Any, ...]:
    return (
        row["review_status"],
        row["trust_level"],
        row["si_lower"],
        row["conflict_group_id"],
        row["raw_value_str"],
    )


def _fingerprint(conn: Any, grade_id: str) -> tuple[tuple[Any, ...], ...]:
    return tuple(
        (
            row["prop_id"],
            row["review_status"],
            row["trust_level"],
            row["si_lower"],
            row["raw_value_str"],
            row["conflict_group_id"],
        )
        for row in _props(conn, grade_id)
    )


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _purge(conn: Any) -> None:
    conn.execute("DELETE FROM raw_documents WHERE doc_id LIKE %s", (PREFIX,))
    conn.execute(
        """
        DELETE FROM entity_relations
        WHERE source_grade_id LIKE %s
           OR target_grade_id LIKE %s
           OR doc_id LIKE %s
        """,
        (PREFIX, PREFIX, PREFIX),
    )
    conn.execute("DELETE FROM entity_aliases WHERE grade_id LIKE %s", (PREFIX,))
    conn.execute(
        """
        DELETE FROM material_properties
        WHERE prop_id LIKE %s OR doc_id LIKE %s OR grade_id LIKE %s OR block_id LIKE %s
        """,
        (PREFIX, PREFIX, PREFIX, PREFIX),
    )
    conn.execute(
        "DELETE FROM parsed_blocks WHERE block_id LIKE %s OR doc_id LIKE %s",
        (PREFIX, PREFIX),
    )
    conn.execute(
        """
        DELETE FROM material_grades
        WHERE grade_id LIKE %s OR canonical_grade LIKE %s
        """,
        (PREFIX, PREFIX),
    )
    conn.execute(
        """
        DELETE FROM milvus_sync_outbox
        WHERE doc_id LIKE %s OR grade_id LIKE %s
           OR chunk_id LIKE 'card_s203-%%' OR chunk_id LIKE %s
        """,
        (PREFIX, PREFIX, PREFIX),
    )
    conn.execute("DELETE FROM review_queue WHERE doc_id LIKE %s", (PREFIX,))


def _residue(conn: Any) -> dict[str, int]:
    statements = {
        "docs": "SELECT COUNT(*) FROM raw_documents WHERE doc_id LIKE %s",
        "grades": (
            "SELECT COUNT(*) FROM material_grades "
            "WHERE grade_id LIKE %s OR canonical_grade LIKE %s"
        ),
        "props": (
            "SELECT COUNT(*) FROM material_properties "
            "WHERE prop_id LIKE %s OR doc_id LIKE %s OR grade_id LIKE %s"
        ),
        "queue": "SELECT COUNT(*) FROM review_queue WHERE doc_id LIKE %s",
        "blocks": (
            "SELECT COUNT(*) FROM parsed_blocks WHERE block_id LIKE %s OR doc_id LIKE %s"
        ),
        "outbox": (
            "SELECT COUNT(*) FROM milvus_sync_outbox "
            "WHERE doc_id LIKE %s OR grade_id LIKE %s OR chunk_id LIKE 'card_s203-%%'"
        ),
    }
    params = {
        "docs": (PREFIX,),
        "grades": (PREFIX, PREFIX),
        "props": (PREFIX, PREFIX, PREFIX),
        "queue": (PREFIX,),
        "blocks": (PREFIX, PREFIX),
        "outbox": (PREFIX, PREFIX),
    }
    found: dict[str, int] = {}
    for name, sql in statements.items():
        count = int(conn.execute(sql, params[name]).fetchone()[0])
        if count:
            found[name] = count
    return found
