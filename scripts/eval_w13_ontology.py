"""Reproducible end-to-end verification for the W13 commercial ontology benchmark.

Supports pure offline verification (``--mode offline``, default) and optional
PostgreSQL transaction-rollback verification (``--mode pg-rollback``) that
hard-refuses the frozen ``polymer_kb`` v1 database and leaves zero residual rows.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx
from psycopg.conninfo import conninfo_to_dict

from polymer_kb.domain.families import POLYMER_FAMILIES, infer_polymer_family
from polymer_kb.domain.properties import (
    PROPERTY_VOCABULARY,
    UnsupportedUnitError,
    normalize_property_value,
)
from polymer_kb.domain.standards import normalize_test_standard
from polymer_kb.query.models import MultiPropertyFilterQuery, PropertyPredicate
from polymer_kb.query.pg_gate import execute_pg_gate
from polymer_kb.query.router import (
    StructuredParseError,
    parse_structured_query,
    route_query,
)
from polymer_kb.sync.property_card import (
    _CATEGORY_ZH_LABELS,
    PROPERTY_ZH_LABELS,
    build_v2_property_card_chunks,
    render_v2_property_card_line,
)

WAVE12_FAMILIES: tuple[str, ...] = (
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
)

WAVE12_PROPERTIES: tuple[str, ...] = (
    "melt_flow_rate",
    "limiting_oxygen_index",
    "comparative_tracking_index",
    "glow_wire_ignition_temp",
    "glow_wire_flammability_index",
    "vicat_softening_temp",
    "flexural_strain",
    "compressive_strength",
    "dissipation_factor",
)

DEFAULT_DATASET = (
    Path(__file__).resolve().parent.parent
    / "data"
    / "eval"
    / "w13_commercial_ontology_benchmark.jsonl"
)
logger = logging.getLogger(__name__)
FROZEN_V1_DB_NAME = "polymer_kb"
RESIDUE_CHECK_TABLES = (
    "raw_documents",
    "material_grades",
    "material_properties",
    "milvus_sync_outbox",
)
REQUIRED_FIELDS = (
    "id",
    "polymer_family",
    "grade",
    "manufacturer",
    "property_name_std",
    "raw_value_str",
    "raw_unit",
    "test_standard_raw",
    "expected_standard_family",
    "expected_si_lower",
    "expected_si_unit",
    "expect_reject",
    "query_zh",
    "query_en",
    "expected_mode",
)


def load_benchmark(path: Path = DEFAULT_DATASET) -> list[dict[str, Any]]:
    """Read benchmark records from JSONL."""

    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            item = json.loads(stripped)
            missing = [k for k in REQUIRED_FIELDS if k not in item]
            if missing:
                raise ValueError(f"Line {line_no} missing required fields: {missing}")
            rows.append(item)
    return rows


def assert_not_frozen_v1(database_url: str) -> str:
    """Reject connections targeting the frozen ``polymer_kb`` v1 database.

    Uses libpq ``conninfo_to_dict`` so URI variants (percent-encoding, trailing
    slashes, uppercase) and key/value libpq DSNs cannot bypass the guard.
    """

    if not isinstance(database_url, str) or not database_url.strip():
        raise ValueError("database_url must not be empty")
    try:
        info = conninfo_to_dict(database_url)
    except Exception as exc:
        raise ValueError(f"invalid database_url / DSN: {exc}") from exc
    raw_dbname = info.get("dbname")
    if not isinstance(raw_dbname, str) or not raw_dbname.strip():
        raise ValueError("database_url must include a target dbname")
    decoded = unquote(raw_dbname).strip().rstrip("/")
    if not decoded:
        raise ValueError("database_url must include a non-empty target dbname")
    if decoded.lower() == FROZEN_V1_DB_NAME:
        raise ValueError(
            f"Refusing to run pg-rollback against frozen v1 database {decoded!r}; "
            "use an isolated live DB such as polymer_kb_stress100"
        )
    return decoded


def _default_stress100_url() -> str:
    from polymer_kb.config import get_settings

    parts = urlsplit(get_settings().database_url)
    return urlunsplit((parts.scheme, parts.netloc, "/polymer_kb_stress100", parts.query, parts.fragment))


def _table_counts(conn: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in RESIDUE_CHECK_TABLES:
        counts[table] = int(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0])
    return counts


def _close_enough(actual: float | None, expected: float | None, tol: float = 1e-2) -> bool:
    if actual is None or expected is None:
        return actual is None and expected is None
    return math.isclose(actual, expected, rel_tol=1e-4, abs_tol=tol)


def run_offline_eval(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Run ontology, normalization, routing, and property-card checks offline."""

    failures: list[dict[str, Any]] = []

    missing_fams = sorted(set(WAVE12_FAMILIES) - set(POLYMER_FAMILIES))
    missing_props = sorted(set(WAVE12_PROPERTIES) - set(PROPERTY_VOCABULARY))
    if missing_fams:
        failures.append({"id": "ONTOLOGY", "stage": "families", "error": f"missing: {missing_fams}"})
    if missing_props:
        failures.append(
            {"id": "ONTOLOGY", "stage": "properties", "error": f"missing: {missing_props}"}
        )

    seen_families: set[str] = set()
    seen_props: set[str] = set()
    seen_std_prefixes: set[str] = set()
    reject_passed = 0
    reject_total = 0
    norm_passed = 0
    route_zh_passed = 0
    route_en_passed = 0
    parse_unsupported_count = 0
    cards_passed = 0
    cards_total = 0

    for rec in rows:
        rid = str(rec["id"])
        fam = str(rec["polymer_family"])
        grade = str(rec["grade"])
        prop = str(rec["property_name_std"])
        raw_val = str(rec["raw_value_str"])
        raw_unit = rec["raw_unit"]
        std_raw = str(rec["test_standard_raw"])
        expect_std_fam = str(rec["expected_standard_family"])
        expect_si_lower = rec["expected_si_lower"]
        expect_si_unit = rec["expected_si_unit"]
        expect_reject = bool(rec["expect_reject"])
        query_zh = str(rec["query_zh"])
        query_en = str(rec["query_en"])
        expect_mode = str(rec["expected_mode"])

        seen_families.add(fam)
        seen_props.add(prop)

        # 1. Family classification check
        inferred = infer_polymer_family(f"{fam} {grade} TDS")
        if inferred != fam:
            failures.append(
                {
                    "id": rid,
                    "stage": "infer_polymer_family",
                    "expected": fam,
                    "actual": inferred,
                }
            )

        # 2. Test standard normalization check
        norm_std = normalize_test_standard(std_raw)
        if norm_std.family != expect_std_fam:
            failures.append(
                {
                    "id": rid,
                    "stage": "normalize_test_standard",
                    "raw": std_raw,
                    "expected": expect_std_fam,
                    "actual": norm_std.family,
                }
            )
        if norm_std.family:
            prefix = norm_std.family.split()[0]
            seen_std_prefixes.add(prefix)

        # 3. Value & unit normalization check
        if expect_reject:
            reject_total += 1
            rejected = False
            try:
                res = normalize_property_value(prop, raw_val, raw_unit)
                if not res.ok:
                    rejected = True
            except UnsupportedUnitError:
                rejected = True
            if rejected:
                reject_passed += 1
            else:
                failures.append(
                    {
                        "id": rid,
                        "stage": "expect_reject",
                        "error": f"{prop} {raw_val} {raw_unit!r} was unexpectedly accepted",
                    }
                )
        else:
            try:
                res = normalize_property_value(prop, raw_val, raw_unit)
            except Exception as exc:  # noqa: BLE001
                failures.append(
                    {
                        "id": rid,
                        "stage": "normalize_property_value",
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
                res = None
            if res is not None:
                if not res.ok:
                    failures.append(
                        {
                            "id": rid,
                            "stage": "normalize_property_value",
                            "error": res.failure_reason or res.failure_code,
                        }
                    )
                elif res.si_unit != expect_si_unit or not _close_enough(
                    res.si_lower,
                    None if expect_si_lower is None else float(expect_si_lower),
                ):
                    failures.append(
                        {
                            "id": rid,
                            "stage": "normalize_property_value",
                            "expected": {"si_lower": expect_si_lower, "si_unit": expect_si_unit},
                            "actual": {"si_lower": res.si_lower, "si_unit": res.si_unit},
                        }
                    )
                else:
                    norm_passed += 1

        # 4. Bilingual query routing & no unsupported_polymer_family check
        for lang, q_text in (("zh", query_zh), ("en", query_en)):
            decision = route_query(q_text)
            if decision.mode != expect_mode:
                failures.append(
                    {
                        "id": rid,
                        "stage": f"route_query_{lang}",
                        "query": q_text,
                        "expected": expect_mode,
                        "actual": decision.mode,
                        "reasons": list(decision.trigger_reasons),
                    }
                )
            else:
                if lang == "zh":
                    route_zh_passed += 1
                else:
                    route_en_passed += 1

            try:
                parsed = parse_structured_query(q_text)
                if parsed.polymer_family is not None and parsed.polymer_family != fam:
                    failures.append(
                        {
                            "id": rid,
                            "stage": f"parse_family_{lang}",
                            "query": q_text,
                            "expected": fam,
                            "actual": parsed.polymer_family,
                        }
                    )
            except StructuredParseError as exc:
                if "unsupported_polymer_family" in str(exc):
                    parse_unsupported_count += 1
                    failures.append(
                        {
                            "id": rid,
                            "stage": f"parse_unsupported_family_{lang}",
                            "query": q_text,
                            "error": str(exc),
                        }
                    )
                else:
                    failures.append(
                        {
                            "id": rid,
                            "stage": f"parse_structured_query_{lang}",
                            "query": q_text,
                            "error": str(exc),
                        }
                    )

        # 5. V2 property card rendering & Processing category check
        if not expect_reject and res is not None and res.ok:
            cards_total += 1
            spec = PROPERTY_VOCABULARY[prop]
            card_row = {
                "property_name_std": prop,
                "property_category": spec.category,
                "raw_value_str": raw_val,
                "raw_unit": raw_unit,
                "value_relation": res.value_relation,
                "si_lower": res.si_lower,
                "si_upper": res.si_upper,
                "si_unit": res.si_unit,
                "enum_value_std": res.enum_value_std,
                "value_role": "typical",
                "review_status": "auto_approved",
                "conflict_group_id": None,
                "is_latest_revision": True,
                "test_standard_raw": std_raw,
                "test_standard_family": norm_std.family,
                "specimen_code": norm_std.specimen_code,
                "condition_state": "dry",
                "condition_temp_c": 23.0,
                "evidence_page": 1,
                "trust_level": "model_extracted",
            }
            line = render_v2_property_card_line(card_row)
            zh_label = PROPERTY_ZH_LABELS.get(prop, "")
            chunks = build_v2_property_card_chunks(
                [card_row],
                grade_id=f"g_{rid.lower()}",
                canonical_grade=grade,
                doc_id=f"doc_{rid.lower()}",
                polymer_family=fam,
                manufacturer=str(rec["manufacturer"]),
            )
            cat_zh = _CATEGORY_ZH_LABELS.get(spec.category, "")
            card_ok = True
            if not zh_label or zh_label not in line:
                card_ok = False
                failures.append(
                    {
                        "id": rid,
                        "stage": "property_card_zh_label",
                        "expected": zh_label,
                        "line": line,
                    }
                )
            if "N/A" in line:
                card_ok = False
                failures.append(
                    {"id": rid, "stage": "property_card_no_na", "line": line}
                )
            if not chunks or (cat_zh and cat_zh not in chunks[0].header_context):
                card_ok = False
                failures.append(
                    {
                        "id": rid,
                        "stage": "property_card_category",
                        "expected_category": spec.category,
                        "expected_zh": cat_zh,
                        "header": chunks[0].header_context if chunks else None,
                    }
                )
            if card_ok:
                cards_passed += 1

    uncovered_fams = sorted(set(WAVE12_FAMILIES) - seen_families)
    uncovered_props = sorted(set(WAVE12_PROPERTIES) - seen_props)
    if uncovered_fams:
        failures.append(
            {"id": "COVERAGE", "stage": "benchmark_families", "missing": uncovered_fams}
        )
    if uncovered_props:
        failures.append(
            {"id": "COVERAGE", "stage": "benchmark_properties", "missing": uncovered_props}
        )

    return {
        "mode": "offline",
        "ok": len(failures) == 0,
        "total_records": len(rows),
        "total_polymer_families": len(POLYMER_FAMILIES),
        "total_properties": len(PROPERTY_VOCABULARY),
        "wave12_families_covered": len(set(WAVE12_FAMILIES) & seen_families),
        "wave12_families_required": len(WAVE12_FAMILIES),
        "wave12_properties_covered": len(set(WAVE12_PROPERTIES) & seen_props),
        "wave12_properties_required": len(WAVE12_PROPERTIES),
        "standard_prefixes_covered": sorted(seen_std_prefixes),
        "norm_passed": norm_passed,
        "norm_total": len(rows) - reject_total,
        "reject_passed": reject_passed,
        "reject_total": reject_total,
        "route_zh_passed": route_zh_passed,
        "route_en_passed": route_en_passed,
        "parse_unsupported_family_errors": parse_unsupported_count,
        "cards_passed": cards_passed,
        "cards_total": cards_total,
        "failure_count": len(failures),
        "failures": failures,
    }


def _condition_cell_text(prop: str) -> str:
    if prop == "melt_flow_rate":
        return "230 °C, 2.16 kg"
    if prop == "dissipation_factor":
        return "23 °C, 1 MHz"
    return "23 °C"


def _build_mineru_table_html(records: list[dict[str, Any]]) -> str:
    head = "<th>Property</th><th>Typical (Dry, 23 °C)</th><th>Unit</th><th>Standard</th><th>Condition</th>"
    body = "".join(
        "<tr>"
        f"<td>{rec['property_name_std']}</td>"
        f"<td>{rec['raw_value_str']}</td>"
        f"<td>{rec['raw_unit']}</td>"
        f"<td>{rec['test_standard_raw']}</td>"
        f"<td>{_condition_cell_text(str(rec['property_name_std']))}</td>"
        "</tr>"
        for rec in records
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


class _ScriptedNoopDashScope:
    """Offline mock transport matching the MinerU table rows without network IO."""

    def __init__(self, rows_by_prop_and_val: dict[tuple[str, str], dict[str, Any]]) -> None:
        self._lookup = rows_by_prop_and_val

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        user = json.loads(body["messages"][1]["content"])
        candidates: list[dict[str, Any]] = []
        if user.get("block_type") == "table":
            grid = user.get("table_grid_json") or {}
            header_rows = int(grid.get("header_row_count") or 0)
            for r_idx, row in enumerate(grid.get("cells") or []):
                if r_idx < header_rows or len(row) < 4:
                    continue
                prop = str(row[0].get("text") or "").strip()
                val = str(row[1].get("text") or "").strip()
                rec = self._lookup.get((prop, val))
                if rec is None:
                    continue
                cond_temp = 230.0 if prop == "melt_flow_rate" else 23.0
                cond_freq = 1e6 if prop == "dissipation_factor" else None
                cond_load_kg = 2.16 if prop == "melt_flow_rate" else None
                cond_extra = {"load_kg": cond_load_kg} if cond_load_kg is not None else {}
                candidates.append(
                    {
                        "property_name_std": prop,
                        "property_name_raw": prop,
                        "grade_raw": None,
                        "value_role": "typical",
                        "raw_value_str": val,
                        "raw_unit": rec["raw_unit"],
                        "test_standard_raw": rec["test_standard_raw"],
                        "condition_state": "dry",
                        "condition_temp_c": cond_temp,
                        "condition_humidity_pct": None,
                        "condition_frequency_hz": cond_freq,
                        "condition_thickness_mm": None,
                        "condition_load_mpa": None,
                        "condition_extra_json": cond_extra,
                        "source_row_idx": r_idx,
                        "source_col_idx": 1,
                        "bound_col_header": "Typical (Dry, 23 °C)",
                        "bound_footnote_markers": [],
                        "evidence_quote": val,
                        "evidence_page": 1,
                    }
                )
        content = json.dumps({"candidates": candidates}, ensure_ascii=False)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"role": "assistant", "content": content}}]},
        )


