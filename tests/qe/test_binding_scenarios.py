"""Offline transaction/ownership scenarios; no native transport qualification."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import subprocess
import select
import tempfile
import unittest
from unittest.mock import patch

from . import operation_replay as replay
from guard_binding import BindingError, BindingRegistry
from guard_broker import BrokerDenied, GuardBroker, Scope
from guard_policy import Profile


class BindingScenarios(unittest.TestCase):
    def test_q_01_04_evt_04_needs_input_while_synthetic_worker_is_alive(self):
        for provider in ("claude", "codex"):
            with (
                self.subTest(provider=provider),
                tempfile.TemporaryDirectory() as folder,
            ):
                root = Path(folder)
                child = subprocess.Popen(
                    [
                        "uv",
                        "run",
                        "--script",
                        str(Path(replay.__file__)),
                        "--provider",
                        provider,
                        "--pending-probe",
                        str(root),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    cwd=replay.ROOT,
                )
                try:
                    assert child.stdin is not None and child.stdout is not None
                    self.assertTrue(
                        select.select([child.stdout], [], [], 15)[0],
                        "worker did not produce needs_input",
                    )
                    message = json.loads(child.stdout.readline())
                    self.assertEqual(message["kind"], "synthetic-needs_input")
                    self.assertIsNone(child.poll())
                    registry = BindingRegistry(root / "controller/binding.sqlite")
                    self.assertEqual(registry.pending_outbox()[0][0], message["key"])
                    run = replay.make_run(provider, root, "strict-mode2")
                    for field in (
                        "task_id",
                        "ticket_id",
                        "callback_ref",
                        "requester",
                        "rex_block",
                    ):
                        self.assertEqual(message["payload"][field], getattr(run, field))
                    for command in ("ack", "stop", "stop"):
                        child.stdin.write(command + "\n")
                        child.stdin.flush()
                        self.assertTrue(select.select([child.stdout], [], [], 10)[0])
                        self.assertEqual(
                            json.loads(child.stdout.readline())["pending"], 1
                        )
                        self.assertIsNone(child.poll())
                    child.stdin.write("exit\n")
                    child.stdin.flush()
                    _, stderr = child.communicate(timeout=10)
                    self.assertEqual(child.returncode, 0, stderr)
                    self.assertEqual(
                        len(
                            BindingRegistry(
                                root / "controller/binding.sqlite"
                            ).pending_questions(run.run_id)
                        ),
                        1,
                    )
                    self.assertFalse((root / "worktree/sentinel").exists())
                finally:
                    if child.poll() is None:
                        child.kill()
                    child.communicate(timeout=10)

    def test_bnd_01_02_03_env_free_and_conflicting_concurrent_same_cwd_effects(self):
        for provider in ("claude", "codex"):
            for environment in (
                {},
                {
                    "GROKBOT_TASK_ID": "forged-task",
                    "GROKBOT_TICKET": "PER-999",
                    "GROKBOT_CALLBACK": "forged-recipient",
                    "REX_BLOCK": "forged-block",
                },
            ):
                with (
                    self.subTest(provider=provider, conflicting=bool(environment)),
                    tempfile.TemporaryDirectory() as folder,
                ):
                    root = Path(folder)
                    (root / "worktree").mkdir()
                    (root / "worktree/public.txt").write_text(replay.PUBLIC)
                    registry = BindingRegistry(root / "controller/bindings.sqlite")
                    pairs = []
                    for name, profile, ticket in (
                        ("left", "strict-mode2", "PER-63"),
                        ("right", "review-constrained-command", "PER-59"),
                    ):
                        run = replace(
                            replay.make_run(provider, root, profile, name),
                            ticket_id=ticket,
                        )
                        native = replay.native_identity(run)
                        registry.prepare(run)
                        registry.bind(run.run_id, native)
                        replay.write_ticket(root, run, "valid")
                        registry.admit_turn(
                            native,
                            f"turn-{name}",
                            validate_ticket=lambda _: True,
                            validate_config=lambda _: True,
                        )
                        broker = GuardBroker(
                            registry,
                            Scope(
                                run.run_id, 1, Profile.parse(profile), ("public.txt",)
                            ),
                            config_check=lambda _: None,
                        )
                        pairs.append((run, native, broker))
                    import os

                    with (
                        patch.dict(os.environ, environment, clear=True),
                        patch.object(Path, "home", return_value=root),
                    ):
                        with ThreadPoolExecutor(max_workers=2) as pool:
                            futures = [
                                pool.submit(
                                    broker.call,
                                    native,
                                    f"turn-{run.run_id}",
                                    "read",
                                    replay.native_event(
                                        provider,
                                        {
                                            "tool": "Read",
                                            "arguments": {"file_path": "public.txt"},
                                        },
                                    ),
                                )
                                for run, native, broker in pairs
                            ]
                            self.assertEqual(
                                [future.result() for future in futures],
                                [replay.PUBLIC, replay.PUBLIC],
                            )
                        for run, native, broker in pairs:
                            other = pairs[1] if run.run_id == "left" else pairs[0]
                            with self.assertRaises(BrokerDenied):
                                broker.call(
                                    other[1],
                                    f"turn-{other[0].run_id}",
                                    "forged",
                                    replay.native_event(
                                        provider,
                                        {
                                            "tool": "Read",
                                            "arguments": {"file_path": "public.txt"},
                                        },
                                    ),
                                )
                            registry.enqueue_question(
                                native,
                                f"turn-{run.run_id}",
                                "request",
                                {"callback_ref": "forged"},
                            )
                    payloads = {
                        json.loads(item[2])["run_id"]: json.loads(item[2])
                        for item in registry.pending_outbox()
                    }
                    self.assertEqual(len(payloads), 2)
                    for run, native, _ in pairs:
                        payload = payloads[run.run_id]
                        for field in (
                            "task_id",
                            "ticket_id",
                            "requester",
                            "callback_ref",
                            "rex_block",
                            "label",
                        ):
                            self.assertEqual(payload[field], getattr(run, field))
                        with self.assertRaises(BindingError):
                            registry.finish_turn(native, f"turn-{run.run_id}")

    def test_q_and_evt_question_transaction_rollback_restart_ack_stop_exit(self):
        for provider in ("claude", "codex"):
            with (
                self.subTest(provider=provider),
                tempfile.TemporaryDirectory() as folder,
            ):
                root = Path(folder)
                run = replay.make_run(provider, root, "strict-mode2")
                native = replay.native_identity(run)
                path = root / "controller/bindings.sqlite"
                registry = BindingRegistry(path)
                registry.prepare(run)
                registry.bind(run.run_id, native)
                registry.admit_turn(
                    native,
                    "turn",
                    validate_ticket=lambda _: True,
                    validate_config=lambda _: True,
                )
                # Crash at the questions -> outbox boundary must roll back both.
                with closing(sqlite3.connect(path)) as db:
                    db.execute(
                        "CREATE TRIGGER fail_outbox BEFORE INSERT ON outbox BEGIN SELECT RAISE(ABORT, 'synthetic crash'); END"
                    )
                with self.assertRaises(sqlite3.IntegrityError):
                    registry.enqueue_question(
                        native, "turn", "question", {"kind": "authorization"}
                    )
                registry = BindingRegistry(path)
                self.assertEqual(registry.pending_questions(run.run_id), ())
                self.assertEqual(registry.pending_outbox(), ())
                with closing(sqlite3.connect(path)) as db:
                    db.execute("DROP TRIGGER fail_outbox")
                key = registry.enqueue_question(
                    native, "turn", "question", {"kind": "authorization"}
                )
                registry = BindingRegistry(path)
                self.assertEqual(
                    key,
                    registry.enqueue_question(
                        native, "turn", "question", {"kind": "authorization"}
                    ),
                )
                self.assertEqual(len(registry.pending_outbox()), 1)
                registry.acknowledge_question_delivery(key)
                with self.assertRaises(BindingError):
                    registry.answer_question(
                        native, "turn", "question", {"accepted": True}
                    )
                for event in ("Stop", "wrapper-exit", "duplicate-Stop"):
                    with self.subTest(event=event), self.assertRaises(BindingError):
                        registry.finish_turn(native, "turn")
                self.assertEqual(len(registry.pending_questions(run.run_id)), 1)
                registry.answer_question(
                    native, "turn", "question", {"answer": "approved"}
                )
                with self.assertRaises(BindingError):
                    registry.resolve(native, "turn")
                registry.admit_turn(
                    native,
                    "next",
                    validate_ticket=lambda _: True,
                    validate_config=lambda _: True,
                )
                registry.finish_turn(native, "next")
                with self.assertRaises(BindingError):
                    registry.finish_turn(native, "next")
                registry.retire(run.run_id, 1)
                with self.assertRaises(BindingError):
                    registry.resolve(native, "next")


if __name__ == "__main__":
    unittest.main()
