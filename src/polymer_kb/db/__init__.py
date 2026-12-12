"""PostgreSQL connections and schema migrations.

Imports are lazy so ``python -m polymer_kb.db.migrate`` is not loaded twice
through this package.
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "MigrationChecksumError",
    "apply_migrations",
    "connect",
    "resolve_database_url",
    "transaction",
]


def __getattr__(name: str) -> Any:
    if name in {"connect", "resolve_database_url", "transaction"}:
        from polymer_kb.db import connection as connection_mod

        return getattr(connection_mod, name)
    if name in {"MigrationChecksumError", "apply_migrations"}:
        from polymer_kb.db import migrate as migrate_mod

        return getattr(migrate_mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
