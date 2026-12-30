"""Apply ordered SQL files in ``sql/`` and record their checksums.

Run ``python -m polymer_kb.db.migrate``. Already applied versions are skipped.
If a file's SHA-256 no longer matches ``schema_migrations``, the run stops
with ``MigrationChecksumError`` and does not execute that file.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from psycopg import Connection as PsycopgConnection
from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict

from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect

_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version VARCHAR(64) PRIMARY KEY,
    checksum CHAR(64) NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""


def _frozen_v1_names() -> frozenset[str]:
    names: set[str] = {"polymer_kb"}
    try:
        raw = getattr(get_settings(), "frozen_v1_db_names", None)
    except Exception:  # noqa: BLE001 - fail closed on polymer_kb when settings fail
        return frozenset({"polymer_kb"})
    items: list[Any] = []
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, list):
                items = parsed
            else:
                items = [part for part in stripped.split(",")]
        elif stripped:
            items = [part for part in stripped.split(",")]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = list(raw)
    for item in items:
        cleaned = str(item or "").strip().rstrip("/").lower()
        if cleaned:
            names.add(cleaned)
    return frozenset(names)


def _extract_dsn_dbname(database_url: str | None) -> str:
    if not database_url:
        try:
            database_url = get_settings().database_url
        except Exception:  # noqa: BLE001 - fall back to live current_database() check
            return ""
    if not isinstance(database_url, str) or not database_url.strip():
        return ""
    try:
        info = conninfo_to_dict(database_url.strip())
    except ProgrammingError:
        return ""
    raw_name = info.get("dbname")
    if not isinstance(raw_name, str):
        return ""
    return unquote(raw_name).strip().rstrip("/").lower()


def _is_psycopg_connection(conn: Any) -> bool:
    if isinstance(conn, PsycopgConnection):
        return True
    cls = getattr(conn, "__class__", None)
    mod = getattr(cls, "__module__", "")
    return isinstance(mod, str) and (mod == "psycopg" or mod.startswith("psycopg."))


def _live_conn_dbname(conn: Any) -> str:
    cursor_fn = getattr(conn, "cursor", None)
    if not callable(cursor_fn):
        return ""
    is_real_pg = _is_psycopg_connection(conn)
    row: Any = None
    try:
        with cursor_fn() as cursor:
            cursor.execute("SELECT current_database()")
            row = cursor.fetchone()
    except (AttributeError, NotImplementedError, ProgrammingError, TypeError):
        if is_real_pg:
            raise
        return ""
    if isinstance(row, dict):
        for key in ("current_database", "db_name", "dbname"):
            if key in row and row[key] is not None:
                return str(row[key]).strip().rstrip("/").lower()
        return ""
    if isinstance(row, (tuple, list)) and row and row[0] is not None:
        return str(row[0]).strip().rstrip("/").lower()
    if isinstance(row, str):
        return row.strip().rstrip("/").lower()
    return ""


def _assert_not_frozen_target(
    dbname: str,
    frozen_names: frozenset[str],
    *,
    allow_frozen_v1_migrate: bool,
) -> None:
    if allow_frozen_v1_migrate or not dbname:
        return
    if dbname in frozen_names:
        raise RuntimeError(
            f"Refusing to run SQL migrations against frozen database {dbname!r}. "
            "Pass allow_frozen_v1_migrate=True (or --allow-frozen-v1-migrate) to override."
        )


class MigrationChecksumError(RuntimeError):
    """A previously applied SQL file no longer matches its stored checksum."""

    def __init__(self, version: str, applied_checksum: str, file_checksum: str) -> None:
        self.version = version
        self.applied_checksum = applied_checksum
        self.file_checksum = file_checksum
        super().__init__(
            f"migration {version} drifted: "
            f"database has {applied_checksum}, file is {file_checksum}"
        )


OPT_IN_MIGRATIONS: frozenset[str] = frozenset(
    {"012_archive_legacy_studio_tables.sql"}
)


def sql_directory() -> Path:
    """Directory of ``*.sql`` migrations, next to the project root."""

    return get_settings().project_root / "sql"


def discover_migrations(
    directory: Path | None = None,
    *,
    include_opt_in: bool = False,
) -> list[Path]:
    """Return ordered ``*.sql`` migration files, excluding opt-in archives by default."""

    target_dir = sql_directory() if directory is None else directory
    if not target_dir.is_dir():
        raise FileNotFoundError(f"SQL directory not found: {target_dir}")
    return sorted(
        path
        for path in target_dir.glob("*.sql")
        if path.is_file() and (include_opt_in or path.name not in OPT_IN_MIGRATIONS)
    )


def apply_migrations(
    database_url: str | None = None,
    *,
    allow_frozen_v1_migrate: bool = False,
    apply_archive_012: bool = False,
) -> list[str]:
    """Apply pending ``sql/*.sql`` files in name order.

    Refuses to migrate databases listed in ``frozen_v1_db_names`` (default:
    ``("polymer_kb",)``) unless ``allow_frozen_v1_migrate=True`` is supplied.
    Opt-in archive migrations listed in ``OPT_IN_MIGRATIONS`` (including
    ``012_archive_legacy_studio_tables.sql``) are skipped unless
    ``apply_archive_012=True`` is explicitly passed.
    Returns the versions applied by this call. An empty list means every
    selected file was already applied and still matches its checksum.
    """

    frozen_names = _frozen_v1_names()
    dsn_db = _extract_dsn_dbname(database_url)
    _assert_not_frozen_target(
        dsn_db,
        frozen_names,
        allow_frozen_v1_migrate=allow_frozen_v1_migrate,
    )
    scripts = discover_migrations(include_opt_in=apply_archive_012)
    applied: list[str] = []
    with connect(database_url) as conn:
        live_db = _live_conn_dbname(conn)
        if live_db:
            _assert_not_frozen_target(
                live_db,
                frozen_names,
                allow_frozen_v1_migrate=allow_frozen_v1_migrate,
            )
        conn.execute(_MIGRATIONS_DDL)
        for path in scripts:
            version = path.name
            file_checksum = hashlib.sha256(path.read_bytes()).hexdigest()
            row = conn.execute(
                "SELECT checksum FROM schema_migrations WHERE version = %s",
                (version,),
            ).fetchone()
            if row is not None:
                stored = str(row[0]).strip()
                if stored != file_checksum:
                    raise MigrationChecksumError(version, stored, file_checksum)
                continue
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute(
                "INSERT INTO schema_migrations (version, checksum) VALUES (%s, %s)",
                (version, file_checksum),
            )
            applied.append(version)
    return applied


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. Returns a process status code."""

    parser = argparse.ArgumentParser(
        description="Apply polymer-kb SQL migrations to PostgreSQL."
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="Override the database URL from settings.",
    )
    parser.add_argument(
        "--allow-frozen-v1-migrate",
        action="store_true",
        help="Allow running migrations against frozen v1 databases (e.g. polymer_kb).",
    )
    parser.add_argument(
        "--apply-archive-012",
        action="store_true",
        help=(
            "Opt in to running 012_archive_legacy_studio_tables.sql (drops legacy "
            "Studio/L5 tables; NEVER run on frozen v1 database polymer_kb)."
        ),
    )
    args = parser.parse_args(argv)
    try:
        applied = apply_migrations(
            args.database_url,
            allow_frozen_v1_migrate=bool(args.allow_frozen_v1_migrate),
            apply_archive_012=bool(args.apply_archive_012),
        )
    except (MigrationChecksumError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if applied:
        print("applied: " + ", ".join(applied))
    else:
        print("no pending migrations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
