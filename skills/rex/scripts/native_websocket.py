#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""RFC 6455 transport over the Codex app-server proxy's stdio byte stream."""

from __future__ import annotations

import base64
import hashlib
import json
import queue
import secrets
import subprocess
import threading
from collections import deque
from typing import Any, Mapping, Sequence, cast

from native_providers import MAX_FRAME, NativeAdapterError, StdioProcess

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
HANDSHAKE_LIMIT = 16_384
HANDSHAKE_TIMEOUT = 5.0
DEFAULT_MESSAGE_LIMIT = MAX_FRAME


class WebSocketStdioProcess(StdioProcess):
    """JSON-RPC process-compatible wrapper with a local WebSocket handshake.

    `codex app-server proxy` copies bytes between stdio and the Unix control
    socket. The daemon endpoint is WebSocket at `/rpc`, so JSON-RPC messages
    must be carried in RFC 6455 text frames rather than newline-delimited JSON.
    """

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        env: Mapping[str, str],
        handshake_timeout: float = HANDSHAKE_TIMEOUT,
        max_message_size: int = DEFAULT_MESSAGE_LIMIT,
    ):
        if (
            not argv
            or not isinstance(argv[0], str)
            or not argv[0]
            or any(not isinstance(part, str) for part in argv)
        ):
            raise ValueError("native command must be a nonempty argv")
        self.argv = list(argv)
        self.process = subprocess.Popen(
            self.argv,
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self.frames: queue.Queue[tuple[str, object]] = queue.Queue(maxsize=128)
        self.stderr_tail: deque[bytes] = deque()
        self.stderr_size = 0
        self.write_lock = threading.Lock()
        self.closed = False
        self.max_message_size = max_message_size
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stderr_thread.start()
        try:
            self._handshake(handshake_timeout)
        except Exception:
            self.close()
            raise
        self._stdout_thread = threading.Thread(target=self._read_websocket, daemon=True)
        self._stdout_thread.start()

    def _write_bytes(self, data: bytes) -> None:
        if self.closed or self.process.poll() is not None:
            raise NativeAdapterError("native WebSocket process is not alive")
        assert self.process.stdin
        with self.write_lock:
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise NativeAdapterError("native WebSocket input closed") from exc

    def _read_http_headers(self) -> bytes:
        assert self.process.stdout
        buffer = bytearray()
        while not buffer.endswith(b"\r\n\r\n"):
            part = self.process.stdout.read(1)
            if not part:
                raise NativeAdapterError("WebSocket proxy closed during HTTP upgrade")
            buffer.extend(part)
            if len(buffer) > HANDSHAKE_LIMIT:
                raise NativeAdapterError("WebSocket HTTP response exceeded size limit")
        return bytes(buffer)

    def _handshake(self, timeout: float) -> None:
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        request = (
            "GET /rpc HTTP/1.1\r\n"
            "Host: localhost\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        ).encode("ascii")
        self._write_bytes(request)
        completed: queue.Queue[tuple[bytes | None, BaseException | None]] = queue.Queue(
            1
        )

        def receive_headers() -> None:
            try:
                completed.put((self._read_http_headers(), None))
            except BaseException as exc:
                completed.put((None, exc))

        threading.Thread(target=receive_headers, daemon=True).start()
        try:
            response, error = completed.get(timeout=timeout)
        except queue.Empty as exc:
            raise NativeAdapterError("WebSocket HTTP upgrade timed out") from exc
        if error is not None:
            raise NativeAdapterError(
                f"WebSocket HTTP upgrade failed: {error}"
            ) from error
        assert response is not None
        lines = response.decode("latin-1").split("\r\n")
        if not lines or lines[0].split(" ", 2)[1:2] != ["101"]:
            raise NativeAdapterError("WebSocket server did not accept HTTP upgrade")
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        connection_tokens = {
            token.strip().lower() for token in headers.get("connection", "").split(",")
        }
        if (
            headers.get("upgrade", "").lower() != "websocket"
            or "upgrade" not in connection_tokens
        ):
            raise NativeAdapterError("WebSocket upgrade response headers were invalid")
        expected = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if headers.get("sec-websocket-accept") != expected:
            raise NativeAdapterError("WebSocket accept key did not match request")
        advertised = headers.get("x-codex-websocket-max-unfragmented-message-bytes")
        if advertised is not None:
            try:
                self.max_message_size = min(self.max_message_size, int(advertised))
            except ValueError as exc:
                raise NativeAdapterError(
                    "WebSocket size limit header was invalid"
                ) from exc
        if self.max_message_size < 1:
            raise NativeAdapterError("WebSocket message size limit must be positive")

    def _read_exact(self, length: int) -> bytes:
        assert self.process.stdout
        chunks = bytearray()
        while len(chunks) < length:
            chunk = self.process.stdout.read(length - len(chunks))
            if not chunk:
                raise NativeAdapterError("WebSocket proxy closed during frame")
            chunks.extend(chunk)
        return bytes(chunks)

    def _send_frame(self, opcode: int, payload: bytes, *, fin: bool = True) -> None:
        if len(payload) > self.max_message_size:
            raise NativeAdapterError("outgoing WebSocket message exceeded size limit")
        first = (0x80 if fin else 0) | opcode
        mask = secrets.token_bytes(4)
        size = len(payload)
        if size < 126:
            header = bytes((first, 0x80 | size))
        elif size <= 0xFFFF:
            header = bytes((first, 0x80 | 126)) + size.to_bytes(2, "big")
        else:
            header = bytes((first, 0x80 | 127)) + size.to_bytes(8, "big")
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self._write_bytes(header + mask + masked)

    def send(self, value: Mapping[str, Any]) -> None:
        payload = json.dumps(value, separators=(",", ":")).encode("utf-8")
        self._send_frame(0x1, payload)

    def _recv_frame(self) -> tuple[bool, int, bytes]:
        first, second = self._read_exact(2)
        fin = bool(first & 0x80)
        if first & 0x70:
            raise NativeAdapterError("unsupported WebSocket extension bits")
        opcode = first & 0x0F
        masked = bool(second & 0x80)
        length = second & 0x7F
        if length == 126:
            length = int.from_bytes(self._read_exact(2), "big")
        elif length == 127:
            length = int.from_bytes(self._read_exact(8), "big")
            if length >> 63:
                raise NativeAdapterError("invalid WebSocket 64-bit frame length")
        if opcode >= 0x8 and (not fin or length > 125):
            raise NativeAdapterError("invalid WebSocket control frame")
        if length > self.max_message_size:
            raise NativeAdapterError("incoming WebSocket frame exceeded size limit")
        if masked:
            raise NativeAdapterError("server sent a masked WebSocket frame")
        return fin, opcode, self._read_exact(length)

    def _emit_text(self, payload: bytes) -> None:
        try:
            value = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise NativeAdapterError("invalid JSON WebSocket text message") from exc
        if not isinstance(value, dict) or not all(
            isinstance(key, str) for key in value
        ):
            raise NativeAdapterError("native WebSocket JSON message is not an object")
        try:
            self.frames.put(("frame", cast(dict[str, Any], value)), timeout=1)
        except queue.Full as exc:
            raise NativeAdapterError("native WebSocket event queue overflow") from exc

    def _read_websocket(self) -> None:
        fragmented_opcode: int | None = None
        fragments = bytearray()
        try:
            while True:
                fin, opcode, payload = self._recv_frame()
                if opcode == 0x9:
                    self._send_frame(0xA, payload)
                    continue
                if opcode == 0xA:
                    continue
                if opcode == 0x8:
                    try:
                        self._send_frame(0x8, payload)
                    except NativeAdapterError:
                        pass
                    self.frames.put(("exit", self.process.poll()), timeout=1)
                    return
                if opcode == 0x1:
                    if fragmented_opcode is not None:
                        raise NativeAdapterError("nested WebSocket data fragments")
                    if fin:
                        self._emit_text(payload)
                    else:
                        fragmented_opcode = opcode
                        fragments = bytearray(payload)
                elif opcode == 0x0:
                    if fragmented_opcode != 0x1:
                        raise NativeAdapterError(
                            "unexpected WebSocket continuation frame"
                        )
                    fragments.extend(payload)
                    if len(fragments) > self.max_message_size:
                        raise NativeAdapterError(
                            "fragmented WebSocket message exceeded size limit"
                        )
                    if fin:
                        self._emit_text(bytes(fragments))
                        fragments.clear()
                        fragmented_opcode = None
                else:
                    raise NativeAdapterError("unsupported WebSocket data opcode")
        except (NativeAdapterError, OSError, ValueError) as exc:
            try:
                self.frames.put(("error", str(exc)), timeout=1)
            except queue.Full:
                pass

    def read(self, timeout: float | None = None) -> tuple[str, dict[str, Any]] | None:
        try:
            kind, value = self.frames.get(timeout=timeout)
        except queue.Empty:
            if self.process.poll() is not None:
                raise NativeAdapterError(
                    f"native WebSocket process exited ({self.process.returncode})"
                )
            return None
        if kind == "error":
            raise NativeAdapterError(str(value))
        if kind == "exit":
            raise NativeAdapterError(f"native WebSocket process exited ({value})")
        if not isinstance(value, dict):
            raise NativeAdapterError("native WebSocket frame was not an object")
        return kind, cast(dict[str, Any], value)

    def _read_stderr(self) -> None:
        assert self.process.stderr
        while chunk := self.process.stderr.read(4096):
            self.stderr_tail.append(chunk)
            self.stderr_size += len(chunk)
            while self.stderr_size > 65_536 and self.stderr_tail:
                self.stderr_size -= len(self.stderr_tail.popleft())

    def close(self) -> None:
        if self.closed:
            return
        if self.process.poll() is None:
            try:
                self._send_close_frame()
            except (NativeAdapterError, OSError):
                pass
            self.closed = True
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        else:
            self.closed = True
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream:
                stream.close()

    def _send_close_frame(self) -> None:
        payload = (1000).to_bytes(2, "big")
        # close() sets the flag first, so this needs a direct masked write.
        mask = secrets.token_bytes(4)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
        self._write_bytes(bytes((0x88, 0x80 | len(payload))) + mask + masked)
