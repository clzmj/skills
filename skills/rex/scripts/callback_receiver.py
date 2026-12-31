#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Small authenticated HTTP receiver with a durable SQLite callback inbox.

Acceptance contract: POST a JSON callback body with an Idempotency-Key header
equal to ``body.delivery_key``. A 2xx is an acknowledgement only when the JSON
response says ``accepted: true`` and returns the same ``key``. The inbox commit
happens before that response. Replays return the same acceptance receipt;
reusing a key for different bytes returns 409.
"""

import argparse
import http.client
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import threading
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from sqlite_retry import retry_busy, retry_write, BUSY_TIMEOUT_MS

MAX_BODY_BYTES = 1024 * 1024
KEY_RE = re.compile(r"^(needs_input:)?[0-9a-f]{64}$")


class ReceiverError(ValueError):
    """A request cannot be accepted by this receiver."""


class ReceiverStore:
    """Durable inbox and pending notification queue."""

    def __init__(self, path: Path):
        self.path = path
        for ancestor in (path.parent, *path.parent.parents):
            if ancestor in (Path("/tmp"), Path("/var")):
                # macOS exposes these standard locations as aliases to /private.
                # Stop at the OS alias boundary and validate the actual state dir.
                break
            try:
                ancestor_info = ancestor.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(ancestor_info.st_mode):
                raise ValueError(
                    "Receiver state path cannot include symlink directories"
                )
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent_info = path.parent.lstat()
        if (
            not stat.S_ISDIR(parent_info.st_mode)
            or parent_info.st_uid != os.getuid()
            or stat.S_IMODE(parent_info.st_mode) & 0o077
        ):
            raise ValueError(
                "Receiver state directory must be private and owned by this user"
            )
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
        if info is not None:
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) & 0o077
            ):
                raise ValueError("Receiver state must be a private owned regular file")
        self._lock = threading.Lock()
        with closing(self._connect()) as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS inbox (
                    event_key TEXT PRIMARY KEY,
                    payload BLOB NOT NULL,
                    digest TEXT NOT NULL,
                    accepted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    should_notify INTEGER NOT NULL CHECK (should_notify IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS pending_notifications (
                    event_key TEXT PRIMARY KEY REFERENCES inbox(event_key),
                    state TEXT NOT NULL DEFAULT 'pending'
                        CHECK (state IN ('pending', 'delivered'))
                );
                CREATE TABLE IF NOT EXISTS dispatch_state (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    cursor_key TEXT
                );
                INSERT OR IGNORE INTO dispatch_state(singleton, cursor_key)
                    VALUES (1, NULL);
                """
            )
        os.chmod(path, 0o600)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000)
        db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA foreign_keys=ON")
        return db

    @staticmethod
    def _should_notify(body: dict[str, Any]) -> bool:
        if body.get("event") == "needs_input":
            return True
        if body.get("event") != "run_finished":
            return True
        if body.get("usage_only") is True:
            return False
        meaningful_fields = (
            "last_message",
            "prompt_text",
            "request",
            "output",
            "result",
            "response",
        )
        meaningful_content = any(
            isinstance(body.get(field), str) and body[field].strip()
            for field in meaningful_fields
        )
        return not (body.get("usage_limit") is True and not meaningful_content)

    @retry_write
    def accept(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(key, str) or not KEY_RE.fullmatch(key):
            raise ReceiverError("invalid delivery key")
        if body.get("delivery_key") != key:
            raise ReceiverError("delivery key does not match payload")
        encoded = json.dumps(
            body, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
        digest = hashlib.sha256(encoded).hexdigest()
        notify = self._should_notify(body)
        with self._lock, closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT digest, should_notify FROM inbox WHERE event_key=?", (key,)
            ).fetchone()
            if old:
                if not hmac.compare_digest(old["digest"], digest):
                    db.rollback()
                    raise ReceiverError("delivery key reused with conflicting payload")
                db.commit()
                return {
                    "accepted": True,
                    "key": key,
                    "should_notify": bool(old["should_notify"]),
                    "duplicate": True,
                }
            db.execute(
                "INSERT INTO inbox(event_key,payload,digest,should_notify) VALUES(?,?,?,?)",
                (key, encoded, digest, int(notify)),
            )
            if notify:
                db.execute(
                    "INSERT INTO pending_notifications(event_key) VALUES(?)", (key,)
                )
            db.commit()
        return {
            "accepted": True,
            "key": key,
            "should_notify": notify,
            "duplicate": False,
        }

    def pending(self, limit: int = 100) -> list[tuple[str, dict[str, Any]]]:
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT i.event_key, i.payload FROM pending_notifications p "
                "JOIN inbox i USING(event_key) WHERE p.state='pending' "
                "ORDER BY i.accepted_at LIMIT ?",
                (max(1, min(limit, 1000)),),
            ).fetchall()
        return [(row["event_key"], json.loads(row["payload"])) for row in rows]

    @retry_write
    def mark_delivered(self, key: str) -> None:
        with closing(self._connect()) as db:
            db.execute(
                "UPDATE pending_notifications SET state='delivered' WHERE event_key=?",
                (key,),
            )
            db.commit()

    def dispatch_batch(self, limit: int = 100) -> list[tuple[str, dict[str, Any]]]:
        """Return a bounded round-robin slice, including poison rows fairly."""
        bounded_limit = max(1, min(limit, 1000))
        with closing(self._connect()) as db:
            state = db.execute(
                "SELECT cursor_key FROM dispatch_state WHERE singleton=1"
            ).fetchone()
            cursor = state["cursor_key"]
            base = (
                "SELECT i.event_key, i.payload FROM pending_notifications p "
                "JOIN inbox i USING(event_key) WHERE p.state='pending' "
            )
            if cursor is None:
                rows = db.execute(
                    base + "ORDER BY i.event_key LIMIT ?", (bounded_limit,)
                ).fetchall()
            else:
                rows = db.execute(
                    base + "AND i.event_key > ? ORDER BY i.event_key LIMIT ?",
                    (cursor, bounded_limit),
                ).fetchall()
                if not rows:
                    rows = db.execute(
                        base + "ORDER BY i.event_key LIMIT ?", (bounded_limit,)
                    ).fetchall()
        return [(row["event_key"], json.loads(row["payload"])) for row in rows]

    @retry_write
    def advance_dispatch_cursor(self, key: str) -> None:
        with closing(self._connect()) as db:
            db.execute(
                "UPDATE dispatch_state SET cursor_key=? WHERE singleton=1", (key,)
            )
            db.commit()


