"""PostgreSQL connections with a thread-safe per-DSN connection pool.

Uses psycopg 3 and stdlib synchronization (no ``psycopg_pool`` dependency).
Pass ``database_url`` to point tests at an explicit database; when it is
omitted, the URL comes from ``polymer_kb.config.get_settings()``.
"""

from __future__ import annotations

import atexit
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg import Connection
from psycopg.pq import TransactionStatus

from polymer_kb.config import get_settings

_HEALTH_CHECK_IDLE_THRESHOLD_S = 30.0
_DEFAULT_POOL_ENABLED = True
_DEFAULT_POOL_MAX_SIZE = 16
_DEFAULT_POOL_IDLE_TIMEOUT_S = 300.0
_DEFAULT_POOL_ACQUIRE_TIMEOUT_S = 10.0


@dataclass(slots=True)
class _PoolEntry:
    conn: Connection[Any]
    last_used: float


def _load_pool_config() -> tuple[bool, int, float, float]:
    try:
        settings = get_settings()
    except Exception:  # noqa: BLE001 - explicit database_url callers may run without valid env
        return (
            _DEFAULT_POOL_ENABLED,
            _DEFAULT_POOL_MAX_SIZE,
            _DEFAULT_POOL_IDLE_TIMEOUT_S,
            _DEFAULT_POOL_ACQUIRE_TIMEOUT_S,
        )
    return (
        bool(getattr(settings, "pg_pool_enabled", _DEFAULT_POOL_ENABLED)),
        int(getattr(settings, "pg_pool_max_size", _DEFAULT_POOL_MAX_SIZE)),
        float(getattr(settings, "pg_pool_idle_timeout_s", _DEFAULT_POOL_IDLE_TIMEOUT_S)),
        float(getattr(settings, "pg_pool_acquire_timeout_s", _DEFAULT_POOL_ACQUIRE_TIMEOUT_S)),
    )


def _is_poolable_connection(conn: Any) -> bool:
    if not isinstance(getattr(conn, "closed", None), bool):
        return False
    if not isinstance(getattr(conn, "broken", None), bool):
        return False
    info = getattr(conn, "info", None)
    if info is None or not hasattr(info, "transaction_status"):
        return False
    return all(
        callable(getattr(conn, attr, None)) for attr in ("execute", "commit", "rollback", "close")
    )


def _is_conn_usable(conn: Any) -> bool:
    return not getattr(conn, "closed", True) and not getattr(conn, "broken", True)


def _safe_close(conn: Any) -> None:
    with suppress(Exception):
        conn.close()


def _validate_reused_conn(conn: Any, *, idle_for: float) -> bool:
    if not _is_conn_usable(conn):
        return False
    try:
        if getattr(conn, "autocommit", False):
            conn.autocommit = False
        tx_status = conn.info.transaction_status
        if tx_status != TransactionStatus.IDLE:
            if tx_status in (TransactionStatus.INTRANS, TransactionStatus.INERROR):
                conn.rollback()
            else:
                return False
        if not _is_conn_usable(conn):
            return False
        if idle_for > _HEALTH_CHECK_IDLE_THRESHOLD_S:
            conn.execute("SELECT 1")
            conn.commit()
    except Exception:  # noqa: BLE001 - discard unhealthy connections on checkout
        return False
    return _is_conn_usable(conn) and conn.info.transaction_status == TransactionStatus.IDLE


def _prepare_conn_for_return(conn: Any, *, exc: BaseException | None) -> bool:
    if isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError)):
        return False
    if not _is_conn_usable(conn):
        return False
    try:
        if getattr(conn, "autocommit", False):
            conn.autocommit = False
        tx_status = conn.info.transaction_status
        if exc is not None:
            if tx_status != TransactionStatus.IDLE:
                conn.rollback()
        elif tx_status == TransactionStatus.INTRANS:
            conn.commit()
        elif tx_status == TransactionStatus.INERROR:
            conn.rollback()
        elif tx_status != TransactionStatus.IDLE:
            return False
        if not _is_conn_usable(conn):
            return False
        conn.execute("SET search_path TO public")
        conn.commit()
    except Exception:  # noqa: BLE001 - discard connections that fail cleanup
        return False
    return _is_conn_usable(conn) and conn.info.transaction_status == TransactionStatus.IDLE