def run_pg_rollback_eval(
    rows: list[dict[str, Any]],
    database_url: str,
    cache_dir: Path,
) -> dict[str, Any]:
    """Ingest synthetic MinerU TDS tables inside one rolled-back transaction."""

    from polymer_kb.clients.dashscope import DashScopeClient
    from polymer_kb.db.connection import connect
    from polymer_kb.ingestion.pipeline import DocumentMetadata, ingest_mineru_payload

    db_name = assert_not_frozen_v1(database_url)
    positive_rows = [rec for rec in rows if not rec["expect_reject"]]
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for rec in positive_rows:
        grouped[(rec["polymer_family"], rec["grade"], rec["manufacturer"])].append(rec)

    failures: list[dict[str, Any]] = []
    docs_ingested = 0
    gate_passed = 0
    counts_before: dict[str, int] = {}
    counts_after: dict[str, int] = {}

    with connect(database_url) as count_conn:
        actual_db = str(count_conn.execute("SELECT current_database()").fetchone()[0]).strip()
        if actual_db.lower() == FROZEN_V1_DB_NAME:
            raise ValueError(
                f"Refusing to run pg-rollback against frozen v1 database {actual_db!r}"
            )
        counts_before = _table_counts(count_conn)

    with connect(database_url) as conn:
        try:
            actual_db = str(conn.execute("SELECT current_database()").fetchone()[0]).strip()
            if actual_db.lower() == FROZEN_V1_DB_NAME:
                raise ValueError(
                    f"Refusing to run pg-rollback against frozen v1 database {actual_db!r}"
                )
            for (fam, grade, manufacturer), group_rows in sorted(grouped.items()):
                doc_id = f"w13-eval-{fam.lower()}"
                html = _build_mineru_table_html(group_rows)
                payload = [
                    {
                        "type": "table",
                        "page_idx": 0,
                        "bbox": [40, 80, 560, 420],
                        "page_size": [595, 842],
                        "table_body": html,
                        "table_caption": [f"Table 1. {fam} {grade} Typical Properties"],
                    }
                ]
                metadata = DocumentMetadata(
                    doc_id=doc_id,
                    doc_type="TDS",
                    polymer_family=fam,  # type: ignore[arg-type]
                    manufacturer=manufacturer,
                    primary_canonical_grade=grade,
                    file_name=f"{doc_id}.pdf",
                    scope_tag="public",
                )
                lookup = {
                    (str(r["property_name_std"]), str(r["raw_value_str"])): r
                    for r in group_rows
                }
                mock = _ScriptedNoopDashScope(lookup)
                with DashScopeClient(
                    cache_dir,
                    api_key="test-w13-offline-dashscope-key-000",
                    transport=httpx.MockTransport(mock.handler),
                ) as dashscope:
                    ingest_mineru_payload(
                        conn,
                        payload,
                        metadata,
                        dashscope_client=dashscope,
                        enable_headerless_table_merge=False,
                        extract_text_blocks="none",
                    )
                docs_ingested += 1

            for rec in positive_rows:
                rid = str(rec["id"])
                prop = str(rec["property_name_std"])
                fam = str(rec["polymer_family"])
                grade = str(rec["grade"])
                expect_si_lower = float(rec["expected_si_lower"])
                expect_si_unit = str(rec["expected_si_unit"])
                expect_std_fam = str(rec["expected_standard_family"])

                q = MultiPropertyFilterQuery(
                    polymer_family=fam,
                    grade_filter=[grade],
                    predicates=[
                        PropertyPredicate(
                            property_name_std=prop,
                            comparator="eq",
                            value_si=expect_si_lower,
                            test_standard_family=expect_std_fam,
                            condition_state="dry",
                            condition_temp_c=230.0 if prop == "melt_flow_rate" else 23.0,
                            condition_frequency_hz=(
                                1e6 if prop == "dissipation_factor" else None
                            ),
                        )
                    ],
                )
                gated = execute_pg_gate(q, conn=conn)
                if gated.abstained or not gated.rows:
                    diag = conn.execute(
                        """
                        SELECT review_status, value_role, verifier_report_json
                        FROM material_properties
                        WHERE doc_id = %(doc_id)s
                          AND property_name_std = %(prop)s
                          AND raw_value_str = %(raw_val)s
                        LIMIT 1
                        """,
                        {
                            "doc_id": f"w13-eval-{fam.lower()}",
                            "prop": prop,
                            "raw_val": str(rec["raw_value_str"]),
                        },
                    ).fetchone()
                    extra: dict[str, Any] = {}
                    if diag is not None:
                        report_json = diag[2] or {}
                        extra = {
                            "review_status": diag[0],
                            "value_role": diag[1],
                            "reason_codes": report_json.get("reason_codes", []),
                        }
                    failures.append(
                        {
                            "id": rid,
                            "stage": "pg_gate",
                            "error": f"abstained={gated.abstained} reason={gated.abstention_reason}",
                            **extra,
                        }
                    )
                    continue
                matched = any(
                    r.polymer_family == fam
                    and r.si_unit == expect_si_unit
                    and _close_enough(r.si_lower, expect_si_lower)
                    and r.conditions.test_standard_family == expect_std_fam
                    for r in gated.rows
                )
                if matched:
                    gate_passed += 1
                else:
                    failures.append(
                        {
                            "id": rid,
                            "stage": "pg_gate_match",
                            "expected": {
                                "si_lower": expect_si_lower,
                                "si_unit": expect_si_unit,
                                "test_standard_family": expect_std_fam,
                            },
                            "actual": [
                                {
                                    "si_lower": r.si_lower,
                                    "si_unit": r.si_unit,
                                    "test_standard_family": r.conditions.test_standard_family,
                                }
                                for r in gated.rows
                            ],
                        }
                    )
        finally:
            try:
                conn.rollback()
            except Exception:
                logger.exception("Failed to roll back pg-rollback evaluation transaction")

    with connect(database_url) as count_conn:
        counts_after = _table_counts(count_conn)

    if counts_before != counts_after:
        failures.append(
            {
                "id": "ROLLBACK",
                "stage": "residue_check",
                "counts_before": counts_before,
                "counts_after": counts_after,
            }
        )

    docs_before = counts_before.get("raw_documents", -1)
    docs_after = counts_after.get("raw_documents", -1)
    return {
        "mode": "pg-rollback",
        "database_name": db_name,
        "ok": len(failures) == 0,
        "docs_ingested_in_txn": docs_ingested,
        "gate_passed": gate_passed,
        "gate_total": len(positive_rows),
        "counts_before": counts_before,
        "counts_after": counts_after,
        "docs_before": docs_before,
        "docs_after": docs_after,
        "rolled_back_cleanly": counts_before == counts_after,
        "failure_count": len(failures),
        "failures": failures,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Evaluate W13 commercial ontology benchmark offline or via PG rollback.",
    )
    parser.add_argument(
        "--mode",
        choices=("offline", "pg-rollback"),
        default="offline",
        help="Verification mode (default: offline).",
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET,
        help="Path to w13_commercial_ontology_benchmark.jsonl.",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="PostgreSQL URL for --mode pg-rollback (frozen polymer_kb v1 is refused).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON report to stdout.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    import tempfile

    args = _parse_args(argv)
    rows = load_benchmark(args.dataset)
    report: dict[str, Any]
    if args.mode == "offline":
        report = run_offline_eval(rows)
    else:
        db_url = args.database_url or _default_stress100_url()
        try:
            assert_not_frozen_v1(db_url)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        offline_report = run_offline_eval(rows)
        with tempfile.TemporaryDirectory(prefix="w13_eval_cache_") as tmp_dir:
            pg_report = run_pg_rollback_eval(rows, db_url, Path(tmp_dir))
        report = {
            "mode": "pg-rollback",
            "ok": offline_report["ok"] and pg_report["ok"],
            "offline": offline_report,
            "pg_rollback": pg_report,
        }

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        if args.mode == "offline":
            print(
                f"[W13 offline] ok={report['ok']} records={report['total_records']} "
                f"families={report['wave12_families_covered']}/{report['wave12_families_required']} "
                f"(total {report['total_polymer_families']}) "
                f"props={report['wave12_properties_covered']}/{report['wave12_properties_required']} "
                f"(total {report['total_properties']}) "
                f"norm={report['norm_passed']}/{report['norm_total']} "
                f"reject={report['reject_passed']}/{report['reject_total']} "
                f"route_zh={report['route_zh_passed']}/{report['total_records']} "
                f"route_en={report['route_en_passed']}/{report['total_records']} "
                f"cards={report['cards_passed']}/{report['cards_total']} "
                f"failures={report['failure_count']}"
            )
            if report["failures"]:
                for item in report["failures"]:
                    print(f"  FAIL: {json.dumps(item, ensure_ascii=False)}")
        else:
            pg = report["pg_rollback"]
            off = report["offline"]
            print(
                f"[W13 pg-rollback] ok={report['ok']} db={pg['database_name']} "
                f"offline_failures={off['failure_count']} "
                f"docs_in_txn={pg['docs_ingested_in_txn']} "
                f"gate={pg['gate_passed']}/{pg['gate_total']} "
                f"docs_before={pg['docs_before']} docs_after={pg['docs_after']} "
                f"rolled_back_cleanly={pg['rolled_back_cleanly']} "
                f"pg_failures={pg['failure_count']}"
            )
            for item in off["failures"] + pg["failures"]:
                print(f"  FAIL: {json.dumps(item, ensure_ascii=False)}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