def read_secret(path: Path) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.getuid()
        ):
            raise ValueError("Secret file must be an owned regular file with mode 600")
        value = stream.read(8193).strip()
    if not value or len(value) > 8192:
        raise ValueError("Secret file is empty or too large")
    return value


def dispatch_pending(
    store: ReceiverStore, url_text: str, header: str, secret: bytes
) -> int:
    """Forward pending notifications directly to an explicitly configured route."""
    url = urlsplit(url_text)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username
        or url.password
        or (
            url.scheme == "http"
            and url.hostname not in ("127.0.0.1", "::1", "localhost")
        )
    ):
        raise ValueError("Invalid downstream URL")
    delivered = 0
    for key, body in retry_busy(store.dispatch_batch):
        encoded = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        connection_type = (
            http.client.HTTPSConnection
            if url.scheme == "https"
            else http.client.HTTPConnection
        )
        connection = connection_type(url.hostname, url.port, timeout=5)
        try:
            connection.putrequest(
                "POST", (url.path or "/") + ("?" + url.query if url.query else "")
            )
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Content-Length", str(len(encoded)))
            connection.putheader(header, secret.decode())
            connection.putheader("Idempotency-Key", key)
            connection.endheaders(encoded)
            response = connection.getresponse()
            try:
                receipt = json.loads(response.read(4096))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if (
                200 <= response.status < 300
                and isinstance(receipt, dict)
                and receipt.get("accepted") is True
                and receipt.get("key") == key
            ):
                store.mark_delivered(key)
                delivered += 1
        except (OSError, ValueError, http.client.HTTPException):
            continue
        finally:
            connection.close()
            store.advance_dispatch_cursor(key)
    return delivered


def make_handler(
    store: ReceiverStore, secret: bytes, auth_header: str = "Authorization"
):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.connection.settimeout(5)
            if not hmac.compare_digest(
                self.headers.get(auth_header, "").encode(), secret
            ):
                self.send_error(401)
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
                if length < 1 or length > MAX_BODY_BYTES:
                    raise ReceiverError("body size outside limit")
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ReceiverError("incomplete body")
                body = json.loads(raw)
                if not isinstance(body, dict):
                    raise ReceiverError("body must be a JSON object")
                receipt = store.accept(self.headers.get("Idempotency-Key", ""), body)
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
                status = (
                    409 if "conflict" in str(error) or "reused" in str(error) else 400
                )
                self.send_error(status, str(error))
                return
            encoded = json.dumps(receipt, separators=(",", ":")).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format, *args):
            return

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--secret-file", type=Path, required=True)
    parser.add_argument("--auth-header", default="Authorization")
    parser.add_argument(
        "--dispatch-url",
        help="explicit downstream callback route; disabled by default",
    )
    parser.add_argument("--dispatch-secret-file", type=Path)
    parser.add_argument("--dispatch-auth-header", default="Authorization")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if args.host not in ("127.0.0.1", "::1", "localhost"):
        parser.error("receiver binds to loopback only")
    if not re.fullmatch(r"[A-Za-z0-9-]+", args.auth_header):
        parser.error("invalid auth header name")
    store = ReceiverStore(args.state)
    if args.dispatch_url:
        if args.dispatch_secret_file is None:
            parser.error("--dispatch-url requires --dispatch-secret-file")
        if not re.fullmatch(r"[A-Za-z0-9-]+", args.dispatch_auth_header):
            parser.error("invalid dispatch auth header name")
        dispatch_secret = read_secret(args.dispatch_secret_file)

        def dispatcher():
            while True:
                try:
                    dispatch_pending(
                        store,
                        args.dispatch_url,
                        args.dispatch_auth_header,
                        dispatch_secret,
                    )
                except sqlite3.Error:
                    # A locked database must not permanently terminate this daemon.
                    pass
                threading.Event().wait(1)

        threading.Thread(target=dispatcher, daemon=True).start()
    server = ThreadingHTTPServer(
        (args.host, args.port),
        make_handler(store, read_secret(args.secret_file), args.auth_header),
    )
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
