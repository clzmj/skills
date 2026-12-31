#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Fixed resolver; native IDs/UID alone never authorize registration or events."""

from __future__ import annotations

import argparse
import ctypes
from dataclasses import asdict, dataclass, fields
import errno
import fcntl
import hmac
import json
import os
from pathlib import Path
import secrets
import socket
import socketserver
import sqlite3
import stat
import struct
import sys
import threading
from typing import Any, cast

from guard_binding import BindingError, NativeIdentity
from provider_events import Event, Kind, UsageEvidence
from run_controller import ControllerStore
from sqlite_retry import is_busy, retry_busy

CONFIG = Path.home() / ".config/agent-tooling/rex/resolver.json"
MAX_MESSAGE = 2 * 1024 * 1024


def private_read(path: Path) -> bytes:
    path = path.absolute()
    if path.parent.resolve() != path.parent or path.is_symlink():
        raise PermissionError("private reference cannot traverse symlinks")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise PermissionError("private reference must be owner-only regular file")
        data = stream.read(MAX_MESSAGE + 1)
    if len(data) > MAX_MESSAGE:
        raise ValueError("private reference is too large")
    return data


@dataclass(frozen=True)
class ResolverConfig:
    socket_path: Path
    registry: Path
    control_key_file: Path
    requester_key_file: Path
    requester: str

    @classmethod
    def load(cls, path: Path = CONFIG) -> ResolverConfig:
        data = json.loads(private_read(path))
        expected = {
            "schema",
            "project",
            "environment",
            "purpose",
            "socket_path",
            "registry",
            "control_key_file",
            "requester_key_file",
            "requester",
        }
        if (
            set(data) != expected
            or data["schema"] != "rex.resolver.v1"
            or (data["project"], data["environment"], data["purpose"])
            != ("skills", "local", "per-62-resolver")
        ):
            raise ValueError("unsupported resolver scope/schema")
        paths = [
            Path(data[k])
            for k in (
                "socket_path",
                "registry",
                "control_key_file",
                "requester_key_file",
            )
        ]
        if (
            any(not p.is_absolute() for p in paths)
            or not isinstance(data["requester"], str)
            or not data["requester"]
        ):
            raise ValueError("resolver requires absolute references and requester")
        if paths[2] == paths[3]:
            raise ValueError("controller and requester credentials must be separate")
        return cls(*paths, data["requester"])


def event_decode(value: object) -> Event:
    if not isinstance(value, dict) or set(value) - {f.name for f in fields(Event)}:
        raise ValueError("invalid event fields")
    data = value.copy()
    data["kind"] = Kind(data["kind"])
    usage = data.get("usage", {})
    if (
        not isinstance(usage, dict)
        or not isinstance(usage.get("reason"), str)
        or (usage.get("value") is not None and type(usage.get("value")) is not bool)
    ):
        raise ValueError("invalid usage evidence")
    data["usage"] = UsageEvidence(**usage)
    for key in (
        "turn_id",
        "request_id",
        "event_id",
        "requested_backend",
        "effective_backend",
        "result",
        "phase",
    ):
        if data.get(key) is not None and not isinstance(data[key], str):
            raise ValueError("invalid event text field")
    if type(data.get("completed", False)) is not bool or (
        data.get("success") is not None and type(data["success"]) is not bool
    ):
        raise ValueError("invalid terminal evidence")
    if data.get("payload") is not None and not isinstance(data["payload"], dict):
        raise ValueError("invalid native payload")
    return Event(**data)


@dataclass(frozen=True)
class Mounted:
    identity: NativeIdentity
    turn: str
    run_id: str
    requester: str


