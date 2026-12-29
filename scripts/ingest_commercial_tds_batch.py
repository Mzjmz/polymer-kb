"""Productized commercial TDS batch ingestion, outbox drain, reconcile & audit CLI.

Replaces ad-hoc ``scratch/`` scripts with a reproducible, resumable, secret-free
command-line workflow supporting:
- ``--input-dir`` discovery or explicit ``--manifest`` JSON metadata
- ``--resume-from`` checkpoint skip for already-ingested files
- Frozen database guardrail blocking direct writes to ``polymer_kb`` unless
  ``--allow-frozen-v1`` is explicitly supplied
- Optional ``--drain-outbox``, ``--reconcile``, and ``--audit-zero-garbage`` stages
- Zero-side-effect ``--dry-run`` mode emitting structured JSON without connecting
  to PostgreSQL, Milvus, MinerU, or DashScope.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlsplit, urlunsplit

FROZEN_V1_DATABASES: frozenset[str] = frozenset({"polymer_kb"})
VALID_DOC_TYPES: frozenset[str] = frozenset(
    {"TDS", "PAPER", "PATENT", "LAB_EXPERIMENT", "PROJECT_REPORT"}
)
_JUNK_GRADE_TOKENS: frozenset[str] = frozenset(
    {
        "property",
        "properties",
        "typical",
        "value",
        "values",
        "unit",
        "units",
        "standard",
        "method",
        "test",
        "dry",
        "dam",
        "cond",
        "conditioned",
        "n/a",
        "na",
        "none",
        "null",
        "total",
        "notes",
        "note",
        "general",
    }
)
_CONNINFO_PASSWORD_RE = re.compile(r"(password\s*=\s*)('[^']*'|\"[^\"]*\"|\S+)", re.IGNORECASE)
_PURE_NUMERIC_UNIT_RE = re.compile(
    r"^\s*[<>≤≥±~]?\s*\d+(?:[.,]\d+)?(?:\s*[-–]\s*\d+(?:[.,]\d+)?)?\s*"
    r"(?:mpa|gpa|psi|kj/m2|j/m|°c|℃|k|%|g/cm3|mm|cm|hr|h|s|v)?\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class BatchEntry:
    """Validated specification for one PDF file in a commercial TDS batch."""

    path: str
    resolved_path: str
    file_name: str
    sha256: str
    size_bytes: int
    polymer_family: str
    manufacturer: str | None
    scope_tag: str
    doc_type: str
    doc_revision: str = "v1"
    source_url: str | None = None
    primary_canonical_grade: str | None = None


def redact_database_url(url: str | None) -> str | None:
    """Redact credentials from PostgreSQL URLs or libpq conninfo strings."""

    if not url:
        return url
    cleaned = url.strip()
    if "://" in cleaned:
        try:
            parts = urlsplit(cleaned)
            if parts.password is not None:
                host = parts.hostname or ""
                if ":" in host and not host.startswith("["):
                    host = f"[{host}]"
                netloc = f"{parts.username or ''}:***@{host}"
                if parts.port is not None:
                    netloc = f"{netloc}:{parts.port}"
                return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
        except ValueError:
            pass
    return _CONNINFO_PASSWORD_RE.sub(r"\1***", cleaned)


def extract_db_name_from_url(database_url: str | None) -> str:
    """Extract PostgreSQL database name from a DSN or conninfo string."""

    if not database_url:
        return ""
    raw = database_url.strip()
    if not raw:
        return ""
    if "://" in raw:
        try:
            path = urlsplit(raw).path.strip("/")
            return path.split("/", 1)[0].strip().lower()
        except ValueError:
            return ""
    match = re.search(r"(?:^|\s)dbname\s*=\s*(?:'([^']*)'|\"([^\"]*)\"|(\S+))", raw)
    if match:
        return (match.group(1) or match.group(2) or match.group(3) or "").strip().lower()
    return ""


def assert_not_frozen_database(db_name: str, *, allow_frozen_v1: bool, context: str) -> None:
    """Fail closed when targeting frozen benchmark database ``polymer_kb``."""

    normalized = (db_name or "").strip().lower()
    if normalized in FROZEN_V1_DATABASES and not allow_frozen_v1:
        raise ValueError(
            f"Refusing to write to frozen database {normalized!r} ({context}). "
            "Target an isolated database (e.g. polymer_kb_stress100) or pass "
            "--allow-frozen-v1 explicitly."
        )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _valid_polymer_families() -> frozenset[str]:
    try:
        from polymer_kb.domain.families import POLYMER_FAMILIES

        return frozenset(str(f).upper() for f in POLYMER_FAMILIES)
    except Exception:  # noqa: BLE001 - keep dry-run usable without heavy imports
        return frozenset({"MULTI", "PA6", "PA66", "PA11", "PA12", "PBT", "PC", "PEEK", "POM", "PP", "PPS"})


def _validate_scope_tag(scope_tag: str) -> str:
    cleaned = scope_tag.strip()
    if not cleaned or any(ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"Invalid scope_tag: {scope_tag!r}")
    return cleaned


def load_resume_keys(resume_path: Path) -> tuple[set[str], set[str]]:
    """Return ``(completed_sha256s, completed_resolved_paths)`` from a prior report."""

    data = json.loads(resume_path.read_text(encoding="utf-8"))
    if not isinstance(data, Mapping):
        raise TypeError(f"Resume report must be a JSON object: {resume_path}")
    items = data.get("items") or data.get("results") or []
    if not isinstance(items, list):
        raise TypeError(f"Resume report 'items' must be a JSON list: {resume_path}")
    done_statuses = {"ingested", "success", "skipped_resume"}
    sha_done: set[str] = set()
    path_done: set[str] = set()
    for item in items:
        if not isinstance(item, Mapping):
            continue
        status = str(item.get("status") or "").strip().lower()
        if status not in done_statuses:
            continue
        sha = str(item.get("sha256") or "").strip().lower()
        if len(sha) == 64:
            sha_done.add(sha)
        resolved = str(item.get("resolved_path") or "").strip()
        if resolved:
            path_done.add(Path(resolved).as_posix().lower())
    return sha_done, path_done


def discover_entries_from_dir(
    input_dir: Path,
    *,
    default_family: str,
    default_manufacturer: str | None,
    default_scope_tag: str,
    default_doc_type: str,
) -> tuple[list[BatchEntry], list[dict[str, str]]]:
    """Discover PDF files recursively under ``input_dir``."""

    if not input_dir.is_dir():
        raise ValueError(f"--input-dir does not exist or is not a directory: {input_dir}")
    valid_families = _valid_polymer_families()
    family = default_family.strip().upper()
    if family not in valid_families:
        raise ValueError(f"Unsupported polymer_family {default_family!r}")
    doc_type = default_doc_type.strip().upper()
    if doc_type not in VALID_DOC_TYPES:
        raise ValueError(f"Unsupported doc_type {default_doc_type!r}")
    scope_tag = _validate_scope_tag(default_scope_tag)

    entries: list[BatchEntry] = []
    errors: list[dict[str, str]] = []
    for pdf_path in sorted(p for p in input_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".pdf"):
        try:
            resolved = pdf_path.resolve()
            entries.append(
                BatchEntry(
                    path=str(pdf_path),
                    resolved_path=resolved.as_posix(),
                    file_name=pdf_path.name,
                    sha256=_sha256_file(resolved),
                    size_bytes=resolved.stat().st_size,
                    polymer_family=family,
                    manufacturer=default_manufacturer,
                    scope_tag=scope_tag,
                    doc_type=doc_type,
                )
            )
        except Exception as exc:  # noqa: BLE001
            errors.append({"path": str(pdf_path), "error": str(exc)})
    return entries, errors


def load_entries_from_manifest(
    manifest_path: Path,
    *,
    default_family: str,
    default_manufacturer: str | None,
    default_scope_tag: str,
    default_doc_type: str,
) -> tuple[list[BatchEntry], list[dict[str, str]]]:
    """Load and validate PDF entries from a JSON manifest file."""

    if not manifest_path.is_file():
        raise ValueError(f"--manifest does not exist or is not a file: {manifest_path}")
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        records = raw
    elif isinstance(raw, Mapping) and isinstance(raw.get("documents"), list):
        records = raw["documents"]
    else:
        raise TypeError("--manifest must be a JSON list or an object with a 'documents' list.")

    valid_families = _valid_polymer_families()
    base_dir = manifest_path.resolve().parent
    entries: list[BatchEntry] = []
    errors: list[dict[str, str]] = []

    for idx, rec in enumerate(records):
        if not isinstance(rec, Mapping):
            errors.append({"index": str(idx), "error": "Manifest entry must be an object."})
            continue
        raw_path = str(rec.get("path") or rec.get("pdf_path") or rec.get("file_path") or "").strip()
        if not raw_path:
            errors.append({"index": str(idx), "error": "Missing 'path' field."})
            continue
        candidate = Path(raw_path)
        if not candidate.is_absolute():
            candidate = base_dir / candidate
        try:
            resolved = candidate.resolve()
            if not resolved.is_file():
                raise ValueError(f"File not found: {candidate}")
            if resolved.suffix.lower() != ".pdf":
                raise ValueError(f"Expected .pdf file, got: {resolved.name}")
            family = str(rec.get("polymer_family") or default_family).strip().upper()
            if family not in valid_families:
                raise ValueError(f"Unsupported polymer_family {family!r}")
            doc_type = str(rec.get("doc_type") or default_doc_type).strip().upper()
            if doc_type not in VALID_DOC_TYPES:
                raise ValueError(f"Unsupported doc_type {doc_type!r}")
            scope_tag = _validate_scope_tag(str(rec.get("scope_tag") or default_scope_tag))
            manufacturer_raw = rec.get("manufacturer", default_manufacturer)
            manufacturer = str(manufacturer_raw).strip() if manufacturer_raw else None
            revision = str(rec.get("doc_revision") or "v1").strip() or "v1"
            source_url = str(rec.get("source_url")).strip() if rec.get("source_url") else None
            primary_grade = (
                str(rec.get("primary_canonical_grade")).strip()
                if rec.get("primary_canonical_grade")
                else None
            )
            entries.append(
                BatchEntry(
                    path=raw_path,
                    resolved_path=resolved.as_posix(),
                    file_name=resolved.name,
                    sha256=_sha256_file(resolved),
                    size_bytes=resolved.stat().st_size,
                    polymer_family=family,
                    manufacturer=manufacturer,
                    scope_tag=scope_tag,
                    doc_type=doc_type,
                    doc_revision=revision,
                    source_url=source_url,
                    primary_canonical_grade=primary_grade,
                )
            )
        except Exception as exc:  # noqa: BLE001
            errors.append({"index": str(idx), "path": raw_path, "error": str(exc)})
    return entries, errors


def audit_zero_garbage(conn: Any, doc_ids: Sequence[str]) -> dict[str, Any]:
    """Audit newly ingested documents for junk grades, range anomalies, and PA11 LOI=100%."""

    if not doc_ids:
        return {
            "passed": True,
            "doc_count": 0,
            "total_anomalies": 0,
            "junk_grades": [],
            "invalid_property_rows": [],
            "pa11_loi_100_anomalies": [],
        }

    ids = list(doc_ids)
    junk_grades: list[dict[str, Any]] = []
    invalid_props: list[dict[str, Any]] = []
    pa11_loi_hits: list[dict[str, Any]] = []

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT g.grade_id, g.canonical_grade, g.polymer_family
            FROM material_grades g
            JOIN material_properties mp ON mp.grade_id = g.grade_id
            WHERE mp.doc_id = ANY(%s)
            """,
            (ids,),
        )
        for row in cur.fetchall() or []:
            grade_id = row["grade_id"] if isinstance(row, dict) else row[0]
            canonical = str((row["canonical_grade"] if isinstance(row, dict) else row[1]) or "")
            fam = str((row["polymer_family"] if isinstance(row, dict) else row[2]) or "")
            stripped = canonical.strip()
            low = stripped.lower()
            reason = None
            if len(stripped) <= 1:
                reason = "too_short"
            elif low in _JUNK_GRADE_TOKENS:
                reason = "generic_header_token"
            elif _PURE_NUMERIC_UNIT_RE.fullmatch(stripped):
                reason = "pure_numeric_or_unit"
            elif "http://" in low or "https://" in low or "<" in stripped or ">" in stripped:
                reason = "html_or_url_fragment"
            if reason is not None:
                junk_grades.append(
                    {
                        "grade_id": grade_id,
                        "canonical_grade": canonical,
                        "polymer_family": fam,
                        "reason": reason,
                    }
                )

        cur.execute(
            """
            SELECT mp.prop_id, mp.doc_id, mp.property_name_std, mp.raw_value_str,
                   mp.si_lower, mp.si_upper, mp.si_unit, d.polymer_family
            FROM material_properties mp
            JOIN raw_documents d ON d.doc_id = mp.doc_id
            WHERE mp.doc_id = ANY(%s)
              AND (
                    mp.property_name_std IS NULL
                 OR BTRIM(mp.property_name_std) = ''
                 OR (mp.si_lower IS NOT NULL AND mp.si_upper IS NOT NULL AND mp.si_lower > mp.si_upper)
              )
            """,
            (ids,),
        )
        for row in cur.fetchall() or []:
            if isinstance(row, dict):
                invalid_props.append(dict(row))
            else:
                invalid_props.append(
                    {
                        "prop_id": row[0],
                        "doc_id": row[1],
                        "property_name_std": row[2],
                        "raw_value_str": row[3],
                        "si_lower": row[4],
                        "si_upper": row[5],
                        "si_unit": row[6],
                        "polymer_family": row[7],
                    }
                )

        cur.execute(
            """
            SELECT mp.prop_id, mp.doc_id, mp.grade_id, mp.property_name_std,
                   mp.raw_value_str, mp.si_lower, mp.si_upper, mp.si_unit, d.polymer_family
            FROM material_properties mp
            JOIN raw_documents d ON d.doc_id = mp.doc_id
            WHERE mp.doc_id = ANY(%s)
              AND UPPER(COALESCE(d.polymer_family, '')) = 'PA11'
              AND LOWER(COALESCE(mp.property_name_std, '')) IN ('loi', 'limiting_oxygen_index')
              AND (COALESCE(mp.si_lower, 0) >= 99.9 OR COALESCE(mp.si_upper, 0) >= 99.9)
            """,
            (ids,),
        )
        for row in cur.fetchall() or []:
            if isinstance(row, dict):
                pa11_loi_hits.append(dict(row))
            else:
                pa11_loi_hits.append(
                    {
                        "prop_id": row[0],
                        "doc_id": row[1],
                        "grade_id": row[2],
                        "property_name_std": row[3],
                        "raw_value_str": row[4],
                        "si_lower": row[5],
                        "si_upper": row[6],
                        "si_unit": row[7],
                        "polymer_family": row[8],
                    }
                )

    total_anomalies = len(junk_grades) + len(invalid_props) + len(pa11_loi_hits)
    return {
        "passed": total_anomalies == 0,
        "doc_count": len(ids),
        "total_anomalies": total_anomalies,
        "junk_grades": junk_grades,
        "invalid_property_rows": invalid_props,
        "pa11_loi_100_anomalies": pa11_loi_hits,
    }


