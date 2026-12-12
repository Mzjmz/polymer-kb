"""PostgreSQL connections for the knowledge base.

Uses psycopg 3. Pass ``database_url`` to point tests at an explicit database;
when it is omitted, the URL comes from ``polymer_kb.config.get_settings()``.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg import Connection

from polymer_kb.config import get_settings


def resolve_database_url(database_url: str | None = None) -> str:
    """Return ``database_url`` or the URL from process settings."""

    if database_url:
        return database_url
    return get_settings().database_url


@contextmanager
def connect(database_url: str | None = None) -> Iterator[Connection[Any]]:
    """Open a connection and close it when the block exits.

    The block starts idle. A successful exit commits an open transaction.
    An exception rolls the open transaction back. ``search_path`` is ``public``.
    """

    with psycopg.connect(
        resolve_database_url(database_url),
        connect_timeout=10,
    ) as conn:
        conn.execute("SET search_path TO public")
        conn.commit()
        yield conn


@contextmanager
def transaction(database_url: str | None = None) -> Iterator[Connection[Any]]:
    """Yield a connection and commit the block as one transaction.

    The block must not call ``commit()`` or ``rollback()`` itself. Raise to
    roll the block back.
    """

    with connect(database_url) as conn, conn.transaction():
        yield conn