class ResolverService:
    """Controller mount/event emit/requester answer are different capabilities.

    Channels are minted only over the controller path after admission. They are
    ephemeral and never inherited from env. Restart drops them and fences turns;
    exact authenticated reconnect must mount a fresh channel. The native process
    sandbox must independently prevent access to this control boundary.
    """

    def __init__(
        self,
        store: ControllerStore,
        control_key: str,
        requester_key: str,
        requester: str,
    ):
        if min(len(control_key), len(requester_key)) < 32 or hmac.compare_digest(
            control_key, requester_key
        ):
            raise ValueError("independent controller/requester capabilities required")
        self.store, self.requester = store, requester
        self._control, self._requester = control_key, requester_key
        self._channels: dict[str, Mounted] = {}
        self._lock = threading.Lock()

    def mount(self, identity: NativeIdentity, turn: str) -> str:
        bound = self.store.resolve(identity, turn, allow_waiting=True)
        token = secrets.token_hex(32)
        with self._lock:
            # Replace only the same exact native connection; old channels fence.
            self._channels = {
                k: v for k, v in self._channels.items() if v.identity != identity
            }
            self._channels[token] = Mounted(
                identity, turn, bound.spec.run_id, bound.spec.requester
            )
        return token

    def _channel(self, token: str) -> Mounted:
        with self._lock:
            mounted = self._channels.get(token)
        if mounted is None:
            raise PermissionError("unknown or retired transport channel")
        return mounted

    def dispatch(self, auth: str, request: dict[str, Any]) -> dict[str, Any]:
        op = request.get("op")
        if hmac.compare_digest(auth, self._control):
            if op != "mount":
                raise PermissionError("control channel only mounts existing bindings")
            identity = NativeIdentity(**request["identity"])
            return {"channel": self.mount(identity, request["turn"])}
        if hmac.compare_digest(auth, self._requester):
            if op not in ("answer", "pending"):
                raise PermissionError("requester cannot emit native events")
            with self._lock:
                matches = [
                    c
                    for c in self._channels.values()
                    if c.run_id == request.get("run_id")
                    and c.identity.generation == request.get("generation")
                ]
            if len(matches) != 1 or matches[0].requester != self.requester:
                raise PermissionError("requester does not own exact run")
            channel = matches[0]
            if op == "pending":
                self.store.resolve(channel.identity, channel.turn, allow_waiting=True)
                return {"questions": self.store.pending_questions(channel.run_id)}
            if request.get("turn") != channel.turn:
                raise BindingError("answer is for another turn")
            self.store.queue_native_answer(
                channel.identity, channel.turn, request["request_id"], request["answer"]
            )
            return {
                "accepted": True,
                "answered": True,
                "native_delivery": "pending_or_retained",
            }
        channel = self._channel(auth)
        if op == "event":
            event = event_decode(request["event"])
            if event.turn_id != channel.turn:
                raise BindingError("native event is for another admitted turn")
            return {"event_key": self.store.event(channel.identity, event)}
        if op == "resolve":
            bound = self.store.resolve(
                channel.identity, channel.turn, allow_waiting=True
            )
            return {
                "run_id": bound.spec.run_id,
                "generation": bound.spec.generation,
                "ticket_id": bound.spec.ticket_id,
                "requester": bound.spec.requester,
                "rex_block": bound.spec.rex_block,
                "state": bound.state,
                "turn": channel.turn,
                "native_identity": asdict(bound.identity),
            }
        if op == "answers":
            return {
                "answers": self.store.claim_native_answers(
                    channel.identity, channel.turn
                )
            }
        if op == "answer_receipt":
            if type(request.get("delivered")) is not bool:
                raise ValueError("native answer receipt must be explicit")
            self.store.native_answer_receipt(
                channel.identity,
                channel.turn,
                request["request_id"],
                delivered=request["delivered"],
            )
            return {"accepted": True}
        raise PermissionError("native channel cannot register or authorize answers")