def _resolve_target_database(
    *,
    database_url: str | None,
    pg_db: str | None,
    dry_run: bool,
) -> tuple[str | None, str, bool]:
    """Return ``(database_url, db_name, explicit_target_given)``."""

    if database_url and pg_db:
        raise ValueError("Pass either --database-url or --pg-db, not both.")
    if database_url:
        db_name = extract_db_name_from_url(database_url)
        return database_url.strip(), db_name, True
    if pg_db:
        cleaned_db = pg_db.strip()
        if not cleaned_db or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_]*", cleaned_db):
            raise ValueError(f"Invalid --pg-db identifier: {pg_db!r}")
        if dry_run:
            return None, cleaned_db.lower(), True
        from polymer_kb.config import get_settings

        cfg = get_settings()
        user = quote_plus(cfg.pg_user)
        pw = quote_plus(cfg.pg_password)
        url = f"postgresql://{user}:{pw}@{cfg.pg_host}:{cfg.pg_port}/{cleaned_db}"
        return url, cleaned_db.lower(), True
    if dry_run:
        return None, "", False
    from polymer_kb.config import get_settings

    cfg = get_settings()
    return cfg.database_url, cfg.pg_database.strip().lower(), False


def _find_non_retryable_account_error(exc: BaseException) -> Any | None:
    """Walk exception chain for a DashScopeHTTPError marked non-retryable account error."""

    from polymer_kb.clients.dashscope import DashScopeHTTPError

    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, DashScopeHTTPError) and cur.is_non_retryable_account_error:
            return cur
        cur = cur.__cause__ if cur.__cause__ is not None else cur.__context__
    return None


