#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Offline WebSocket transport tests using a real stdio proxy child."""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from native_providers import NativeAdapterError  # noqa: E402
from native_websocket import WebSocketStdioProcess  # noqa: E402

PROXY = r"""import base64, hashlib, json, os, sys, time
def readexact(length):
    data = bytearray()
    while len(data) < length:
        part = sys.stdin.buffer.read(length - len(data))
        if not part: raise SystemExit(0)
        data.extend(part)
    return bytes(data)
def readframe():
    first, second = readexact(2)
    size = second & 127
    if size == 126: size = int.from_bytes(readexact(2), "big")
    elif size == 127: size = int.from_bytes(readexact(8), "big")
    mask = readexact(4) if second & 128 else b""
    payload = readexact(size)
    if mask: payload = bytes(value ^ mask[index % 4] for index, value in enumerate(payload))
    return first & 15, payload, bool(second & 128)
def frame(opcode, payload, fin=True):
    return bytes([(128 if fin else 0) | opcode, len(payload)]) + payload
def write(data):
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
request = bytearray()
while not request.endswith(b"\r\n\r\n"):
    request.extend(readexact(1))
headers = {}
for line in request.decode("latin-1").split("\r\n")[1:]:
    if ":" in line:
        name, value = line.split(":", 1)
        headers[name.lower()] = value.strip()
if not request.startswith(b"GET /rpc HTTP/1.1\r\n"): raise SystemExit(3)
if os.environ.get("WS_MODE") == "timeout":
    time.sleep(2)
    raise SystemExit(0)
accept = base64.b64encode(hashlib.sha1((headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n" +
       "Sec-WebSocket-Accept: " + accept + "\r\nx-codex-websocket-max-unfragmented-message-bytes: 2048\r\n\r\n").encode())
if os.environ.get("WS_MODE") == "oversize":
    write(bytes([129, 126]) + (2049).to_bytes(2, "big"))
    time.sleep(0.2)
    raise SystemExit(0)
body = b'{"method":"turn/started","params":{"turnId":"t-1"}}'
split = len(body) // 2
write(frame(1, body[:split], False) + frame(9, b"ping") + frame(0, body[split:]))
opcode, pong, pong_masked = readframe()
pong_ok = opcode == 10 and pong == b"ping"
opcode, payload, request_masked = readframe()
request = json.loads(payload.decode())
result = {"jsonrpc":"2.0", "id":request.get("id"), "result":{"method":request.get("method"), "pong":pong_ok, "masked":request_masked and pong_masked}}
write(frame(1, json.dumps(result, separators=(",", ":")).encode()))
while sys.stdin.buffer.read(1): pass
"""


class NativeWebSocketTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.proxy = self.root / "proxy.py"
        self.proxy.write_text(
            "#!/usr/bin/env -S uv run --script\n"
            '# /// script\n# requires-python = ">=3.11"\n# dependencies = []\n# ///\n'
            + textwrap.dedent(PROXY)
        )
        self.proxy.chmod(self.proxy.stat().st_mode | stat.S_IXUSR)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def process(
        self, *, timeout: float = 1.0, limit: int = 4096, mode: str = "normal"
    ) -> WebSocketStdioProcess:
        return WebSocketStdioProcess(
            [str(self.proxy)],
            cwd=str(self.root),
            env={**os.environ, "WS_MODE": mode},
            handshake_timeout=timeout,
            max_message_size=limit,
        )

    def test_upgrade_masked_json_ping_and_fragmented_server_message(self) -> None:
        process = self.process()
        try:
            item = process.read(1)
            self.assertIsNotNone(item)
            assert item is not None
            self.assertEqual(item[1]["method"], "turn/started")
            process.send({"jsonrpc": "2.0", "id": "rex-1", "method": "thread/start"})
            reply = process.read(1)
            self.assertIsNotNone(reply)
            assert reply is not None
            self.assertEqual(reply[1]["id"], "rex-1")
            self.assertEqual(
                reply[1]["result"],
                {"method": "thread/start", "pong": True, "masked": True},
            )
            self.assertIsNone(process.read(0.02))
        finally:
            process.close()

    def test_advertised_size_limit_rejects_oversized_frame(self) -> None:
        process = self.process(limit=4096, mode="oversize")
        try:
            with self.assertRaisesRegex(NativeAdapterError, "size limit"):
                process.read(1)
        finally:
            process.close()

    def test_http_upgrade_has_a_bounded_timeout(self) -> None:
        with self.assertRaisesRegex(NativeAdapterError, "timed out"):
            self.process(timeout=0.2, mode="timeout")


if __name__ == "__main__":
    unittest.main()