def peer_uid(connection: socket.socket) -> int:
    native = getattr(connection, "getpeereid", None)
    if callable(native):
        return native()[0]
    if hasattr(socket, "SO_PEERCRED"):
        return struct.unpack(
            "3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )[1]
    if sys.platform == "darwin":
        # CPython does not expose BSD getpeereid on every macOS build.
        libc = ctypes.CDLL(None, use_errno=True)
        function = libc.getpeereid
        function.argtypes = [
            ctypes.c_int,
            ctypes.POINTER(ctypes.c_uint),
            ctypes.POINTER(ctypes.c_uint),
        ]
        function.restype = ctypes.c_int
        uid, gid = ctypes.c_uint(), ctypes.c_uint()
        if function(connection.fileno(), ctypes.byref(uid), ctypes.byref(gid)) != 0:
            raise OSError(ctypes.get_errno(), "getpeereid failed")
        return uid.value
    raise PermissionError("local peer verification unsupported")


class ResolverServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, path: Path, service: ResolverService):
        parent = path.parent
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = parent.lstat()
        if (
            parent.resolve() != parent.absolute()
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise PermissionError("resolver socket directory must be private")
        self.service = service
        self.socket_path = path
        self.socket_inode: int | None = None
        self.socket_device: int | None = None
        self._lock_fd: int | None = None
        try:
            self._acquire_instance_lock()
            self._remove_stale_socket()
            super().__init__(str(path), ResolverHandler)
            path.chmod(0o600)
            socket_info = path.lstat()
            self.socket_inode = socket_info.st_ino
            self.socket_device = socket_info.st_dev
        except BaseException:
            self._release_instance_lock()
            raise

    def _acquire_instance_lock(self) -> None:
        lock_path = self.socket_path.with_name(self.socket_path.name + ".lock")
        fd = os.open(
            lock_path,
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_mode & 0o077
            ):
                raise PermissionError("resolver lock must be an owned private file")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise OSError(
                    errno.EADDRINUSE, "resolver already has an owner"
                ) from error
        except BaseException:
            os.close(fd)
            raise
        self._lock_fd = fd

    def _remove_stale_socket(self) -> None:
        try:
            original = self.socket_path.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISSOCK(original.st_mode) or original.st_uid != os.getuid():
            raise PermissionError("resolver path is not an owned socket")
        probe = socket.socket(socket.AF_UNIX)
        try:
            probe.settimeout(0.2)
            probe.connect(str(self.socket_path))
        except OSError as error:
            if error.errno not in (errno.ECONNREFUSED, errno.ENOENT):
                raise OSError(
                    errno.EADDRINUSE, "resolver socket could not be proven stale"
                ) from error
        else:
            raise OSError(errno.EADDRINUSE, "resolver socket has an active listener")
        finally:
            probe.close()
        try:
            current = self.socket_path.lstat()
        except FileNotFoundError:
            return
        if current.st_ino != original.st_ino or current.st_dev != original.st_dev:
            raise OSError(
                errno.EADDRINUSE, "resolver socket changed during stale check"
            )
        self.socket_path.unlink()

    def _release_instance_lock(self) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def server_close(self) -> None:
        try:
            super().server_close()
            try:
                current = self.socket_path.lstat()
            except FileNotFoundError:
                return
            if (
                self.socket_inode is not None
                and current.st_dev == self.socket_device
                and current.st_ino == self.socket_inode
            ):
                self.socket_path.unlink()
        finally:
            self._release_instance_lock()


class ResolverHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.connection.settimeout(5)
        try:
            if peer_uid(self.connection) != os.getuid():
                raise PermissionError("foreign resolver peer")
            raw = self.rfile.readline(MAX_MESSAGE + 1)
            if len(raw) > MAX_MESSAGE or not raw.endswith(b"\n"):
                raise ValueError("oversized/incomplete resolver request")
            request = json.loads(raw)
            auth = request.pop("auth")
            if not isinstance(auth, str):
                raise PermissionError("missing channel authentication")
            response = {
                "ok": True,
                **cast(ResolverServer, self.server).service.dispatch(auth, request),
            }
        except (OSError, ValueError, TypeError, KeyError, BindingError) as error:
            response = {"ok": False, "error": type(error).__name__}
        except sqlite3.Error as error:
            response = {
                "ok": False,
                "error": "database_busy" if is_busy(error) else "database_error",
                "retryable": is_busy(error),
            }
        try:
            self.wfile.write(json.dumps(response).encode() + b"\n")
        except OSError:
            pass  # Lost receipt does not undo the committed durable state.


class ResolverClient:
    def __init__(self, config: ResolverConfig):
        self.config = config

    def _call_once(self, auth: str, request: dict[str, Any]) -> dict[str, Any]:
        path = self.config.socket_path
        info = path.lstat()
        if (
            not stat.S_ISSOCK(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise PermissionError("resolver is not an owned private socket")
        encoded = json.dumps({"auth": auth, **request}).encode() + b"\n"
        if len(encoded) > MAX_MESSAGE:
            raise ValueError("resolver request too large")
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(5)
            connection.connect(str(path))
            if peer_uid(connection) != os.getuid():
                raise PermissionError("foreign resolver server")
            connection.sendall(encoded)
            with connection.makefile("rb") as stream:
                raw = stream.readline(MAX_MESSAGE + 1)
        if len(raw) > MAX_MESSAGE or not raw.endswith(b"\n"):
            raise BindingError("incomplete resolver response")
        response = json.loads(raw)
        if response.get("ok") is not True:
            if (
                response.get("error") == "database_busy"
                and response.get("retryable") is True
            ):
                raise sqlite3.OperationalError("database is locked")
            raise BindingError("resolver refused request")
        return response

    def call(self, auth: str, **request: Any) -> dict[str, Any]:
        return retry_busy(lambda: self._call_once(auth, request))

    def mount(self, identity: NativeIdentity, turn: str) -> str:
        key = private_read(self.config.control_key_file).decode().strip()
        return self.call(key, op="mount", identity=asdict(identity), turn=turn)[
            "channel"
        ]

    def event(self, channel: str, event: Event) -> str | None:
        return self.call(channel, op="event", event=asdict(event)).get("event_key")

    def answer(
        self, run_id: str, generation: int, turn: str, request_id: str, answer: object
    ) -> None:
        key = private_read(self.config.requester_key_file).decode().strip()
        self.call(
            key,
            op="answer",
            run_id=run_id,
            generation=generation,
            turn=turn,
            request_id=request_id,
            answer=answer,
        )


def dispatch_loop(store: ControllerStore, stopped: threading.Event, send) -> None:
    """Receiver retries survive native wrapper exit/restart via the shared DB."""
    while not stopped.is_set():
        try:
            store.dispatch(send)
        except (OSError, ValueError, RuntimeError, sqlite3.Error):
            pass
        stopped.wait(1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=CONFIG)
    args = parser.parse_args(argv)
    config = ResolverConfig.load(args.config)
    store = ControllerStore(config.registry)
    service = ResolverService(
        store,
        private_read(config.control_key_file).decode().strip(),
        private_read(config.requester_key_file).decode().strip(),
        config.requester,
    )
    with ResolverServer(config.socket_path, service) as server:
        # A failed second start must never fence the live resolver's runs.
        store.fence_all()
        from grokbot_callback import send_bound_callback

        stopped = threading.Event()
        dispatcher = threading.Thread(
            target=dispatch_loop,
            args=(store, stopped, send_bound_callback),
            daemon=True,
        )
        dispatcher.start()
        try:
            server.serve_forever(poll_interval=0.2)
        except KeyboardInterrupt:
            pass
        finally:
            stopped.set()
            dispatcher.join(timeout=0.2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
