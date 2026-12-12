"""Apply ordered SQL files in ``sql/`` and record their checksums.

Run ``python -m polymer_kb.db.migrate``. Already applied versions are skipped.
If a file's SHA-256 no longer matches ``schema_migrations``, the run stops
with ``MigrationChecksumError`` and does not execute that file.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path

from polymer_kb.config import get_settings
from polymer_kb.db.connection import connect

_MIGRATIONS_DDL = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version VARCHAR(64) PRIMARY KEY,
    checksum CHAR(64) NOT NULL,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
)
"""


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


def sql_directory() -> Path:
    """Directory of ``*.sql`` migrations, next to the project root."""

    return get_settings().project_root / "sql"


def apply_migrations(database_url: str | None = None) -> list[str]:
    """Apply pending ``sql/*.sql`` files in name order.

    Returns the versions applied by this call. An empty list means every file
    was already applied and still matches its checksum.
    """

    directory = sql_directory()
    if not directory.is_dir():
        raise FileNotFoundError(f"SQL directory not found: {directory}")
    scripts = sorted(path for path in directory.glob("*.sql") if path.is_file())
    applied: list[str] = []
    with connect(database_url) as conn:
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
    args = parser.parse_args(argv)
    try:
        applied = apply_migrations(args.database_url)
    except MigrationChecksumError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if applied:
        print("applied: " + ", ".join(applied))
    else:
        print("no pending migrations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
