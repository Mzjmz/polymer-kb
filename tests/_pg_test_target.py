"""Shared helper resolving a non-frozen PostgreSQL URL for live PG tests."""

from __future__ import annotations

from urllib.parse import unquote, urlsplit, urlunsplit

from polymer_kb.config import get_settings

DEFAULT_NON_FROZEN_TEST_DB = "polymer_kb_stress100"


def non_frozen_test_database_url() -> str:
    """Return a PostgreSQL URL guaranteed not to point at a frozen v1 DB.

    When ``get_settings()`` targets a frozen database (for example the default
    ``.env`` pointing at ``polymer_kb``), rewrite the database name to
    ``polymer_kb_stress100``. If the environment already points at a non-frozen
    database, return it unchanged.
    """

    settings = get_settings()
    dsn = settings.database_url
    frozen = {
        str(name).strip().rstrip("/").lower()
        for name in getattr(settings, "frozen_v1_db_names", ("polymer_kb",))
        if str(name).strip()
    }
    if not frozen:
        frozen = {"polymer_kb"}

    parts = urlsplit(dsn)
    current_db = unquote(parts.path.lstrip("/")).strip().rstrip("/").lower()
    if current_db and current_db not in frozen:
        return dsn
    return urlunsplit(
        (parts.scheme, parts.netloc, f"/{DEFAULT_NON_FROZEN_TEST_DB}", parts.query, parts.fragment)
    )