class _DSNConnectionPool:
    """Bounded, thread-safe LIFO connection pool for a single PostgreSQL DSN."""

    def __init__(
        self,
        dsn: str,
        *,
        max_size: int,
        idle_timeout_s: float,
        acquire_timeout_s: float,
    ) -> None:
        self._dsn = dsn
        self._max_size = max(1, int(max_size))
        self._idle_timeout_s = max(0.0, float(idle_timeout_s))
        self._acquire_timeout_s = max(0.1, float(acquire_timeout_s))
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._idle: list[_PoolEntry] = []
        self._checked_out = 0
        self._created = 0
        self._reused = 0
        self._discarded = 0
        self._closed = False

    def acquire(self) -> tuple[Connection[Any], bool]:
        deadline = time.monotonic() + self._acquire_timeout_s
        while True:
            entry_to_validate: _PoolEntry | None = None
            with self._cond:
                while True:
                    if self._closed:
                        raise RuntimeError("PostgreSQL connection pool is closed")
                    if self._idle:
                        entry_to_validate = self._idle.pop()
                        self._checked_out += 1
                        break
                    if self._checked_out < self._max_size:
                        self._checked_out += 1
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("PostgreSQL connection pool exhausted")
                    self._cond.wait(timeout=remaining)

            if entry_to_validate is not None:
                now = time.monotonic()
                conn = entry_to_validate.conn
                idle_for = now - entry_to_validate.last_used
                expired = idle_for > self._idle_timeout_s
                if expired or not _validate_reused_conn(conn, idle_for=idle_for):
                    _safe_close(conn)
                    with self._cond:
                        self._checked_out -= 1
                        self._discarded += 1
                        self._cond.notify()
                    continue
                close_for_shutdown = False
                with self._cond:
                    if self._closed:
                        self._checked_out -= 1
                        self._discarded += 1
                        self._cond.notify()
                        close_for_shutdown = True
                    else:
                        self._reused += 1
                if close_for_shutdown:
                    _safe_close(conn)
                    raise RuntimeError("PostgreSQL connection pool is closed")
                return conn, True

            try:
                conn = psycopg.connect(self._dsn, connect_timeout=10)
            except BaseException:
                with self._cond:
                    self._checked_out -= 1
                    self._cond.notify()
                raise

            if not _is_poolable_connection(conn):
                with self._cond:
                    self._checked_out -= 1
                    self._cond.notify()
                return conn, False

            close_for_shutdown = False
            with self._cond:
                if self._closed:
                    self._checked_out -= 1
                    self._discarded += 1
                    self._cond.notify()
                    close_for_shutdown = True
            if close_for_shutdown:
                _safe_close(conn)
                raise RuntimeError("PostgreSQL connection pool is closed")

            try:
                conn.execute("SET search_path TO public")
                conn.commit()
            except BaseException:
                _safe_close(conn)
                with self._cond:
                    self._checked_out -= 1
                    self._discarded += 1
                    self._cond.notify()
                raise

            close_for_shutdown = False
            with self._cond:
                if self._closed:
                    self._checked_out -= 1
                    self._discarded += 1
                    self._cond.notify()
                    close_for_shutdown = True
                else:
                    self._created += 1
            if close_for_shutdown:
                _safe_close(conn)
                raise RuntimeError("PostgreSQL connection pool is closed")
            return conn, True

    def release(self, conn: Connection[Any], *, exc: BaseException | None) -> None:
        keep = _prepare_conn_for_return(conn, exc=exc)
        should_close = not keep
        with self._cond:
            self._checked_out -= 1
            if keep and not self._closed:
                self._idle.append(_PoolEntry(conn=conn, last_used=time.monotonic()))
            else:
                self._discarded += 1
                should_close = True
            self._cond.notify()
        if should_close:
            _safe_close(conn)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            to_close = [entry.conn for entry in self._idle]
            self._idle.clear()
            self._discarded += len(to_close)
            self._cond.notify_all()
        for conn in to_close:
            _safe_close(conn)

    def stats(self, *, pool_enabled: bool) -> dict[str, Any]:
        with self._cond:
            return {
                "created": self._created,
                "reused": self._reused,
                "active": self._checked_out,
                "idle": len(self._idle),
                "discarded": self._discarded,
                "max_size": self._max_size,
                "pool_enabled": pool_enabled,
            }


