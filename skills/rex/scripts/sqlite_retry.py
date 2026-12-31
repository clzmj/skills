#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Bounded retry for SQLite contention, never a blanket effect/network retry."""

from collections.abc import Callable
import sqlite3
import time
from typing import TypeVar

T = TypeVar("T")
BUSY_TIMEOUT_MS = 250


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