def _write_report(report_out: Path | None, payload: Mapping[str, Any]) -> None:
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    if report_out is not None:
        report_out.parent.mkdir(parents=True, exist_ok=True)
        report_out.write_text(text, encoding="utf-8", newline="\n")
    sys.stdout.write(text)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ingest_commercial_tds_batch",
        description=(
            "Productized commercial TDS batch ingestion CLI with frozen-DB guard, "
            "resume support, optional outbox drain, Milvus reconcile, and zero-garbage audit."
        ),
    )
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--input-dir", type=Path, help="Directory scanned recursively for *.pdf files.")
    src.add_argument(
        "--manifest",
        type=Path,
        help="JSON manifest listing PDFs and per-file metadata (polymer_family, manufacturer, scope_tag, doc_type).",
    )
    parser.add_argument("--database-url", type=str, default=None, help="Target PostgreSQL DSN.")
    parser.add_argument("--pg-db", type=str, default=None, help="Target PostgreSQL database name.")
    parser.add_argument("--scope-tag", type=str, default="public", help="Default scope_tag (default: public).")
    parser.add_argument(
        "--polymer-family",
        type=str,
        default="MULTI",
        help="Default polymer family for --input-dir or omitted manifest fields (default: MULTI).",
    )
    parser.add_argument("--manufacturer", type=str, default=None, help="Default manufacturer name.")
    parser.add_argument(
        "--doc-type",
        type=str,
        default="TDS",
        choices=sorted(VALID_DOC_TYPES),
        help="Default document type (default: TDS).",
    )
    parser.add_argument("--collection", type=str, default=None, help="Target Milvus collection/alias.")
    parser.add_argument("--milvus-uri", type=str, default=None, help="Target Milvus URI.")
    parser.add_argument("--embedding-model", type=str, default=None, help="Explicit embedding model override.")
    parser.add_argument("--report-out", type=Path, default=None, help="Optional JSON report output path.")
    parser.add_argument("--resume-from", type=Path, default=None, help="Skip files already succeeded in prior JSON report.")
    parser.add_argument("--drain-outbox", action="store_true", help="Drain milvus_sync_outbox for ingested doc_ids.")
    parser.add_argument("--reconcile", action="store_true", help="Run PG vs Milvus reconcile check after ingestion.")
    parser.add_argument(
        "--enable-headerless-table-merge",
        action="store_true",
        default=None,
        help="Force-enable headerless continuation table merge (default: follow settings).",
    )
    parser.add_argument(
        "--audit-zero-garbage",
        action="store_true",
        help="Check newly ingested rows for junk grades, inverted ranges, and PA11 LOI=100%% anomalies.",
    )
    parser.add_argument(
        "--allow-frozen-v1",
        action="store_true",
        help="Explicit override required to write to frozen database 'polymer_kb'.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Discover/validate manifest and PDF files only; no DB/Milvus/LLM connections.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    started_at = datetime.now(UTC).isoformat()

    try:
        db_url, target_db_name, explicit_target = _resolve_target_database(
            database_url=args.database_url,
            pg_db=args.pg_db,
            dry_run=args.dry_run,
        )
        # Fail closed on frozen database before any side effect (and immediately if explicitly targeted).
        if not args.dry_run or explicit_target:
            assert_not_frozen_database(
                target_db_name,
                allow_frozen_v1=args.allow_frozen_v1,
                context="CLI target",
            )

        if args.input_dir is not None:
            entries, validation_errors = discover_entries_from_dir(
                args.input_dir,
                default_family=args.polymer_family,
                default_manufacturer=args.manufacturer,
                default_scope_tag=args.scope_tag,
                default_doc_type=args.doc_type,
            )
            source_mode = "input_dir"
            source_path = str(args.input_dir)
        else:
            entries, validation_errors = load_entries_from_manifest(
                args.manifest,
                default_family=args.polymer_family,
                default_manufacturer=args.manufacturer,
                default_scope_tag=args.scope_tag,
                default_doc_type=args.doc_type,
            )
            source_mode = "manifest"
            source_path = str(args.manifest)

        done_shas: set[str] = set()
        done_paths: set[str] = set()
        if args.resume_from is not None:
            done_shas, done_paths = load_resume_keys(args.resume_from)
    except Exception as exc:  # noqa: BLE001
        err_payload = {
            "schema_version": "1.0",
            "status": "error",
            "error": str(exc),
            "timestamp_utc": started_at,
        }
        sys.stderr.write(json.dumps(err_payload, ensure_ascii=False) + "\n")
        return 2

    to_process: list[BatchEntry] = []
    skipped_items: list[dict[str, Any]] = []
    for entry in entries:
        if entry.sha256 in done_shas or entry.resolved_path.lower() in done_paths:
            skipped_items.append(
                {
                    **asdict(entry),
                    "status": "skipped_resume",
                }
            )
        else:
            to_process.append(entry)

    if args.dry_run:
        status = "dry_run_ok" if not validation_errors else "dry_run_invalid"
        payload: dict[str, Any] = {
            "schema_version": "1.0",
            "status": status,
            "dry_run": True,
            "started_at_utc": started_at,
            "source_mode": source_mode,
            "source_path": source_path,
            "target_database": target_db_name or None,
            "target_database_url": redact_database_url(db_url),
            "collection": args.collection,
            "allow_frozen_v1": bool(args.allow_frozen_v1),
            "planned_stages": {
                "ingest": True,
                "drain_outbox": bool(args.drain_outbox),
                "reconcile": bool(args.reconcile),
                "audit_zero_garbage": bool(args.audit_zero_garbage),
            },
            "summary": {
                "discovered": len(entries),
                "pending": len(to_process),
                "skipped_resume": len(skipped_items),
                "validation_errors": len(validation_errors),
            },
            "items": [
                *skipped_items,
                *({**asdict(e), "status": "planned"} for e in to_process),
            ],
            "validation_errors": validation_errors,
        }
        _write_report(args.report_out, payload)
        return 0 if not validation_errors else 1

    if validation_errors:
        payload = {
            "schema_version": "1.0",
            "status": "validation_failed",
            "dry_run": False,
            "started_at_utc": started_at,
            "source_mode": source_mode,
            "source_path": source_path,
            "validation_errors": validation_errors,
            "items": skipped_items,
        }
        _write_report(args.report_out, payload)
        return 1

    # Lazy heavy imports only on live execution (zero side effects in --dry-run).
    from polymer_kb.clients.dashscope import DashScopeClient
    from polymer_kb.clients.mineru import MinerUClient
    from polymer_kb.config import get_settings
    from polymer_kb.db.connection import connect
    from polymer_kb.ingestion.pipeline import DocumentMetadata, ingest_pdf_file
    from polymer_kb.sync.milvus_store import MilvusIndexStore
    from polymer_kb.sync.reconcile import check_reconcile
    from polymer_kb.sync.worker import (
        MilvusSyncWorker,
        dashscope_embedder,
        resolve_embedding_model_for_store,
    )

    assert db_url is not None
    settings = get_settings()
    items_out: list[dict[str, Any]] = list(skipped_items)
    ingested_doc_ids: list[str] = []
    failed_count = 0
    account_error_abort: dict[str, Any] | None = None
    audit_report: dict[str, Any] | None = None
    drain_report: dict[str, Any] | None = None
    reconcile_report: dict[str, Any] | None = None

    try:
        with (
            connect(db_url) as conn,
            MinerUClient(
                settings.parsed_cache_dir,
                api_key=settings.mineru_api_key,
                base_url=settings.mineru_api_base_url,
                allow_fake_ip_proxy=(
                    getattr(settings, "mineru_allow_fake_ip_proxy", False) is True
                ),
            ) as mineru_client,
            DashScopeClient(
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
            ) as dashscope_client,
        ):
            # Live DB guardrail even when DSN hides the database name (e.g. pooler/default DB).
            with conn.cursor() as cur:
                cur.execute("SELECT current_database() AS db_name")
                row = cur.fetchone()
                live_db = str(row["db_name"] if isinstance(row, dict) else row[0] if row else "")
            conn.rollback()
            assert_not_frozen_database(
                live_db,
                allow_frozen_v1=args.allow_frozen_v1,
                context="live SELECT current_database()",
            )

            for entry in to_process:
                try:
                    meta = DocumentMetadata(
                        sha256=entry.sha256,
                        doc_type=entry.doc_type,  # type: ignore[arg-type]
                        polymer_family=entry.polymer_family,  # type: ignore[arg-type]
                        manufacturer=entry.manufacturer,
                        scope_tag=entry.scope_tag,
                        doc_revision=entry.doc_revision,
                        source_url=entry.source_url,
                        file_name=entry.file_name,
                        primary_canonical_grade=entry.primary_canonical_grade,
                    )
                    res = ingest_pdf_file(
                        conn,
                        entry.resolved_path,
                        meta,
                        mineru_client=mineru_client,
                        dashscope_client=dashscope_client,
                        enable_headerless_table_merge=args.enable_headerless_table_merge,
                    )
                    conn.commit()
                    ingested_doc_ids.append(res.doc_id)
                    items_out.append(
                        {
                            **asdict(entry),
                            "status": "ingested",
                            "doc_id": res.doc_id,
                            "blocks_total": res.blocks_total,
                            "properties_inserted": res.properties_inserted,
                            "auto_approved_count": res.auto_approved_count,
                            "pending_review_count": res.pending_review_count,
                            "outbox_parsed_chunk_count": res.outbox_parsed_chunk_count,
                            "outbox_property_card_count": res.outbox_property_card_count,
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    conn.rollback()
                    failed_count += 1
                    account_err = _find_non_retryable_account_error(exc)
                    items_out.append(
                        {
                            **asdict(entry),
                            "status": "failed",
                            "error": str(exc),
                            **(
                                {
                                    "error_code": account_err.account_error_code,
                                    "non_retryable_account_error": True,
                                }
                                if account_err is not None
                                else {}
                            ),
                        }
                    )
                    if account_err is not None:
                        resume_hint_path = str(args.report_out) if args.report_out else "<report-out>"
                        account_error_abort = {
                            "code": account_err.account_error_code,
                            "status_code": account_err.status_code,
                            "message": str(account_err),
                            "failed_file": entry.file_name,
                            "resume_hint": (
                                f"Resolve DashScope account error ({account_err.account_error_code}) "
                                f"and resume with --resume-from {resume_hint_path}"
                            ),
                        }
                        break

            if account_error_abort is None:
                if args.audit_zero_garbage:
                    audit_report = audit_zero_garbage(conn, ingested_doc_ids)
                    conn.rollback()

                if args.drain_outbox or args.reconcile:
                    collection = (args.collection or settings.milvus_collection_name).strip()
                    milvus_uri = (args.milvus_uri or settings.milvus_uri).strip()
                    store = MilvusIndexStore(uri=milvus_uri, collection_name=collection)
                    embed_model = resolve_embedding_model_for_store(
                        store,
                        settings,
                        explicit_cli_model=args.embedding_model,
                        collection_name_hint=collection,
                        context="ingest_commercial_tds_batch",
                    )
                    embed_fn = dashscope_embedder(dashscope_client, model_id=embed_model)
                    if args.drain_outbox and ingested_doc_ids:
                        worker = MilvusSyncWorker(
                            database_url=db_url,
                            index_store=store,
                            embed_fn=embed_fn,
                            doc_ids=ingested_doc_ids,
                        )
                        summary = worker.drain(doc_ids=ingested_doc_ids)
                        drain_report = asdict(summary)
                    if args.reconcile and ingested_doc_ids:
                        rec = check_reconcile(conn, store, doc_ids=ingested_doc_ids)
                        reconcile_report = rec.as_dict()
    except Exception as exc:  # noqa: BLE001
        payload = {
            "schema_version": "1.0",
            "status": "error",
            "dry_run": False,
            "started_at_utc": started_at,
            "target_database": target_db_name or None,
            "target_database_url": redact_database_url(db_url),
            "error": str(exc),
            "items": items_out,
        }
        _write_report(args.report_out, payload)
        return 2

    if account_error_abort is not None:
        remaining = max(0, len(to_process) - len(ingested_doc_ids) - failed_count)
        payload = {
            "schema_version": "1.0",
            "status": "aborted_account_error",
            "aborted_early": True,
            "dry_run": False,
            "started_at_utc": started_at,
            "finished_at_utc": datetime.now(UTC).isoformat(),
            "source_mode": source_mode,
            "source_path": source_path,
            "target_database": target_db_name or None,
            "target_database_url": redact_database_url(db_url),
            "collection": args.collection or settings.milvus_collection_name,
            "account_error": account_error_abort,
            "summary": {
                "discovered": len(entries),
                "ingested": len(ingested_doc_ids),
                "skipped_resume": len(skipped_items),
                "failed": failed_count,
                "remaining": remaining,
            },
            "drain_outbox": None,
            "reconcile": None,
            "audit_zero_garbage": None,
            "items": items_out,
        }
        _write_report(args.report_out, payload)
        resume_target = str(args.report_out) if args.report_out else "<report-out>"
        sys.stderr.write(
            f"FATAL: Aborted batch early due to non-retryable DashScope account error "
            f"({account_error_abort['code']}, HTTP {account_error_abort['status_code']}) "
            f"on {account_error_abort['failed_file']}. "
            f"Completed={len(ingested_doc_ids)}, Failed={failed_count}, Remaining={remaining}. "
            f"Fix the upstream account/billing/API-key issue and resume with "
            f"--resume-from {resume_target}.\n"
        )
        return 3

    reconcile_ok = reconcile_report is None or reconcile_report.get("total_diff", 0) == 0
    audit_ok = audit_report is None or bool(audit_report.get("passed"))
    overall_ok = failed_count == 0 and reconcile_ok and audit_ok
    payload = {
        "schema_version": "1.0",
        "status": "completed" if overall_ok else "completed_with_issues",
        "dry_run": False,
        "started_at_utc": started_at,
        "finished_at_utc": datetime.now(UTC).isoformat(),
        "source_mode": source_mode,
        "source_path": source_path,
        "target_database": target_db_name or None,
        "target_database_url": redact_database_url(db_url),
        "collection": args.collection or settings.milvus_collection_name,
        "summary": {
            "discovered": len(entries),
            "ingested": len(ingested_doc_ids),
            "skipped_resume": len(skipped_items),
            "failed": failed_count,
        },
        "drain_outbox": drain_report,
        "reconcile": reconcile_report,
        "audit_zero_garbage": audit_report,
        "items": items_out,
    }
    _write_report(args.report_out, payload)
    return 0 if overall_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
