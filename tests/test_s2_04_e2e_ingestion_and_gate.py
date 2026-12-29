"""Live PostgreSQL acceptance for the Stage 2 ingestion pipeline.

MinerU payloads are offline fixtures. DashScope uses ``httpx.MockTransport``.
No test in this module opens a socket to MinerU or DashScope.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from psycopg.rows import dict_row

from polymer_kb.db.connection import connect
from polymer_kb.db.migrate import apply_migrations
from polymer_kb.domain.properties import PROPERTY_VOCABULARY
from polymer_kb.ingestion.extractor import _CANDIDATE_FIELDS, _SYSTEM_PROMPT
from polymer_kb.ingestion.pipeline import (
    DocumentMetadata,
    _open_block_review,
    ingest_mineru_payload,
    ingest_pdf_file,
)
from polymer_kb.ingestion.review_cli import approve_property, reject_property
from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate
from polymer_kb.query.pg_gate import execute_pg_gate
from tests._pg_test_target import non_frozen_test_database_url

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "s204-%"
SCOPE = "s204-public"
PRIMARY = "s204-Zytel 70G33L"
# Comparison headers that carry their own model token are stored uppercased.
COMPARE_HSL = "S204-ZYTEL 70G30HSL"
COMPARE_NC = "S204-ZYTEL 70G33L NC010"
EPOXY = "s204-Epoxy FR204"
PC_GRADE = "s204-Makrolon 2405"
D1 = "s204-d1"
D2 = "s204-d2"
D3 = "s204-d3"
D4 = "s204-d4"
D5 = "s204-d5"
GROUP = "s204-rev-pa66"
PAGE = [600, 800]
SIGNAL = "The cured epoxy reached 80 MPa in tension per ISO 527 and passed UL94 V-0."
AFFILIATION = "Department of Polymer Science, University of Materials."
CITATION = "Smith et al. reported similar results (ISO 527) [12]."
HEADERLESS = "Supplementary table HEADERLESS-UNMERGED"

_RULES: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {
    ("185", ("Typical",)): {"property_name_std": "tensile_strength", "raw_unit": "MPa"},
    ("170", ("Min",)): {"property_name_std": "tensile_strength", "raw_unit": "MPa"},
    ("185 ± 5", ("Typical",)): {"property_name_std": "tensile_strength", "raw_unit": "MPa"},
    ("250", ("Typical",)): {
        "property_name_std": "hdt",
        "raw_unit": "°C",
        "condition_load_mpa": 1.8,
    },
    ("HB", ("Typical",)): {
        "property_name_std": "ul94_rating",
        "raw_unit": None,
        "condition_thickness_mm": 0.8,
    },
    ("190", ("s204-Zytel 70G33L",)): {"property_name_std": "tensile_strength", "raw_unit": "MPa"},
    ("160", ("s204-Zytel 70G30HSL",)): {"property_name_std": "tensile_strength", "raw_unit": "MPa"},
    ("175", ("s204-Zytel 70G33L NC010",)): {
        "property_name_std": "tensile_strength",
        "raw_unit": "MPa",
    },
    ("9500", ("s204-Zytel 70G33L",)): {"property_name_std": "flexural_modulus", "raw_unit": "MPa"},
    ("8200", ("s204-Zytel 70G30HSL",)): {"property_name_std": "flexural_modulus", "raw_unit": "MPa"},
    ("9100", ("s204-Zytel 70G33L NC010",)): {
        "property_name_std": "flexural_modulus",
        "raw_unit": "MPa",
    },
    ("V-0", ("Value",)): {
        "property_name_std": "ul94_rating",
        "raw_unit": None,
        "condition_thickness_mm": 3.2,
    },
    ("55", ("Value",)): {"property_name_std": "notched_impact_kj_m2", "raw_unit": "J/m"},
    ("90", ("Value",)): {
        "property_name_std": "tensile_strength",
        "raw_unit": "MPa",
        "condition_temp_c": 23,
    },
    ("60", ("Value",)): {"property_name_std": "tensile_strength", "raw_unit": "MPa"},
    ("95", ("Value",)): {"property_name_std": "tensile_strength", "raw_unit": "MPa"},
    ("195", ("Typical",)): {"property_name_std": "tensile_strength", "raw_unit": "MPa"},
    # 250 under Typical is already the scripted HDT cell. 260 MPa is tensile
    # and is more than 10% away from an approved 185 MPa.
    ("260", ("Typical",)): {"property_name_std": "tensile_strength", "raw_unit": "MPa"},
}
_KNOWN_TEXTS = {key[0] for key in _RULES}


class ScriptedDashScope:
    """Replay scripted candidates from the table grid. Never opens a socket."""

    def __init__(self) -> None:
        self.users: list[dict[str, Any]] = []
        self.systems: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        messages = body["messages"]
        user = json.loads(messages[1]["content"])
        blob = json.dumps(user, ensure_ascii=False)
        if "HEADERLESS-UNMERGED" in blob:
            raise AssertionError("headerless table was sent to DashScope")
        self.systems.append(messages[0]["content"])
        self.users.append(user)
        content = json.dumps(
            {"candidates": _candidates_for(user)},
            ensure_ascii=False,
        )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": content}}]},
        )

    def client(self, cache_dir: Path) -> Any:
        from polymer_kb.clients.dashscope import DashScopeClient

        return DashScopeClient(
            cache_dir,
            api_key="test-dashscope-key",
            transport=httpx.MockTransport(self.handler),
        )


def test_system_prompt_lists_vocabulary_units_and_candidate_fields() -> None:
    for name in PROPERTY_VOCABULARY:
        assert name in _SYSTEM_PROMPT
    for field in _CANDIDATE_FIELDS:
        assert field in _SYSTEM_PROMPT
    assert "V-0, V-1, V-2, HB, 5VA, 5VB" in _SYSTEM_PROMPT
    assert "notched_impact_kj_m2" in _SYSTEM_PROMPT
    assert "notched_impact_j_m" in _SYSTEM_PROMPT
    assert "ppm/K" in _SYSTEM_PROMPT
    core_17 = {
        "density",
        "water_absorption_24h",
        "mold_shrinkage",
        "tensile_strength",
        "tensile_modulus",
        "elongation_at_break",
        "flexural_strength",
        "flexural_modulus",
        "notched_impact_kj_m2",
        "notched_impact_j_m",
        "hdt",
        "glass_transition_temp",
        "melting_temp",
        "cte",
        "volume_resistivity",
        "dielectric_constant",
        "ul94_rating",
    }
    added_9 = {
        "melt_flow_rate",
        "limiting_oxygen_index",
        "comparative_tracking_index",
        "glow_wire_ignition_temp",
        "glow_wire_flammability_index",
        "vicat_softening_temp",
        "flexural_strain",
        "compressive_strength",
        "dissipation_factor",
    }
    added_7 = {
        "unnotched_impact_kj_m2",
        "unnotched_impact_j_m",
        "shore_hardness_d",
        "shore_hardness_a",
        "surface_resistivity",
        "dielectric_strength",
        "thermal_conductivity",
    }
    assert set(PROPERTY_VOCABULARY) == core_17 | added_9 | added_7
    for name in core_17 | added_9 | added_7:
        assert name in _SYSTEM_PROMPT
    assert len(PROPERTY_VOCABULARY) == 33
    assert len(_CANDIDATE_FIELDS) == 21


def test_pipeline_help_does_not_warn_about_a_double_import() -> None:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "polymer_kb.ingestion.pipeline", "--help"],
        capture_output=True,
        text=True,
        check=False,
        cwd=ROOT,
        env=env,
    )
    assert proc.returncode == 0
    assert "found in sys.modules" not in proc.stderr
    assert "ingest" in proc.stdout
    assert "MINERU_API_KEY" not in proc.stdout
    assert "DASHSCOPE_API_KEY" not in proc.stdout
    assert "MINERU_API_KEY" not in proc.stderr
    assert "DASHSCOPE_API_KEY" not in proc.stderr


def test_pipeline_exports_stay_lazy_and_main_remains_the_review_cli() -> None:
    from polymer_kb import ingestion

    assert "ingest_mineru_payload" in ingestion.__all__
    assert "main" in ingestion.__all__
    assert ingestion.main.__module__.endswith("review_cli")
    assert ingestion.ingest_mineru_payload is ingest_mineru_payload
    assert ingestion.DocumentMetadata is DocumentMetadata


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


def test_ingest_mineru_payload_does_not_commit(db: str, tmp_path: Path) -> None:
    script = ScriptedDashScope()
    payload = [_text(0, "A heading with no measured value.")]
    metadata = DocumentMetadata(doc_id="s204-nocommit", polymer_family="MULTI")
    with connect(db) as conn:
        with script.client(tmp_path / "llm") as dashscope:
            result = ingest_mineru_payload(
                conn,
                payload,
                metadata,
                dashscope_client=dashscope,
                extract_text_blocks="none",
            )
        assert result.doc_id == "s204-nocommit"
        assert result.parse_status == "ready_for_index"
        assert _one(conn, "SELECT doc_id FROM raw_documents WHERE doc_id = %(doc_id)s", doc_id="s204-nocommit")
        assert script.users == []
        conn.rollback()
    with connect(db) as conn:
        assert _all(
            conn,
            "SELECT doc_id FROM raw_documents WHERE doc_id LIKE %(prefix)s",
            prefix="s204-%",
        ) == []


def test_ingest_pdf_file_reads_an_offline_package(db: str, tmp_path: Path) -> None:
    script = ScriptedDashScope()
    pdf_path = tmp_path / "s204-offline.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n% s204 offline fixture\n")
    package = tmp_path / "content_list.json"
    package.write_text(
        json.dumps([_text(0, "Offline package with no property table.")], ensure_ascii=False),
        encoding="utf-8",
    )
    from polymer_kb.clients.mineru import MinerUClient

    metadata = DocumentMetadata(doc_id="s204-offline", doc_type="TDS", polymer_family="PA66")
    with (
        connect(db) as conn,
        script.client(tmp_path / "llm") as dashscope,
        MinerUClient(
            tmp_path / "mineru",
            api_key="test-mineru-key",
            transport=httpx.MockTransport(script.handler),
        ) as mineru,
    ):
        result = ingest_pdf_file(
            conn,
            pdf_path,
            metadata,
            mineru_client=mineru,
            dashscope_client=dashscope,
            offline_zip_path=package,
            extract_text_blocks="none",
        )
        assert result.doc_id == "s204-offline"
        assert result.sha256 == hashlib.sha256(pdf_path.read_bytes()).hexdigest()
        assert result.parser_fingerprint
        assert result.parse_status == "ready_for_index"
        assert script.users == []
        stored = _one(
            conn,
            "SELECT sha256, file_name, parser_fingerprint FROM raw_documents WHERE doc_id = %(doc_id)s",
            doc_id="s204-offline",
        )
        assert stored["sha256"] == result.sha256
        assert stored["file_name"] == "s204-offline.pdf"
        assert stored["parser_fingerprint"] == result.parser_fingerprint
        conn.rollback()


def test_five_documents_flow_through_gate_review_and_revision(db: str, tmp_path: Path) -> None:
    script = ScriptedDashScope()
    with connect(db) as conn, script.client(tmp_path / "llm") as dashscope:
        _run_five_documents(conn, dashscope, script)


def test_expert_revision_is_scored_against_live_rows_only(db: str, tmp_path: Path) -> None:
    """v2 replaces an approved 185 MPa row and stays auto_approved at 260 MPa.

    Cell text 250 is the scripted HDT value, so the tensile revision uses 260.
    That center is more than 10% from 185. Scoring v2 before v1 is retired
    would lock v2 in pending_review (conflict_with_expert_verified).
    """

    script = ScriptedDashScope()
    group = "s204-exp-group"
    with connect(db) as conn, script.client(tmp_path / "llm") as dashscope:
        first = _ingest(
            conn,
            dashscope,
            _typical_tensile("185"),
            _meta(
                "s204-exp-v1",
                "TDS",
                "PA66",
                revision=group,
                rev="v1",
                grade=PRIMARY,
                manufacturer="DuPont",
            ),
        )
        assert first.auto_approved_count == 1
        assert first.properties_inserted == 1
        approved_id = _one(
            conn,
            """
            SELECT prop_id FROM material_properties
            WHERE doc_id = %(doc_id)s AND raw_value_str = '185'
            """,
            doc_id="s204-exp-v1",
        )["prop_id"]
        approve_property(conn, approved_id, reviewer_note="s204 expert 185")
        expert = _one(
            conn,
            """
            SELECT review_status, trust_level
            FROM material_properties WHERE prop_id = %(prop_id)s
            """,
            prop_id=approved_id,
        )
        assert expert["review_status"] == "approved"
        assert expert["trust_level"] == "expert_verified"

        second = _ingest(
            conn,
            dashscope,
            _typical_tensile("260"),
            _meta(
                "s204-exp-v2",
                "TDS",
                "PA66",
                revision=group,
                rev="v2",
                grade=PRIMARY,
                manufacturer="DuPont",
            ),
        )
        assert second.auto_approved_count == 1
        assert second.pending_review_count == 0
        assert second.conflict_count == 0
        assert second.properties_inserted == 1
        assert second.superseded_doc_ids == ["s204-exp-v1"]
        fresh = _one(
            conn,
            """
            SELECT review_status, trust_level, si_lower, is_latest_revision, raw_value_str
            FROM material_properties WHERE doc_id = %(doc_id)s
            """,
            doc_id="s204-exp-v2",
        )
        assert fresh["raw_value_str"] == "260"
        assert fresh["review_status"] == "auto_approved"
        assert fresh["trust_level"] == "model_extracted"
        assert fresh["is_latest_revision"] is True
        assert fresh["si_lower"] == pytest.approx(260)
        retired = _one(
            conn,
            """
            SELECT review_status, is_latest_revision
            FROM material_properties WHERE prop_id = %(prop_id)s
            """,
            prop_id=approved_id,
        )
        assert retired["review_status"] == "superseded"
        assert retired["is_latest_revision"] is False


def test_reparse_of_the_same_doc_does_not_duplicate_properties(db: str, tmp_path: Path) -> None:
    script = ScriptedDashScope()
    doc_id = "s204-reparse"
    payload = _typical_tensile_pair()
    meta = _meta(doc_id, "TDS", "PA66", grade=PRIMARY, manufacturer="DuPont")
    with connect(db) as conn, script.client(tmp_path / "llm") as dashscope:
        first = _ingest(conn, dashscope, payload, meta)
        assert first.properties_inserted == 2
        assert first.auto_approved_count == 1
        assert first.pending_review_count == 1
        original = _props(conn, doc_id)
        original_ids = {row["prop_id"] for row in original}
        assert len(original) == 2
        assert {row["is_latest_revision"] for row in original} == {True}

        second = _ingest(conn, dashscope, payload, meta)
        rows = _props(conn, doc_id)
        latest = [row for row in rows if row["is_latest_revision"]]
        retired = [row for row in rows if not row["is_latest_revision"]]
        assert second.properties_inserted == len(latest) == 2
        assert len(rows) == 4
        assert {row["raw_value_str"] for row in latest} == {"185", "185 ± 5"}
        assert {row["prop_id"] for row in latest}.isdisjoint(original_ids)
        assert {row["review_status"] for row in retired} == {"superseded"}
        assert all(row["conflict_group_id"] is None for row in retired)
        docs = _all(
            conn,
            "SELECT doc_id FROM raw_documents WHERE doc_id = %(doc_id)s",
            doc_id=doc_id,
        )
        assert len(docs) == 1
        reviews = _all(
            conn,
            """
            SELECT status, reviewer_note, reason_code, prop_id
            FROM review_queue WHERE doc_id = %(doc_id)s
            """,
            doc_id=doc_id,
        )
        dismissed = [row for row in reviews if row["status"] == "dismissed"]
        opened = [row for row in reviews if row["status"] == "open"]
        assert len(dismissed) == 1
        assert dismissed[0]["reviewer_note"] == "reparsed"
        assert dismissed[0]["reason_code"] == "plus_minus_unsupported"
        assert len(opened) == 1
        assert opened[0]["reason_code"] == "plus_minus_unsupported"
        assert opened[0]["prop_id"] != dismissed[0]["prop_id"]
        assert opened[0]["prop_id"] in {row["prop_id"] for row in latest}


def test_gradeless_reviews_dedup_by_property_and_raw_value(db: str, tmp_path: Path) -> None:
    script = ScriptedDashScope()
    doc_id = "s204-dedup"
    with connect(db) as conn, script.client(tmp_path / "llm") as dashscope:
        ingest_mineru_payload(
            conn,
            [_text(0, "A heading with no measured value.")],
            DocumentMetadata(doc_id=doc_id, polymer_family="MULTI"),
            dashscope_client=dashscope,
            enable_headerless_table_merge=False,
            extract_text_blocks="none",
        )
        block_id = _one(
            conn,
            "SELECT block_id FROM parsed_blocks WHERE doc_id = %(doc_id)s",
            doc_id=doc_id,
        )["block_id"]
        drafts = [
            {"property_name_std": "tensile_strength", "raw_value_str": "185"},
            {"property_name_std": "tensile_strength", "raw_value_str": "170"},
            {"property_name_std": "hdt", "raw_value_str": "250"},
        ]
        for payload in drafts:
            _open_block_review(
                conn,
                block_id=block_id,
                doc_id=doc_id,
                reason_code="unresolved_grade",
                is_safe=False,
                payload=payload,
            )
        _open_block_review(
            conn,
            block_id=block_id,
            doc_id=doc_id,
            reason_code="unresolved_grade",
            is_safe=False,
            payload=drafts[0],
        )
        gradeless = _all(
            conn,
            """
            SELECT payload_json FROM review_queue
            WHERE doc_id = %(doc_id)s
              AND reason_code = 'unresolved_grade'
              AND status = 'open'
              AND prop_id IS NULL
            """,
            doc_id=doc_id,
        )
        assert len(gradeless) == 3
        seen = {
            (
                row["payload_json"]["property_name_std"],
                row["payload_json"]["raw_value_str"],
            )
            for row in gradeless
        }
        assert seen == {
            ("tensile_strength", "185"),
            ("tensile_strength", "170"),
            ("hdt", "250"),
        }
        for _repeat in range(2):
            _open_block_review(
                conn,
                block_id=block_id,
                doc_id=doc_id,
                reason_code="headerless_table_unmerged",
                is_safe=True,
                payload={"block_id": block_id, "reason_code": "headerless_table_unmerged"},
            )
        headerless = _all(
            conn,
            """
            SELECT review_id FROM review_queue
            WHERE doc_id = %(doc_id)s
              AND reason_code = 'headerless_table_unmerged'
              AND status = 'open'
              AND prop_id IS NULL
            """,
            doc_id=doc_id,
        )
        assert len(headerless) == 1


def _run_five_documents(conn: Any, dashscope: Any, script: ScriptedDashScope) -> None:
    doc1 = _ingest(
        conn,
        dashscope,
        _doc1_payload(),
        _meta(D1, "TDS", "PA66", revision=GROUP, rev="v1", grade=PRIMARY, manufacturer="DuPont"),
    )
    assert doc1.parse_status == "ready_for_index"
    assert doc1.tables_merged == 1
    assert doc1.headerless_safe_deferrals == 0
    assert doc1.auto_approved_count == 3
    assert doc1.pending_review_count == 2
    assert doc1.conflict_count == 0
    assert doc1.properties_inserted == 5
    assert doc1.outbox_parsed_chunk_count >= 1
    assert doc1.outbox_property_card_count == 1
    _assert_doc1_rows_and_gate(conn)

    doc2 = _ingest(
        conn,
        dashscope,
        _doc2_payload(),
        _meta(D2, "TDS", "PA66", grade=PRIMARY, manufacturer="DuPont"),
    )
    assert doc2.grades_created == 2
    _assert_doc2_grades_and_gate(conn)

    doc3 = _ingest(
        conn,
        dashscope,
        _doc3_payload(),
        _meta(D3, "PAPER", "EPOXY", grade=EPOXY),
    )
    assert doc3.headerless_safe_deferrals == 1
    _assert_doc3_deferrals_and_gate(conn)

    _ingest(
        conn,
        dashscope,
        _doc4_payload(),
        _meta(D4, "TDS", "PC", grade=PC_GRADE, manufacturer="Covestro"),
    )
    _assert_doc4_conflict_then_review(conn)

    doc5 = _ingest(
        conn,
        dashscope,
        _doc5_payload(),
        _meta(D5, "TDS", "PA66", revision=GROUP, rev="v2", grade=PRIMARY, manufacturer="DuPont"),
    )
    assert doc5.superseded_doc_ids == [D1]
    assert doc5.doc_revision == "v2"
    _assert_doc5_supersedes_doc1(conn)

    assert len(script.users) == 6
    texts = {user.get("content_text") for user in script.users}
    assert SIGNAL in texts
    assert AFFILIATION not in texts
    assert CITATION not in texts
    assert all(HEADERLESS not in json.dumps(user, ensure_ascii=False) for user in script.users)
    assert script.systems
    for name in PROPERTY_VOCABULARY:
        assert name in script.systems[0]
    for field in _CANDIDATE_FIELDS:
        assert field in script.systems[0]


def _assert_doc1_rows_and_gate(conn: Any) -> None:
    status = _one(
        conn,
        "SELECT parse_status, is_latest_revision FROM raw_documents WHERE doc_id = %(doc_id)s",
        doc_id=D1,
    )
    assert status["parse_status"] == "ready_for_index"
    assert status["is_latest_revision"] is True
    props = _props(conn, D1)
    by_raw = {row["raw_value_str"]: row for row in props}
    assert by_raw["185"]["review_status"] == "auto_approved"
    assert by_raw["185"]["property_name_std"] == "tensile_strength"
    assert by_raw["185"]["value_role"] == "typical"
    assert "1" in by_raw["185"]["bound_footnote_markers"]
    assert by_raw["170"]["value_role"] == "min"
    assert by_raw["170"]["review_status"] == "pending_review"
    assert by_raw["185 ± 5"]["review_status"] == "pending_review"
    assert by_raw["185 ± 5"]["value_relation"] == "plus_minus_unsupported"
    assert by_raw["250"]["property_name_std"] == "hdt"
    assert by_raw["250"]["review_status"] == "auto_approved"
    assert by_raw["250"]["condition_load_mpa"] == pytest.approx(1.8)
    assert by_raw["HB"]["enum_value_std"] == "HB"
    assert by_raw["HB"]["review_status"] == "auto_approved"
    assert by_raw["HB"]["condition_thickness_mm"] == pytest.approx(0.8)
    gated = _gate(
        conn,
        PRIMARY,
        [
            _pred("tensile_strength", "gte", 180),
            _pred("hdt", "gte", 240),
        ],
    )
    assert gated.abstained is False
    raws = {fact.raw_value_str for fact in gated.rows}
    assert raws == {"185", "250"}
    tensile = next(fact for fact in gated.rows if fact.property_name_std == "tensile_strength")
    hdt = next(fact for fact in gated.rows if fact.property_name_std == "hdt")
    assert tensile.citation.evidence_quote == "185"
    assert "1" in tensile.citation.bound_footnote_markers
    assert hdt.conditions.condition_load_mpa == pytest.approx(1.8)
    assert {fact.raw_value_str for fact in gated.rows}.isdisjoint({"170", "185 ± 5"})
    ops = _outbox_ops(conn, D1)
    assert "UPSERT" in ops["parsed_chunk"]
    assert "UPSERT" in ops["property_card"]


def _assert_doc2_grades_and_gate(conn: Any) -> None:
    rows = _all(
        conn,
        """
        SELECT mp.raw_value_str, mp.property_name_std, mp.grade_id, mg.canonical_grade
        FROM material_properties mp
        JOIN material_grades mg ON mg.grade_id = mp.grade_id
        WHERE mp.doc_id = %(doc_id)s
        """,
        doc_id=D2,
    )
    by_raw = {row["raw_value_str"]: row for row in rows}
    primary_id = _one(
        conn,
        """
        SELECT grade_id FROM material_properties
        WHERE doc_id = %(doc_id)s AND raw_value_str = '185'
        """,
        doc_id=D1,
    )["grade_id"]
    assert by_raw["190"]["grade_id"] == primary_id
    assert by_raw["9500"]["grade_id"] == primary_id
    assert by_raw["190"]["canonical_grade"] == PRIMARY
    assert by_raw["160"]["canonical_grade"] == COMPARE_HSL
    assert by_raw["175"]["canonical_grade"] == COMPARE_NC
    grade_ids = {
        by_raw["190"]["grade_id"],
        by_raw["160"]["grade_id"],
        by_raw["175"]["grade_id"],
    }
    assert len(grade_ids) == 3
    multi = _gate(conn, PRIMARY, [_pred("tensile_strength", "gte", 180)])
    assert multi.abstained is False
    assert multi.multi_source_values is True
    assert {fact.raw_value_str for fact in multi.rows} == {"185", "190"}
    held = _gate(
        conn,
        PRIMARY,
        [_pred("hdt", "gte", 240), _pred("flexural_modulus", "gte", 9000)],
        allow_cross_doc_join=False,
    )
    assert held.abstained is True
    assert held.abstention_reason == "empty_intersection"
    assert held.cross_document_synthesis_warning is False
    joined = _gate(
        conn,
        PRIMARY,
        [_pred("hdt", "gte", 240), _pred("flexural_modulus", "gte", 9000)],
        allow_cross_doc_join=True,
    )
    assert joined.abstained is False
    assert joined.cross_document_synthesis_warning is True
    assert {fact.doc_id for fact in joined.rows} == {D1, D2}


def _assert_doc3_deferrals_and_gate(conn: Any) -> None:
    headerless = _all(
        conn,
        """
        SELECT prop_id, reason_code, is_safe_deferral, status
        FROM review_queue
        WHERE doc_id = %(doc_id)s AND reason_code = 'headerless_table_unmerged'
        """,
        doc_id=D3,
    )
    assert len(headerless) == 1
    assert headerless[0]["prop_id"] is None
    assert headerless[0]["is_safe_deferral"] is True
    assert headerless[0]["status"] == "open"
    caption = _all(
        conn,
        """
        SELECT is_safe_deferral, status
        FROM review_queue
        WHERE doc_id = %(doc_id)s AND reason_code = 'table_caption_condition_deferred'
        """,
        doc_id=D3,
    )
    assert len(caption) == 1
    assert caption[0]["is_safe_deferral"] is True
    assert caption[0]["status"] == "open"
    izod = _one(
        conn,
        """
        SELECT review_status, raw_unit
        FROM material_properties
        WHERE doc_id = %(doc_id)s AND property_name_std = 'notched_impact_kj_m2'
        """,
        doc_id=D3,
    )
    assert izod["review_status"] == "pending_review"
    assert izod["raw_unit"] == "J/m"
    flame = _gate(
        conn,
        EPOXY,
        [PropertyPredicate(property_name_std="ul94_rating", enum_value_std="V-0")],
    )
    assert flame.abstained is False
    assert {fact.enum_value_std for fact in flame.rows} == {"V-0"}
    assert flame.rows[0].conditions.condition_thickness_mm == pytest.approx(3.2)
    assert {fact.property_name_std for fact in flame.rows} == {"ul94_rating"}


def _assert_doc4_conflict_then_review(conn: Any) -> None:
    hidden = _gate(conn, PC_GRADE, [_pred("tensile_strength", "gte", 50)])
    assert hidden.abstained is True
    assert hidden.abstention_reason == "empty_intersection"
    props = _props(conn, D4)
    assert {row["review_status"] for row in props} == {"conflict"}
    assert {row["raw_value_str"] for row in props} == {"60", "95"}
    high = next(row for row in props if row["raw_value_str"] == "95")
    low = next(row for row in props if row["raw_value_str"] == "60")
    reject_property(conn, high["prop_id"], reviewer_note="s204 reject 95")
    restored = _one(
        conn,
        "SELECT review_status, trust_level FROM material_properties WHERE prop_id = %(prop_id)s",
        prop_id=low["prop_id"],
    )
    assert restored["review_status"] == "auto_approved"
    assert restored["trust_level"] == "model_extracted"
    visible = _gate(conn, PC_GRADE, [_pred("tensile_strength", "gte", 50)])
    assert visible.abstained is False
    assert {fact.raw_value_str for fact in visible.rows} == {"60"}
    assert {fact.trust_level for fact in visible.rows} == {"model_extracted"}
    expert = _gate(
        conn,
        PC_GRADE,
        [_pred("tensile_strength", "gte", 50)],
        min_trust_level="expert_verified",
    )
    assert expert.abstained is True
    approve_property(conn, low["prop_id"], reviewer_note="s204 approve 60")
    verified = _gate(
        conn,
        PC_GRADE,
        [_pred("tensile_strength", "gte", 50)],
        min_trust_level="expert_verified",
    )
    assert verified.abstained is False
    assert {fact.raw_value_str for fact in verified.rows} == {"60"}
    assert {fact.review_status for fact in verified.rows} == {"approved"}
    assert {fact.trust_level for fact in verified.rows} == {"expert_verified"}


def _assert_doc5_supersedes_doc1(conn: Any) -> None:
    old = _one(
        conn,
        "SELECT is_latest_revision, parse_status FROM raw_documents WHERE doc_id = %(doc_id)s",
        doc_id=D1,
    )
    new = _one(
        conn,
        """
        SELECT is_latest_revision, parse_status, doc_revision
        FROM raw_documents WHERE doc_id = %(doc_id)s
        """,
        doc_id=D5,
    )
    assert old["is_latest_revision"] is False
    assert new["is_latest_revision"] is True
    assert new["parse_status"] == "ready_for_index"
    assert new["doc_revision"] == "v2"
    old_props = _props(conn, D1)
    assert old_props
    assert {row["review_status"] for row in old_props} == {"superseded"}
    assert {row["is_latest_revision"] for row in old_props} == {False}
    fresh = _props(conn, D5)
    assert {row["raw_value_str"] for row in fresh} == {"195"}
    assert fresh[0]["review_status"] == "auto_approved"
    assert fresh[0]["is_latest_revision"] is True
    old_ops = _outbox_ops(conn, D1)
    new_ops = _outbox_ops(conn, D5)
    assert "DELETE" in old_ops["parsed_chunk"]
    assert "DELETE" in old_ops["property_card"]
    assert "UPSERT" in new_ops["parsed_chunk"]
    assert "UPSERT" in new_ops["property_card"]
    only = _gate(conn, PRIMARY, [_pred("tensile_strength", "gte", 194)])
    assert only.abstained is False
    assert {fact.raw_value_str for fact in only.rows} == {"195"}
    assert {fact.doc_revision for fact in only.rows} == {"v2"}
    assert {fact.doc_id for fact in only.rows} == {D5}
    broad = _gate(conn, PRIMARY, [_pred("tensile_strength", "gte", 180)])
    broad_raws = {fact.raw_value_str for fact in broad.rows}
    assert "185" not in broad_raws
    assert {"190", "195"} <= broad_raws


def _ingest(conn: Any, dashscope: Any, payload: list[dict[str, Any]], metadata: DocumentMetadata) -> Any:
    return ingest_mineru_payload(
        conn,
        payload,
        metadata,
        dashscope_client=dashscope,
        enable_headerless_table_merge=False,
        extract_text_blocks="auto",
    )


def _meta(
    doc_id: str,
    doc_type: str,
    family: str,
    *,
    revision: str | None = None,
    rev: str = "v1",
    grade: str,
    manufacturer: str | None = None,
) -> DocumentMetadata:
    return DocumentMetadata(
        doc_id=doc_id,
        revision_group_key=revision,
        doc_revision=rev,
        doc_type=doc_type,  # type: ignore[arg-type]
        polymer_family=family,  # type: ignore[arg-type]
        manufacturer=manufacturer,
        scope_tag=SCOPE,
        primary_canonical_grade=grade,
        file_name=f"{doc_id}.pdf",
    )


def _gate(conn: Any, grade: str, predicates: list[PropertyPredicate], **extra: Any) -> Any:
    extra.setdefault("caller_scope_filter", SCOPE)
    return execute_pg_gate(
        MultiPropertyFilterQuery(grade=grade, predicates=predicates, **extra),
        conn=conn,
    )


def _pred(name: str, comparator: str, value: float) -> PropertyPredicate:
    return PropertyPredicate(
        property_name_std=name,
        comparator=comparator,  # type: ignore[arg-type]
        value_si=value,
    )


def _doc1_payload() -> list[dict[str, Any]]:
    headers = ["Property", "Typical", "Min", "Unit"]
    first = _html(
        headers,
        [
            ["Tensile Strength", "185<sup>1</sup>", "170", "MPa"],
            ["Tensile Strength", "185 ± 5", "", "MPa"],
        ],
    )
    second = _html(
        headers,
        [
            ["HDT", "250<sup>2</sup>", "", "°C"],
            ["Flammability", "HB", "", "0.8 mm"],
        ],
    )
    return [
        _table(0, first, "Table 1. s204-doc1 PA66 properties", ["1) Tensile specimen note"]),
        _table(
            1,
            second,
            "Table 1. s204-doc1 PA66 properties (continued)",
            ["2) 1.8 MPa"],
            y0=80,
        ),
    ]


def _doc2_payload() -> list[dict[str, Any]]:
    html = _html(
        [
            "Property",
            "s204-Zytel 70G33L",
            "s204-Zytel 70G30HSL",
            "s204-Zytel 70G33L NC010",
            "Unit",
        ],
        [
            ["Tensile Strength", "190", "160", "175", "MPa"],
            ["Flexural Modulus", "9500", "8200", "9100", "MPa"],
        ],
    )
    return [_table(0, html, "Table 1. s204-doc2 grade comparison")]


def _doc3_payload() -> list[dict[str, Any]]:
    html = _html(
        ["Property", "Value", "Unit"],
        [
            ["Flammability", "V-0", "3.2 mm"],
            ["Notched Izod", "55", "J/m"],
            ["Tensile Strength", "90", "MPa"],
        ],
    )
    bare = (
        "<table><tr><td>Tensile Strength</td><td>ISO 527</td>"
        "<td>185</td><td>MPa</td></tr></table>"
    )
    return [
        _text(0, AFFILIATION, y0=20, y1=40),
        _text(0, CITATION, y0=42, y1=62),
        _text(0, SIGNAL, y0=64, y1=90),
        _table(0, html, "Table 2. Flame behavior of Epoxy FR204 at 23 °C", y0=100, y1=260),
        _text(1, "Methods and specimen preparation are described in the experimental section."),
        _table(2, bare, HEADERLESS, y0=80, y1=160),
    ]


def _doc4_payload() -> list[dict[str, Any]]:
    html = _html(
        ["Property", "Value", "Unit"],
        [
            ["Tensile Strength", "60", "MPa"],
            ["Tensile Strength", "95", "MPa"],
        ],
    )
    return [_table(0, html, "Table 1. s204-doc4 PC tensile")]


def _doc5_payload() -> list[dict[str, Any]]:
    html = _html(
        ["Property", "Typical", "Min", "Unit"],
        [["Tensile Strength", "195", "", "MPa"]],
    )
    return [_table(0, html, "Table 1. s204-doc5 PA66 revision")]


def _typical_tensile(value: str) -> list[dict[str, Any]]:
    html = _html(
        ["Property", "Typical", "Min", "Unit"],
        [["Tensile Strength", value, "", "MPa"]],
    )
    return [_table(0, html, f"Table 1. s204 tensile {value}")]


def _typical_tensile_pair() -> list[dict[str, Any]]:
    html = _html(
        ["Property", "Typical", "Min", "Unit"],
        [
            ["Tensile Strength", "185", "", "MPa"],
            ["Tensile Strength", "185 ± 5", "", "MPa"],
        ],
    )
    return [_table(0, html, "Table 1. s204 reparse tensile")]


def _html(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{cell}</th>" for cell in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _table(
    page_idx: int,
    html: str,
    caption: str,
    footnotes: list[str] | None = None,
    *,
    y0: float = 80,
    y1: float = 240,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": "table",
        "page_idx": page_idx,
        "bbox": [40, y0, 560, y1],
        "page_size": PAGE,
        "table_body": html,
        "table_caption": [caption],
    }
    if footnotes:
        item["table_footnote"] = footnotes
    return item


def _text(page_idx: int, text: str, *, y0: float = 40, y1: float = 70) -> dict[str, Any]:
    return {
        "type": "text",
        "page_idx": page_idx,
        "bbox": [40, y0, 560, y1],
        "page_size": PAGE,
        "text": text,
    }


def _candidates_for(user: dict[str, Any]) -> list[dict[str, Any]]:
    if user.get("block_type") != "table":
        return []
    grid = user.get("table_grid_json") or {}
    header_count = int(grid.get("header_row_count") or 0)
    found: list[dict[str, Any]] = []
    for row_index, row in enumerate(grid.get("cells") or []):
        if row_index < header_count:
            continue
        for col_index, cell in enumerate(row):
            text = str(cell.get("text") or "")
            headers = tuple(cell.get("col_headers") or [])
            if not text:
                continue
            rule = _RULES.get((text, headers))
            if rule is None:
                if text in _KNOWN_TEXTS:
                    raise AssertionError(f"unscripted cell {text!r} headers={headers!r}")
                continue
            found.append(
                {
                    "property_name_std": rule["property_name_std"],
                    "property_name_raw": rule["property_name_std"],
                    "grade_raw": None,
                    "value_role": None,
                    "raw_value_str": text,
                    "raw_unit": rule["raw_unit"],
                    "test_standard_raw": None,
                    "condition_state": None,
                    "condition_temp_c": rule.get("condition_temp_c"),
                    "condition_humidity_pct": None,
                    "condition_frequency_hz": None,
                    "condition_thickness_mm": rule.get("condition_thickness_mm"),
                    "condition_load_mpa": rule.get("condition_load_mpa"),
                    "source_row_idx": row_index,
                    "source_col_idx": col_index,
                    "bound_col_header": headers[-1] if headers else None,
                    "bound_footnote_markers": [],
                    "evidence_quote": text,
                    "evidence_page": user.get("page_no") or 1,
                }
            )
    if not found:
        raise AssertionError(f"table produced no scripted cells: {user.get('caption')}")
    return found


def _props(conn: Any, doc_id: str) -> list[dict[str, Any]]:
    return _all(
        conn,
        "SELECT * FROM material_properties WHERE doc_id = %(doc_id)s ORDER BY raw_value_str",
        doc_id=doc_id,
    )


def _outbox_ops(conn: Any, doc_id: str) -> dict[str, set[str]]:
    rows = _all(
        conn,
        """
        SELECT chunk_kind, op_type
        FROM milvus_sync_outbox
        WHERE doc_id = %(doc_id)s
        """,
        doc_id=doc_id,
    )
    grouped = {"parsed_chunk": set(), "property_card": set()}
    for row in rows:
        grouped.setdefault(row["chunk_kind"], set()).add(row["op_type"])
    return grouped


def _one(conn: Any, sql: str, **params: Any) -> dict[str, Any]:
    rows = _all(conn, sql, **params)
    assert len(rows) == 1, rows
    return rows[0]


def _all(conn: Any, sql: str, **params: Any) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute(sql, params)
        return [dict(row) for row in cursor.fetchall()]


def _purge(conn: Any) -> None:
    conn.execute(
        """
        DELETE FROM raw_documents
        WHERE doc_id LIKE %(prefix)s OR revision_group_key LIKE %(prefix)s
        """,
        {"prefix": PREFIX},
    )
    conn.execute(
        """
        DELETE FROM material_grades g
        WHERE g.canonical_grade ILIKE %(marker)s
          AND NOT EXISTS (
            SELECT 1 FROM material_properties p WHERE p.grade_id = g.grade_id
          )
        """,
        {"marker": "%s204-%"},
    )
    conn.execute(
        """
        DELETE FROM entity_aliases
        WHERE alias_text ILIKE %(marker)s OR alias_normalized ILIKE %(marker)s
        """,
        {"marker": "%s204-%"},
    )


def _residue(conn: Any) -> dict[str, int]:
    checks = {
        "docs": """
            SELECT count(*) FROM raw_documents
            WHERE doc_id LIKE %(prefix)s OR revision_group_key LIKE %(prefix)s
        """,
        "blocks": """
            SELECT count(*) FROM parsed_blocks
            WHERE doc_id LIKE %(prefix)s OR block_id LIKE %(prefix)s
        """,
        "props": "SELECT count(*) FROM material_properties WHERE doc_id LIKE %(prefix)s",
        "queue": "SELECT count(*) FROM review_queue WHERE doc_id LIKE %(prefix)s",
        "outbox": "SELECT count(*) FROM milvus_sync_outbox WHERE doc_id LIKE %(prefix)s",
        "grades": """
            SELECT count(*) FROM material_grades
            WHERE canonical_grade ILIKE %(marker)s
        """,
        "aliases": """
            SELECT count(*) FROM entity_aliases
            WHERE alias_text ILIKE %(marker)s
               OR alias_normalized ILIKE %(marker)s
        """,
    }
    params = {"prefix": PREFIX, "marker": "%s204-%"}
    leftover: dict[str, int] = {}
    for name, sql in checks.items():
        count = int(conn.execute(sql, params).fetchone()[0])
        if count:
            leftover[name] = count
    return leftover
