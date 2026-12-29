"""Idempotent live-DB cleanup CLI for legacy commercial TDS dirty rows.

Safely retires legacy ``approved`` / ``auto_approved`` rows that should never
have been admitted without editing ``material_properties`` via raw SQL:
1. ``review_status IN ('approved', 'auto_approved')`` rows whose
   ``verifier_report_json`` contains ``condition_state_header_mismatch`` OR
   whose linked ``review_queue.reason_code`` contains
   ``condition_state_header_mismatch``.
2. ``review_status IN ('approved', 'auto_approved')`` rows linked to dirty
   grade names matching ``--dirty-grade-regex`` (default:
   ``(?:^\\s*%\\s*H@L\\b|^\\s*\\d+(?:\\.\\d+)?\\s*wt\\.?%\\s*$)``).

Every mutation goes through ``polymer_kb.ingestion.review_cli.reject_property``
so conflict partition reconciliation and ``milvus_sync_outbox`` enqueueing stay
transactional and idempotent (rerunning after ``--apply`` finds 0 active rows).

Safety guardrails:
- Reuses ``extract_db_name_from_url`` and ``assert_not_frozen_database`` from
  ``ingest_commercial_tds_batch.py`` and additionally blocks protected baseline
  databases (``polymer_kb``, ``polymer_kb_stress100``).
- Defaults to ``--dry-run``; explicit ``--apply`` is required to mutate PostgreSQL.
- Default JSON report path is under ``D:\\polymer-kb-backups`` (never C drive).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

PROTECTED_BASELINE_DATABASES: frozenset[str] = frozenset(
    {"polymer_kb", "polymer_kb_stress100"}
)
DEFAULT_DIRTY_GRADE_REGEX = r"(?:^\s*%\s*H@L\b|^\s*\d+(?:\.\d+)?\s*wt\.?%\s*$)"
DEFAULT_BACKUP_DIR = Path(r"D:\polymer-kb-backups")
TARGET_REASON_CODE = "condition_state_header_mismatch"
DEFAULT_REVIEWER_NOTE = "[w20-cleanup] legacy dirty row auto-rejected for re-verification"


def _load_batch_helpers() -> Any:
    """Import sibling ``ingest_commercial_tds_batch`` regardless of CWD/sys.path."""

    try:
        import ingest_commercial_tds_batch as mod  # type: ignore[import-not-found]

        return mod
    except ImportError:
        sibling = Path(__file__).resolve().with_name("ingest_commercial_tds_batch.py")
        spec = importlib.util.spec_from_file_location(
            "_ingest_commercial_tds_batch_helpers", sibling
        )
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Unable to load helper module: {sibling}") from None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        return mod


_BATCH_HELPERS = _load_batch_helpers()
extract_db_name_from_url = _BATCH_HELPERS.extract_db_name_from_url
assert_not_frozen_database = _BATCH_HELPERS.assert_not_frozen_database
redact_database_url = _BATCH_HELPERS.redact_database_url


def assert_not_protected_database(db_name: str, *, context: str) -> None:
    """Fail closed when targeting frozen or protected baseline databases."""

    assert_not_frozen_database(db_name, allow_frozen_v1=False, context=context)
    normalized = (db_name or "").strip().lower()
    if normalized in PROTECTED_BASELINE_DATABASES:
        raise ValueError(
            f"Refusing to run cleanup against protected baseline database {normalized!r} "
            f"({context}). Target a commercial/isolated database instead."
        )


def _default_report_path() -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return DEFAULT_BACKUP_DIR / f"cleanup_commercial_legacy_rows_{stamp}.json"


def _resolve_target_database(
    *,
    database_url: str | None,
    pg_db: str | None,
) -> tuple[str | None, str]:
    if database_url and pg_db:
        raise ValueError("Pass either --database-url or --pg-db, not both.")
    if database_url:
        cleaned = database_url.strip()
        return cleaned, extract_db_name_from_url(cleaned)
    if pg_db:
        cleaned_db = pg_db.strip()
        if not cleaned_db or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_]*", cleaned_db):
            raise ValueError(f"Invalid --pg-db identifier: {pg_db!r}")
        from polymer_kb.config import get_settings

        cfg = get_settings()
        user = quote_plus(cfg.pg_user)
        pw = quote_plus(cfg.pg_password)
        url = f"postgresql://{user}:{pw}@{cfg.pg_host}:{cfg.pg_port}/{cleaned_db}"
        return url, cleaned_db.lower()
    from polymer_kb.config import get_settings

    cfg = get_settings()
    return cfg.database_url, cfg.pg_database.strip().lower()


def _extract_reason_tokens(value: Any, out: set[str]) -> None:
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                parsed = None
            if isinstance(parsed, list):
                for item in parsed:
                    _extract_reason_tokens(item, out)
                return
        for part in re.split(r"[,;|\s]+", stripped):
            tok = part.strip().lower()
            if tok:
                out.add(tok)
        return
    if isinstance(value, (list, tuple, set)):
        for item in value:
            _extract_reason_tokens(item, out)


def verifier_report_has_reason(verifier_report_json: Any, target_code: str) -> bool:
    """Return True when ``verifier_report_json`` contains ``target_code``."""

    target = target_code.strip().lower()
    report: dict[str, Any] | None = None
    if isinstance(verifier_report_json, Mapping):
        report = dict(verifier_report_json)
    elif isinstance(verifier_report_json, str) and verifier_report_json.strip():
        try:
            parsed = json.loads(verifier_report_json)
        except (json.JSONDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            report = parsed
    if report is None:
        return False

    tokens: set[str] = set()
    _extract_reason_tokens(report.get("reason_codes"), tokens)
    checks = report.get("checks")
    if isinstance(checks, Mapping):
        for entry in checks.values():
            if isinstance(entry, Mapping):
                _extract_reason_tokens(entry.get("reasons"), tokens)
    return target in tokens


def _row_dict(row: Any, keys: Sequence[str]) -> dict[str, Any]:
    if isinstance(row, Mapping):
        return {k: row.get(k) for k in keys}
    return {k: row[idx] if idx < len(row) else None for idx, k in enumerate(keys)}


def discover_legacy_targets(
    conn: Any,
    *,
    dirty_grade_regex: str = DEFAULT_DIRTY_GRADE_REGEX,
    target_reason_code: str = TARGET_REASON_CODE,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return ``(property_targets, dirty_grade_candidates)`` for searchable legacy rows.

    Scans both ``approved`` and ``auto_approved`` rows. Read-only query; never
    mutates the database.
    """

    compiled_grade_re = re.compile(dirty_grade_regex, re.IGNORECASE)
    reason_lower = target_reason_code.strip().lower()

    prop_keys = (
        "prop_id",
        "doc_id",
        "grade_id",
        "canonical_grade",
        "property_name_std",
        "review_status",
        "verifier_report_json",
        "queue_reason_code",
    )
    targets_by_id: dict[str, dict[str, Any]] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                mp.prop_id,
                mp.doc_id,
                mp.grade_id,
                mg.canonical_grade,
                mp.property_name_std,
                mp.review_status,
                mp.verifier_report_json,
                q.reason_code AS queue_reason_code
            FROM material_properties mp
            LEFT JOIN material_grades mg ON mg.grade_id = mp.grade_id
            LEFT JOIN review_queue q ON q.prop_id = mp.prop_id
            WHERE mp.review_status IN ('approved', 'auto_approved')
            ORDER BY mp.prop_id ASC
            """
        )
        for raw in cur.fetchall() or []:
            row = _row_dict(raw, prop_keys)
            prop_id = str(row.get("prop_id") or "").strip()
            if not prop_id:
                continue
            review_status = str(row.get("review_status") or "").strip().lower()
            reasons: list[str] = []
            if review_status == "approved":
                if verifier_report_has_reason(row.get("verifier_report_json"), reason_lower):
                    reasons.append(f"verifier_report:{reason_lower}")
                q_tokens: set[str] = set()
                _extract_reason_tokens(row.get("queue_reason_code"), q_tokens)
                if reason_lower in q_tokens:
                    reasons.append(f"review_queue:{reason_lower}")
            canonical_grade = str(row.get("canonical_grade") or "")
            if canonical_grade and compiled_grade_re.search(canonical_grade):
                reasons.append("dirty_grade_pattern")
            if not reasons:
                continue
            existing = targets_by_id.get(prop_id)
            if existing is None:
                targets_by_id[prop_id] = {
                    "prop_id": prop_id,
                    "doc_id": str(row.get("doc_id") or ""),
                    "grade_id": str(row.get("grade_id") or ""),
                    "canonical_grade": canonical_grade,
                    "property_name_std": str(row.get("property_name_std") or ""),
                    "match_reasons": sorted(set(reasons)),
                }
            else:
                merged = set(existing["match_reasons"]) | set(reasons)
                existing["match_reasons"] = sorted(merged)

    grade_keys = ("grade_id", "canonical_grade", "polymer_family")
    dirty_grades: list[dict[str, Any]] = []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT grade_id, canonical_grade, polymer_family
            FROM material_grades
            ORDER BY grade_id ASC
            """
        )
        for raw in cur.fetchall() or []:
            grow = _row_dict(raw, grade_keys)
            canonical = str(grow.get("canonical_grade") or "")
            if canonical and compiled_grade_re.search(canonical):
                dirty_grades.append(
                    {
                        "grade_id": str(grow.get("grade_id") or ""),
                        "canonical_grade": canonical,
                        "polymer_family": str(grow.get("polymer_family") or ""),
                    }
                )

    return list(targets_by_id.values()), dirty_grades


