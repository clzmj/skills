#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Bounded retry for SQLite contention, never a blanket effect/network retry."""

from collections.abc import Callable
from contextvars import ContextVar
from functools import wraps
import sqlite3
import time
from typing import ParamSpec, TypeVar

T = TypeVar("T")
P = ParamSpec("P")
BUSY_TIMEOUT_MS = 1000
_WRITE_RETRY = ContextVar("rex_sqlite_write_retry", default=False)


def is_busy(error: object) -> bool:
    if not isinstance(error, sqlite3.Error):
        return False
    code = getattr(error, "sqlite_errorcode", None)
    if isinstance(code, int):
        return code & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    return isinstance(error, sqlite3.OperationalError) and str(error).lower() in (
        "database is locked",
        "database is busy",
        "database table is locked",
    )


def retry_busy(
    operation: Callable[[], T],
    *,
    attempts: int = 5,
    delay: float = 0.05,
    sleep: Callable[[float], object] = time.sleep,
) -> T:
    """Call only around transactions that roll back or idempotent DB operations."""
    if attempts < 1 or delay < 0:
        raise ValueError("retry bounds must be positive")
    for attempt in range(attempts):
        try:
            return operation()
        except sqlite3.Error as error:
            if not is_busy(error) or attempt + 1 == attempts:
                raise
            sleep(min(delay * 2**attempt, 0.4))
    raise AssertionError("unreachable SQLite retry state")


def retry_write(operation: Callable[P, T]) -> Callable[P, T]:
    """Retry DB-only transactions after their connection has rolled back/closed.

    Three one-second busy waits plus backoff fit inside the resolver's five
    second socket timeout. Never decorate methods that call external effects.
    """

    @wraps(operation)
    def transaction(*args: P.args, **kwargs: P.kwargs) -> T:
        if _WRITE_RETRY.get():
            return operation(*args, **kwargs)
        token = _WRITE_RETRY.set(True)
        try:
            return retry_busy(lambda: operation(*args, **kwargs), attempts=3)
        finally:
            _WRITE_RETRY.reset(token)

    return transaction
