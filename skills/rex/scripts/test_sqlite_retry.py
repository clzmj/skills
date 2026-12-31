import sqlite3
import unittest
from unittest.mock import Mock

from sqlite_retry import is_busy, retry_busy, retry_write


class SQLiteRetryTests(unittest.TestCase):
    def test_nested_transaction_retries_share_one_bounded_budget(self):
        operation = Mock(side_effect=sqlite3.OperationalError("database is locked"))

        @retry_write
        def inner():
            return operation()

        @retry_write
        def outer():
            return inner()

        with self.assertRaises(sqlite3.OperationalError):
            outer()
        self.assertEqual(operation.call_count, 3)
        operation.side_effect = None
        operation.return_value = "recovered"
        self.assertEqual(outer(), "recovered")

    def test_busy_is_bounded_backoff_and_success_is_returned(self):
        operation = Mock(
            side_effect=[
                sqlite3.OperationalError("database is locked"),
                sqlite3.OperationalError("database is locked"),
                "ok",
            ]
        )
        delays = []
        self.assertEqual(retry_busy(operation, sleep=delays.append), "ok")
        self.assertEqual(delays, [0.05, 0.1])
        stuck = Mock(side_effect=sqlite3.OperationalError("database is locked"))
        with self.assertRaises(sqlite3.OperationalError):
            retry_busy(stuck, attempts=3, sleep=lambda _: None)
        self.assertEqual(stuck.call_count, 3)

    def test_other_errors_do_not_retry_or_become_lock_contention(self):
        for error in (
            sqlite3.DatabaseError("corrupt"),
            sqlite3.OperationalError("no such table"),
            ValueError("database is locked"),
        ):
            self.assertFalse(is_busy(error))
            operation = Mock(side_effect=error)
            with self.assertRaises(type(error)):
                retry_busy(operation, sleep=lambda _: None)
            operation.assert_called_once()
