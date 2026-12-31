"""Real Unix transport tests; no native models or external services."""

from dataclasses import asdict, replace
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from guard_binding import BindingError
from native_resolver import (
    ResolverConfig,
    ResolverClient,
    ResolverServer,
    ResolverService,
    dispatch_loop,
)
from provider_events import Event, Kind
from run_controller import ControllerStore, LaunchPlan
from test_guard_binding import spec, identity


class ResolverTests(unittest.TestCase):
    def test_resolver_dispatch_retries_durable_outbox_after_sender_failure(self):
        native, _ = self.ready()
        self.store.event(
            native,
            Event(Kind.RESULT, "turn-1", completed=True, success=True, result="final"),
        )
        stopped = threading.Event()
        attempts = []

        def send(key, body):
            attempts.append(key)
            if len(attempts) == 1:
                raise ValueError("temporary receiver config failure")
            stopped.set()
            return True

        thread = threading.Thread(
            target=dispatch_loop, args=(self.store, stopped, send)
        )
        thread.start()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], attempts[1])
        self.assertEqual(self.store.pending_outbox(), ())

    def test_dispatch_loop_survives_transient_sqlite_busy(self):
        native, _ = self.ready()
        self.store.event(
            native,
            Event(Kind.RESULT, "turn-1", completed=True, success=True, result="final"),
        )
        original = self.store.dispatch
        attempts = []

        def flaky(send):
            attempts.append(None)
            if len(attempts) == 1:
                raise sqlite3.OperationalError("database is locked")
            return original(send)

        stopped = threading.Event()

        def send(_key, _body):
            stopped.set()
            return True

        with patch.object(self.store, "dispatch", side_effect=flaky):
            thread = threading.Thread(
                target=dispatch_loop, args=(self.store, stopped, send)
            )
            thread.start()
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.store.pending_outbox(), ())

    def test_client_retries_only_explicit_sqlite_busy(self):
        with patch.object(
            self.client,
            "_call_once",
            side_effect=[sqlite3.OperationalError("database is locked"), {"ok": True}],
        ) as call_once:
            self.assertEqual(self.client.call("channel", op="resolve"), {"ok": True})
        self.assertEqual(call_once.call_count, 2)

        with patch.object(
            self.client, "_call_once", side_effect=BindingError("refused")
        ) as call_once:
            with self.assertRaises(BindingError):
                self.client.call("channel", op="event", event={})
        self.assertEqual(call_once.call_count, 1)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=str(Path("/tmp").resolve()), prefix="r"
        )
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.store = ControllerStore(root / "state/bindings.sqlite")
        self.control, self.requester = "c" * 64, "r" * 64
        self.config = ResolverConfig(
            root / "service/resolver.sock",
            self.store.path,
            root / "control.key",
            root / "requester.key",
            "requester-one",
        )
        self.assertLess(len(os.fsencode(self.config.socket_path)), 100)
        for path, value in (
            (self.config.control_key_file, self.control),
            (self.config.requester_key_file, self.requester),
        ):
            path.write_text(value)
            path.chmod(0o600)
        self.service = ResolverService(
            self.store, self.control, self.requester, "requester-one"
        )
        self.server = ResolverServer(self.config.socket_path, self.service)
        self.thread = threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.client = ResolverClient(self.config)

    def ready(self, name="one"):
        run = spec(name)
        native = identity(run)
        self.store.attach(
            LaunchPlan(run, "offline", None, None, "connection-1", "digest")
        )
        self.store.bind(run.run_id, native)
        self.store.admit_turn(
            native,
            "turn-1",
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        return native, self.client.mount(native, "turn-1")

    def test_unknown_identity_env_and_capability_cannot_mount_or_emit(self):
        native = identity(spec("one"))
        with patch.dict(
            os.environ, {"GROKBOT_TASK_ID": "one", "GROKBOT_CALLBACK": "other"}
        ):
            with self.assertRaises(BindingError):
                self.client.mount(native, "turn-1")
        native, channel = self.ready()
        for auth in ("wrong", self.requester):
            with self.assertRaises(BindingError):
                self.client.call(
                    auth, op="mount", identity=asdict(native), turn="turn-1"
                )
        with self.assertRaises(BindingError):
            self.client.event(channel, Event(Kind.STOP, "other-turn"))

    def test_question_answer_and_uncertain_delivery_never_blindly_resend(self):
        native, channel = self.ready()
        event = Event(
            Kind.QUESTION, "turn-1", request_id="q1", payload={"question": "choose"}
        )
        self.assertTrue(self.client.event(channel, event))
        self.assertEqual(len(self.store.pending_outbox()), 1)
        with self.assertRaises(BindingError):
            self.client.call(
                channel,
                op="answer",
                request_id="q1",
                answer={"answers": {"choose": "yes"}},
            )
        with self.assertRaises(BindingError):
            self.client.answer("one", 1, "turn-1", "q1", {"accepted": True})
        self.client.answer("one", 1, "turn-1", "q1", {"answers": {"choose": "yes"}})
        self.assertEqual(
            self.client.call(channel, op="answers")["answers"],
            [["q1", {"answers": {"choose": "yes"}}]],
        )
        self.client.call(channel, op="answer_receipt", request_id="q1", delivered=False)
        self.assertEqual(self.client.call(channel, op="answers")["answers"], [])
        self.assertIsNone(
            self.client.event(
                channel, Event(Kind.RESULT, "turn-1", completed=True, success=True)
            )
        )
        self.assertEqual(
            self.store.resolve(native, "turn-1", allow_waiting=True).state, "waiting"
        )

    def test_same_cwd_concurrent_channels_keep_exact_owners(self):
        _, one = self.ready()
        _, two = self.ready("two")
        for channel, name in ((one, "one"), (two, "two")):
            result = self.client.call(channel, op="resolve")
            self.assertEqual(
                (result["run_id"], result["requester"], result["rex_block"]),
                (name, f"requester-{name}", f"block-{name}"),
            )
        with self.assertRaises(BindingError):
            self.client.answer("two", 1, "turn-1", "q1", {"answer": "yes"})

    def test_answer_lost_receipt_retry_is_idempotent_but_conflict_refuses(self):
        _, channel = self.ready()
        self.client.event(
            channel,
            Event(
                Kind.QUESTION, "turn-1", request_id="q1", payload={"question": "choose"}
            ),
        )
        for _ in range(2):
            self.client.answer("one", 1, "turn-1", "q1", {"answer": "yes"})
        with self.assertRaises(BindingError):
            self.client.answer("one", 1, "turn-1", "q1", {"answer": "no"})
        self.assertEqual(len(self.client.call(channel, op="answers")["answers"]), 1)
        self.assertEqual(self.client.call(channel, op="answers")["answers"], [])

    def test_failed_answer_does_not_claim_unsent_batch_and_restart_retains_it(self):
        native, channel = self.ready()
        for request in ("q1", "q2"):
            self.client.event(
                channel,
                Event(
                    Kind.QUESTION,
                    "turn-1",
                    request_id=request,
                    payload={"question": request},
                ),
            )
            self.client.answer("one", 1, "turn-1", request, {"answer": "yes"})
        first = self.client.call(channel, op="answers")["answers"]
        self.assertEqual(first, [["q1", {"answer": "yes"}]])
        self.client.call(channel, op="answer_receipt", request_id="q1", delivered=False)
        self.store.fence_all()
        bound = self.store.resume(
            native, validate_ticket=lambda _: True, validate_config=lambda _: True
        )
        self.assertEqual((bound.state, bound.current_turn), ("waiting", "turn-1"))
        channel = self.client.mount(native, "turn-1")
        self.assertEqual(
            self.client.call(channel, op="answers")["answers"],
            [["q2", {"answer": "yes"}]],
        )
        self.client.call(channel, op="answer_receipt", request_id="q2", delivered=True)
        self.assertIsNone(
            self.client.event(
                channel, Event(Kind.RESULT, "turn-1", completed=True, success=True)
            )
        )

    def test_remount_and_restart_fence_old_live_channels(self):
        native, channel = self.ready()
        newer = self.client.mount(native, "turn-1")
        with self.assertRaises(BindingError):
            self.client.call(channel, op="resolve")
        self.assertEqual(self.client.call(newer, op="resolve")["run_id"], "one")
        self.store.fence_all()
        with self.assertRaises(BindingError):
            self.client.call(newer, op="resolve")
        with self.assertRaises(BindingError):
            self.client.mount(replace(native, connection_id="new-unproven"), "turn-1")

    def test_stale_socket_is_removed_and_server_restarts(self):
        native, _ = self.ready()
        self.server.shutdown()
        self.server.server_close()
        stale = socket.socket(socket.AF_UNIX)
        stale.bind(str(self.config.socket_path))
        stale.close()

        restarted = ResolverServer(self.config.socket_path, self.service)
        self.addCleanup(restarted.server_close)
        restarted_thread = threading.Thread(
            target=restarted.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        restarted_thread.start()
        self.addCleanup(restarted.shutdown)
        channel = self.client.mount(native, "turn-1")
        self.assertEqual(self.client.call(channel, op="resolve")["run_id"], "one")

    def test_second_server_does_not_fence_active_runs(self):
        native, _ = self.ready()
        self.assertEqual(
            self.store.resolve(native, "turn-1", allow_waiting=True).state, "admitted"
        )

        # Exercise the same construction path as main: the lifetime lock and bind
        # fail before the fence operation can run.
        config = self.config
        with (
            patch("native_resolver.ResolverConfig.load", return_value=config),
            patch(
                "native_resolver.private_read",
                side_effect=[self.control.encode(), self.requester.encode()],
            ),
            self.assertRaises(OSError),
        ):
            from native_resolver import main

            main(["--config", str(config.registry)])
        self.assertEqual(
            self.store.resolve(native, "turn-1", allow_waiting=True).state, "admitted"
        )

    def test_close_does_not_unlink_replacement_socket_inode(self):
        path = self.config.socket_path
        path.unlink()
        replacement = socket.socket(socket.AF_UNIX)
        replacement.bind(str(path))
        replacement.close()
        replacement_inode = path.lstat().st_ino

        self.server.server_close()
        self.assertTrue(path.exists())
        self.assertEqual(path.lstat().st_ino, replacement_inode)

    def test_malformed_event_cannot_assert_success_or_route_recipient(self):
        _, channel = self.ready()
        for update in (
            {"success": "yes"},
            {"requester": "other"},
            {"usage": {"value": "true", "reason": "fake"}},
        ):
            value = asdict(Event(Kind.RESULT, "turn-1", completed=True, success=True))
            value.update(update)
            with self.assertRaises(BindingError):
                self.client.call(channel, op="event", event=value)
        self.assertEqual(self.store.pending_outbox(), ())


if __name__ == "__main__":
    unittest.main()
