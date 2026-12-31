#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Offline durable callback receiver and sender contract tests."""

import json
import http.client
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import callback_receiver as receiver
import grokbot_callback as callback


class ReceiverTests(unittest.TestCase):
    def test_bound_bootstrap_or_wrapper_rejection_uses_native_schema(self):
        key = "a" * 64
        self.assertTrue(
            callback.send_bound_callback(
                key, self.body(key, event="run_rejected", schema="rex.run.v1")
            )
        )
        self.assertFalse(
            callback.send_bound_callback(
                "b" * 64, self.body("b" * 64, event="run_rejected")
            )
        )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.store = receiver.ReceiverStore(self.root / "state.sqlite3")
        self.secret = b"Bearer local-test-secret"
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), receiver.make_handler(self.store, self.secret)
        )
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.config = self.root / "callback.env"
        self.config.write_text(
            f"GROKBOT_WEBHOOK_URL=http://127.0.0.1:{self.server.server_port}/callback\n"
            'GROKBOT_WEBHOOK_HEADER="Authorization: Bearer local-test-secret"\n'
        )
        self.config.chmod(0o600)
        self.config_patch = patch.object(callback, "CONFIG", self.config)
        self.config_patch.start()
        self.addCleanup(self.config_patch.stop)
        self.secret_file = self.root / "skills-local-rex-callback-receiver.key"
        self.secret_file.write_bytes(self.secret)
        self.secret_file.chmod(0o600)
        self.bound = self.root / "bound-callback.json"
        self.bound.write_text(
            json.dumps(
                {
                    "schema": "rex.bound-callback.v1",
                    "project": "skills",
                    "environment": "local",
                    "purpose": "per-62-callback",
                    "url": f"http://127.0.0.1:{self.server.server_port}/callback",
                    "header": "Authorization",
                    "secret_file": str(self.secret_file),
                }
            )
        )
        self.bound.chmod(0o600)
        bounded = patch.object(callback, "BOUND_CONFIG", self.bound)
        bounded.start()
        self.addCleanup(bounded.stop)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def body(self, key, **fields):
        return {
            "event": "run_finished",
            "delivery_key": key,
            "last_message": "done",
            **fields,
        }

    def test_commit_receipt_duplicate_and_conflict(self):
        key = "a" * 64
        body = self.body(key)
        first = self.store.accept(key, body)
        second = self.store.accept(key, body)
        self.assertEqual(first["accepted"], True)
        self.assertEqual(first["key"], key)
        self.assertEqual(second["duplicate"], True)
        self.assertEqual(self.store.pending(), [(key, body)])
        with self.assertRaisesRegex(receiver.ReceiverError, "conflicting"):
            self.store.accept(key, self.body(key, last_message="changed"))

    def test_usage_limit_filter_keeps_accepted_result(self):
        key = "b" * 64
        result = self.store.accept(
            key, self.body(key, usage_limit=True, last_message="")
        )
        self.assertTrue(result["accepted"])
        self.assertFalse(result["should_notify"])
        self.assertEqual(self.store.pending(), [])
        self.assertFalse(
            self.store.accept(key, self.body(key, usage_limit=True, last_message=""))[
                "should_notify"
            ]
        )

    def test_needs_input_key_is_preserved_and_never_suppressed(self):
        key = "needs_input:" + "c" * 64
        body = self.body(key, event="needs_input", usage_limit=True, last_message="")
        self.assertTrue(callback.send_bound_callback(key, body))
        pending = self.store.pending()
        self.assertEqual(pending[0][0], key)
        self.assertEqual(pending[0][1]["event"], "needs_input")

    def test_usage_limit_run_with_meaningful_request_stays_notifiable(self):
        key = "f" * 64
        result = self.store.accept(
            key,
            self.body(
                key, usage_limit=True, last_message="", prompt_text="Please help"
            ),
        )
        self.assertTrue(result["should_notify"])

    def test_rejects_symlinked_state_parent(self):
        real = self.root / "real"
        real.mkdir(mode=0o700)
        link = self.root / "link"
        link.symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlink"):
            receiver.ReceiverStore(link / "state.sqlite3")

    def test_http_rejects_malformed_json_body(self):
        connection = http.client.HTTPConnection(
            "127.0.0.1", self.server.server_port, timeout=2
        )
        try:
            connection.request(
                "POST",
                "/callback",
                body=b"not-json",
                headers={
                    "Authorization": self.secret.decode(),
                    "Idempotency-Key": "a" * 64,
                    "Content-Type": "application/json",
                },
            )
            response = connection.getresponse()
            response.read()
            self.assertEqual(response.status, 400)
        finally:
            connection.close()

    def test_sender_requires_matching_explicit_durable_receipt(self):
        key = "c" * 64
        self.assertTrue(callback.send_bound_callback(key, self.body(key)))
        self.assertEqual(self.store.pending()[0][0], key)

    def test_sender_rejects_plain_2xx_and_wrong_key_receipt(self):
        class Handler(receiver.make_handler(self.store, self.secret)):
            def do_POST(self):
                self.send_response(200)
                self.end_headers()

        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.config.write_text(
            f"GROKBOT_WEBHOOK_URL=http://127.0.0.1:{self.server.server_port}/callback\n"
            'GROKBOT_WEBHOOK_HEADER="Authorization: Bearer local-test-secret"\n'
        )
        key = "d" * 64
        self.assertFalse(callback.send_bound_callback(key, self.body(key)))

    def test_sender_rejects_key_mismatch_before_network(self):
        with self.assertRaisesRegex(ValueError, "does not match"):
            callback.send_bound_callback("e" * 64, self.body("f" * 64))

    def _downstream(self, accepted_keys, seen):
        class Handler(receiver.BaseHTTPRequestHandler):
            def do_POST(self):
                key = self.headers["Idempotency-Key"]
                seen.append(key)
                length = int(self.headers["Content-Length"])
                self.rfile.read(length)
                accepted = key in accepted_keys
                payload = json.dumps({"accepted": accepted, "key": key}).encode()
                self.send_response(200 if accepted else 422)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format, *args):
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def close_downstream():
            server.shutdown()
            server.server_close()
            thread.join()

        self.addCleanup(close_downstream)
        return f"http://127.0.0.1:{server.server_port}/callback"

    def test_dispatch_marks_delivered_durably_and_does_not_resend(self):
        key = "a" * 64
        self.store.accept(key, self.body(key))
        url = self._downstream({key}, [])
        self.assertEqual(
            receiver.dispatch_pending(self.store, url, "Authorization", b"secret"), 1
        )
        reopened = receiver.ReceiverStore(self.root / "state.sqlite3")
        self.assertEqual(reopened.pending(), [])
        self.assertEqual(
            receiver.dispatch_pending(reopened, url, "Authorization", b"secret"), 0
        )

    def test_dispatch_round_robin_skips_permanent_rejections_after_first_100(self):
        keys = [f"{index:064x}" for index in range(1, 102)]
        for key in keys:
            self.store.accept(key, self.body(key))
        seen = []
        url = self._downstream({keys[-1]}, seen)
        first = receiver.dispatch_pending(self.store, url, "Authorization", b"secret")
        self.assertEqual(first, 0)
        self.assertEqual(len(seen), 100)
        second = receiver.dispatch_pending(self.store, url, "Authorization", b"secret")
        self.assertEqual(second, 1)
        self.assertEqual(seen[-1], keys[-1])
        self.assertEqual(
            self.store.pending(), [(key, self.body(key)) for key in keys[:-1]]
        )

    def test_dispatch_rejects_plain_http_to_remote_hosts(self):
        with self.assertRaisesRegex(ValueError, "Invalid downstream"):
            receiver.dispatch_pending(
                self.store, "http://example.com/callback", "Authorization", b"secret"
            )


if __name__ == "__main__":
    unittest.main()