_POOLS_LOCK = threading.Lock()
_POOLS: dict[str, _DSNConnectionPool] = {}


def _get_or_create_pool(
    dsn: str,
    *,
    max_size: int,
    idle_timeout_s: float,
    acquire_timeout_s: float,
) -> _DSNConnectionPool:
    with _POOLS_LOCK:
        pool = _POOLS.get(dsn)
        if pool is None:
            pool = _DSNConnectionPool(
                dsn,
                max_size=max_size,
                idle_timeout_s=idle_timeout_s,
                acquire_timeout_s=acquire_timeout_s,
            )
            _POOLS[dsn] = pool
        return pool


def resolve_database_url(database_url: str | None = None) -> str:
    """Return ``database_url`` or the URL from process settings."""

    if database_url:
        return database_url
    return get_settings().database_url


def close_pool(database_url: str | None = None) -> None:
    """Close idle connections and remove the pool for ``database_url``."""

    dsn = resolve_database_url(database_url)
    with _POOLS_LOCK:
        pool = _POOLS.pop(dsn, None)
    if pool is not None:
        pool.close()


def close_all_pools() -> None:
    """Close idle connections and remove all registered DSN pools."""

    with _POOLS_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        pool.close()


def pool_stats(database_url: str | None = None) -> dict[str, Any]:
    """Return pool telemetry for ``database_url`` (or the default DSN)."""

    dsn = resolve_database_url(database_url)
    pool_enabled, max_size, _idle_timeout_s, _acquire_timeout_s = _load_pool_config()
    with _POOLS_LOCK:
        pool = _POOLS.get(dsn)
    if pool is None:
        return {
            "created": 0,
            "reused": 0,
            "active": 0,
            "idle": 0,
            "discarded": 0,
            "max_size": max_size,
            "pool_enabled": pool_enabled,
        }
    return pool.stats(pool_enabled=pool_enabled)


atexit.register(close_all_pools)


@contextmanager
def connect(database_url: str | None = None) -> Iterator[Connection[Any]]:
    """Acquire a connection and return it to the pool (or close it) on exit.

    The block starts idle. A successful exit commits an open transaction.
    An exception rolls the open transaction back. ``search_path`` is ``public``.
    """

    dsn = resolve_database_url(database_url)
    pool_enabled, max_size, idle_timeout_s, acquire_timeout_s = _load_pool_config()

    if not pool_enabled:
        with psycopg.connect(dsn, connect_timeout=10) as conn:
            conn.execute("SET search_path TO public")
            conn.commit()
            yield conn
        return

    pool = _get_or_create_pool(
        dsn,
        max_size=max_size,
        idle_timeout_s=idle_timeout_s,
        acquire_timeout_s=acquire_timeout_s,
    )
    conn, pooled = pool.acquire()
    if not pooled:
        with conn:
            conn.execute("SET search_path TO public")
            conn.commit()
            yield conn
        return

    caught_exc: BaseException | None = None
    try:
        yield conn
    except BaseException as exc:
        caught_exc = exc
        raise
    finally:
        pool.release(conn, exc=caught_exc)


@contextmanager
def transaction(database_url: str | None = None) -> Iterator[Connection[Any]]:
    """Yield a connection and commit the block as one transaction.

    The block must not call ``commit()`` or ``rollback()`` itself. Raise to
    roll the block back.
    """

    with connect(database_url) as conn, conn.transaction():
        yield conn


__all__ = [
    "close_all_pools",
    "close_pool",
    "connect",
    "pool_stats",
    "resolve_database_url",
    "transaction",
]