def _list_grade_fk_references(conn: Any) -> list[tuple[str, str]]:
    """Discover ``(table_name, column_name)`` FKs referencing ``material_grades``."""

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                c.conrelid::regclass::text AS table_name,
                a.attname AS column_name
            FROM pg_constraint c
            JOIN pg_class target ON target.oid = c.confrelid
            JOIN pg_attribute a
              ON a.attrelid = c.conrelid
             AND a.attnum = ANY(c.conkey)
            WHERE c.contype = 'f'
              AND target.relname = 'material_grades'
              AND target.relnamespace = current_schema()::regnamespace
              AND pg_table_is_visible(target.oid)
            ORDER BY table_name, column_name
            """
        )
        rows = cur.fetchall() or []
    refs: list[tuple[str, str]] = []
    for raw in rows:
        item = _row_dict(raw, ("table_name", "column_name"))
        tbl = str(item.get("table_name") or "").strip()
        col = str(item.get("column_name") or "").strip()
        if tbl and col:
            refs.append((tbl, col))
    return refs


def _quote_ident_path(table_name: str) -> str:
    parts = [p.strip().strip('"') for p in table_name.split(".") if p.strip()]
    if not parts or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", p) for p in parts):
        raise ValueError(f"Unsafe SQL identifier: {table_name!r}")
    return ".".join(f'"{p}"' for p in parts)


def prune_orphan_dirty_grades(
    conn: Any,
    dirty_grades: Sequence[Mapping[str, Any]],
    *,
    apply: bool,
) -> dict[str, Any]:
    """Delete dirty ``material_grades`` rows only when ZERO FK references exist."""

    if not dirty_grades:
        return {"checked": 0, "orphan_grade_ids": [], "pruned_grade_ids": [], "skipped": []}

    fk_refs = _list_grade_fk_references(conn)
    orphan_ids: list[str] = []
    pruned_ids: list[str] = []
    skipped: list[dict[str, Any]] = []

    for grade in dirty_grades:
        grade_id = str(grade.get("grade_id") or "").strip()
        if not grade_id:
            continue
        blocking_refs: list[str] = []
        with conn.cursor() as cur:
            for tbl, col in fk_refs:
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", col):
                    raise ValueError(f"Unsafe SQL column identifier: {col!r}")
                quoted_tbl = _quote_ident_path(tbl)
                cur.execute(
                    f'SELECT 1 FROM {quoted_tbl} WHERE "{col}" = %s LIMIT 1',
                    (grade_id,),
                )
                if cur.fetchone() is not None:
                    blocking_refs.append(f"{tbl}.{col}")
        if blocking_refs:
            skipped.append({"grade_id": grade_id, "blocking_refs": blocking_refs})
            continue
        orphan_ids.append(grade_id)
        if apply:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM material_grades WHERE grade_id = %s",
                    (grade_id,),
                )
                rc = getattr(cur, "rowcount", 0)
                if isinstance(rc, int) and rc > 0:
                    pruned_ids.append(grade_id)

    return {
        "checked": len(dirty_grades),
        "orphan_grade_ids": orphan_ids,
        "pruned_grade_ids": pruned_ids,
        "skipped": skipped,
    }


def apply_cleanup(
    conn: Any,
    targets: Sequence[Mapping[str, Any]],
    *,
    reviewer_note: str = DEFAULT_REVIEWER_NOTE,
    reject_fn: Any | None = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    """Reject target properties via ``review_cli.reject_property`` (no raw UPDATE)."""

    if reject_fn is None:
        from polymer_kb.ingestion.review_cli import reject_property as reject_fn

    rejected: list[dict[str, Any]] = []
    touched_doc_ids: set[str] = set()
    for item in targets:
        prop_id = str(item["prop_id"])
        doc_id = str(item.get("doc_id") or "").strip()
        reasons = ",".join(item.get("match_reasons") or [])
        note = f"{reviewer_note} ({reasons})" if reasons else reviewer_note
        res = reject_fn(conn, prop_id, reviewer_note=note)
        if doc_id:
            touched_doc_ids.add(doc_id)
        summary = getattr(res, "summary", None)
        for card in getattr(summary, "touched_cards", None) or ():
            if (
                isinstance(card, (tuple, list))
                and len(card) >= 2
                and isinstance(card[1], str)
                and card[1].strip()
            ):
                touched_doc_ids.add(card[1].strip())
        rejected.append(
            {
                "prop_id": prop_id,
                "doc_id": doc_id,
                "grade_id": str(item.get("grade_id") or ""),
                "match_reasons": list(item.get("match_reasons") or []),
                "result": res.as_dict() if hasattr(res, "as_dict") else None,
            }
        )
    return rejected, touched_doc_ids


def _write_report(report_out: Path, payload: Mapping[str, Any]) -> None:
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    report_out.parent.mkdir(parents=True, exist_ok=True)
    report_out.write_text(text, encoding="utf-8", newline="\n")
    sys.stdout.write(text)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cleanup_commercial_legacy_rows",
        description=(
            "Idempotent cleanup CLI that rejects legacy approved commercial TDS dirty rows "
            "via polymer_kb.ingestion.review_cli.reject_property."
        ),
    )
    parser.add_argument("--database-url", type=str, default=None, help="Target PostgreSQL DSN.")
    parser.add_argument("--pg-db", type=str, default=None, help="Target PostgreSQL database name.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect and report candidates without mutating PostgreSQL (default).",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Execute transactional reject_property mutations on target database.",
    )
    parser.add_argument(
        "--dirty-grade-regex",
        type=str,
        default=DEFAULT_DIRTY_GRADE_REGEX,
        help=(
            "Case-insensitive regex for dirty canonical_grade names "
            "(default: (?:^\\s*%%\\s*H@L\\b|^\\s*\\d+(?:\\.\\d+)?\\s*wt\\.?%%\\s*$))."
        ),
    )
    parser.add_argument(
        "--reviewer-note",
        type=str,
        default=DEFAULT_REVIEWER_NOTE,
        help="Audit note attached to each reject_property call.",
    )
    parser.add_argument(
        "--drain-outbox",
        action="store_true",
        help="Drain milvus_sync_outbox for touched doc_ids after --apply.",
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Verify PG vs Milvus reconcile (total_diff==0) for touched doc_ids after --apply.",
    )
    parser.add_argument(
        "--prune-orphan-grades",
        action="store_true",
        help="Delete dirty material_grades rows only if zero FK references remain.",
    )
    parser.add_argument("--collection", type=str, default=None, help="Target Milvus collection.")
    parser.add_argument("--milvus-uri", type=str, default=None, help="Target Milvus URI.")
    parser.add_argument(
        "--embedding-model",
        type=str,
        default=None,
        help="Explicit embedding model override for outbox drain.",
    )
    parser.add_argument(
        "--report-out",
        type=Path,
        default=None,
        help=r"JSON report output path (default: D:\polymer-kb-backups\cleanup_commercial_legacy_rows_<ts>.json).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    apply_mode = bool(args.apply)
    started_at = datetime.now(UTC).isoformat()
    report_out = args.report_out if args.report_out is not None else _default_report_path()

    try:
        re.compile(args.dirty_grade_regex, re.IGNORECASE)
        db_url, target_db_name = _resolve_target_database(
            database_url=args.database_url,
            pg_db=args.pg_db,
        )
        assert_not_protected_database(target_db_name, context="CLI target")
    except Exception as exc:  # noqa: BLE001
        err_payload = {
            "schema_version": "1.0",
            "status": "error",
            "dry_run": not apply_mode,
            "error": str(exc),
            "timestamp_utc": started_at,
        }
        sys.stderr.write(json.dumps(err_payload, ensure_ascii=False) + "\n")
        return 2

    from polymer_kb.config import get_settings
    from polymer_kb.db.connection import connect

    assert db_url is not None
    settings = get_settings()
    targets: list[dict[str, Any]] = []
    dirty_grades: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    touched_doc_ids: set[str] = set()
    prune_report: dict[str, Any] | None = None
    drain_report: dict[str, Any] | None = None
    reconcile_report: dict[str, Any] | None = None

    try:
        with connect(db_url) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT current_database() AS db_name")
                row = cur.fetchone()
                live_db = str(row["db_name"] if isinstance(row, dict) else row[0] if row else "")
            conn.rollback()
            assert_not_protected_database(live_db, context="live SELECT current_database()")

            targets, dirty_grades = discover_legacy_targets(
                conn,
                dirty_grade_regex=args.dirty_grade_regex,
            )

            if apply_mode and targets:
                rejected, touched_doc_ids = apply_cleanup(
                    conn,
                    targets,
                    reviewer_note=args.reviewer_note,
                )
                conn.commit()
            else:
                conn.rollback()

            if args.prune_orphan_grades:
                prune_report = prune_orphan_dirty_grades(
                    conn,
                    dirty_grades,
                    apply=apply_mode,
                )
                if apply_mode:
                    conn.commit()
                else:
                    conn.rollback()

            if apply_mode and (args.drain_outbox or args.reconcile):
                from polymer_kb.clients.dashscope import DashScopeClient
                from polymer_kb.sync.milvus_store import MilvusIndexStore
                from polymer_kb.sync.reconcile import check_reconcile
                from polymer_kb.sync.worker import (
                    MilvusSyncWorker,
                    dashscope_embedder,
                    resolve_embedding_model_for_store,
                )

                collection = (args.collection or settings.milvus_collection_name).strip()
                milvus_uri = (args.milvus_uri or settings.milvus_uri).strip()
                store = MilvusIndexStore(uri=milvus_uri, collection_name=collection)
                embed_model = resolve_embedding_model_for_store(
                    store,
                    settings,
                    explicit_cli_model=args.embedding_model,
                    collection_name_hint=collection,
                    context="cleanup_commercial_legacy_rows",
                )
                doc_id_list = sorted(touched_doc_ids)
                scope_doc_ids = doc_id_list or None
                with DashScopeClient(
                    settings.llm_cache_dir,
                    api_key=settings.dashscope_api_key,
                    base_url=settings.dashscope_base_url,
                    tenant_prefix=getattr(settings, "llm_cache_tenant_prefix", ""),
                    circuit_breaker_threshold=getattr(
                        settings, "gateway_circuit_breaker_threshold", 5
                    ),
                    circuit_breaker_reset_s=getattr(
                        settings, "gateway_circuit_breaker_reset_s", 30.0
                    ),
                ) as dashscope_client:
                    embed_fn = dashscope_embedder(dashscope_client, model_id=embed_model)
                    if args.drain_outbox:
                        worker = MilvusSyncWorker(
                            database_url=db_url,
                            index_store=store,
                            embed_fn=embed_fn,
                            doc_ids=scope_doc_ids,
                        )
                        drain_summary = worker.drain(doc_ids=scope_doc_ids)
                        drain_report = asdict(drain_summary)
                    if args.reconcile:
                        rec = check_reconcile(conn, store, doc_ids=scope_doc_ids)
                        reconcile_report = rec.as_dict()
    except Exception as exc:  # noqa: BLE001
        payload = {
            "schema_version": "1.0",
            "status": "error",
            "dry_run": not apply_mode,
            "started_at_utc": started_at,
            "target_database": target_db_name or None,
            "target_database_url": redact_database_url(db_url),
            "error": str(exc),
        }
        _write_report(report_out, payload)
        return 2

    reconcile_ok = reconcile_report is None or reconcile_report.get("total_diff", 0) == 0
    payload = {
        "schema_version": "1.0",
        "status": ("applied" if apply_mode else "dry_run_ok")
        if reconcile_ok
        else "reconcile_drift",
        "dry_run": not apply_mode,
        "started_at_utc": started_at,
        "finished_at_utc": datetime.now(UTC).isoformat(),
        "target_database": target_db_name or None,
        "target_database_url": redact_database_url(db_url),
        "dirty_grade_regex": args.dirty_grade_regex,
        "summary": {
            "matched_approved_rows": len(targets),
            "rejected_rows": len(rejected),
            "dirty_grades_matched": len(dirty_grades),
            "touched_doc_ids": sorted(touched_doc_ids),
        },
        "targets": targets,
        "rejected": rejected,
        "prune_orphan_grades": prune_report,
        "drain_outbox": drain_report,
        "reconcile": reconcile_report,
    }
    _write_report(report_out, payload)
    return 0 if reconcile_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
