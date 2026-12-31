#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Offline controller scenarios; these are not native route qualification."""

import json
import tempfile
import threading
import time
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from functools import partial
from pathlib import Path
from unittest.mock import Mock, patch

from guard_binding import BindingError
from provider_events import Event, Kind, UsageEvidence
from run_controller import ControllerStore, LaunchPlan, LeaseHeartbeat, RunController
from test_guard_binding import identity, spec


class ControllerTests(unittest.TestCase):
    def test_failure_path_transactions_retry_busy_before_writing(self):
        for method in (
            "attach",
            "abort_bootstrap",
            "controller_failure",
            "record_serving",
            "suspend",
            "close_model_authority",
        ):
            with self.subTest(method=method):
                plan = self.plan(method)
                if method == "attach":
                    operation = partial(self.store.attach, plan)
                elif method == "abort_bootstrap":
                    self.store.attach(plan)
                    operation = partial(self.store.abort_bootstrap, plan.spec, "failed")
                else:
                    native = self.ready(method)
                    if method == "controller_failure":
                        operation = partial(
                            self.store.controller_failure,
                            plan.spec,
                            "turn-1",
                            "transport failed",
                        )
                    elif method == "record_serving":
                        operation = partial(
                            self.store.record_serving,
                            native,
                            "turn-1",
                            dict.fromkeys(
                                (
                                    "client_build",
                                    "server_build",
                                    "server_instance",
                                    "transport_instance",
                                    "serving_reason",
                                )
                            ),
                        )
                    elif method == "suspend":
                        operation = partial(self.store.suspend, plan.spec.run_id)
                    else:
                        self.store.event(native, self.result())
                        operation = partial(self.store.close_model_authority, native)
                connect = self.store._connect
                calls = 0

                def contended():
                    nonlocal calls
                    calls += 1
                    if calls <= 2:
                        raise sqlite3.OperationalError("database is locked")
                    return connect()

                with patch.object(self.store, "_connect", side_effect=contended):
                    operation()
                self.assertGreaterEqual(calls, 3)

    def test_sleep_gap_renews_waiting_lease_before_answer_resumes_run(self):
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                native = self.ready(provider, provider)
                self.store.event(
                    native,
                    Event(Kind.QUESTION, "turn-1", request_id="sleep-question"),
                )
                failure = Mock()
                beat = self.heartbeat(native, on_failure=failure)
                self.assertTrue(beat.tick())
                # No intermediate ticks: the host slept far past the lease.
                self.now += 3600
                self.assertTrue(beat.tick())
                failure.assert_not_called()
                self.assertGreater(beat.lease_until, self.now)
                self.store.queue_native_answer(
                    native, "turn-1", "sleep-question", {"answer": "continue"}
                )
                self.assertEqual(
                    self.store.claim_native_answers(native, "turn-1"),
                    (("sleep-question", {"answer": "continue"}),),
                )
                self.store.native_answer_receipt(
                    native, "turn-1", "sleep-question", delivered=True
                )
                self.assertEqual(self.store.resolve(native, "turn-1").state, "admitted")
                self.assertIsNotNone(self.store.event(native, self.result()))

    def test_sleep_gap_cannot_renew_fenced_waiting_owner(self):
        native = self.ready()
        self.store.event(native, Event(Kind.QUESTION, "turn-1", request_id="q1"))
        failure = Mock()
        beat = self.heartbeat(native, on_failure=failure)
        self.assertTrue(beat.tick())
        self.now += 3600
        self.store.fence_all()
        self.assertFalse(beat.tick())
        failure.assert_called_once()

    def test_heartbeat_retries_busy_and_keeps_live_lease_but_not_dead_one(self):
        native = self.ready()
        delays = []
        failure = Mock()
        beat = self.heartbeat(native, on_failure=failure, retry_sleep=delays.append)
        original = self.store.renew
        with patch.object(
            self.store,
            "renew",
            side_effect=[
                sqlite3.OperationalError("database is locked"),
                original(
                    native,
                    validate_ticket=lambda _: True,
                    validate_config=lambda _: True,
                ),
            ],
        ):
            self.assertTrue(beat.tick())
        self.assertEqual(delays, [0.05])
        failure.assert_not_called()
        with patch.object(
            self.store,
            "renew",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            self.assertTrue(beat.tick())
            failure.assert_not_called()
            self.now = beat.lease_until + 1
            self.assertFalse(beat.tick())
        failure.assert_called_once()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 1000.0
        self.path = Path(self.temp.name) / "controller" / "bindings.sqlite"
        self.store = ControllerStore(self.path, clock=lambda: self.now)

    def plan(self, name="one", provider="codex", **changes):
        return LaunchPlan(
            spec(name, provider, **changes),
            "offline-test",
            "client-test",
            "server-test",
            "connection-1",
            "test-capability-digest",
        )

    def ready(self, name="one", provider="codex", **changes):
        plan = self.plan(name, provider, **changes)
        native = identity(plan.spec)
        self.store.attach(plan)
        self.store.bind(plan.spec.run_id, native)
        self.store.admit_turn(
            native,
            "turn-1",
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        return native

    def result(self, turn="turn-1", **changes):
        return Event(
            Kind.RESULT,
            turn,
            result="review findings",
            completed=True,
            success=True,
            **changes,
        )

    def heartbeat(self, native, **changes):
        values = dict(
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
            on_failure=Mock(),
        )
        values.update(changes)
        return LeaseHeartbeat(self.store, native, **values)

    def test_amended_active_turn_over_ten_minutes_without_state_writes(self):
        for provider in ("claude", "codex"):
            native = self.ready(provider, provider)
            heartbeat = self.heartbeat(native)
            for _ in range(12):
                self.now += 60
                self.assertTrue(heartbeat.tick())
                self.assertEqual(self.store.resolve(native, "turn-1").state, "admitted")
            key = self.store.event(native, self.result())
            self.assertIsNotNone(key)
            self.assertEqual(
                json.loads(self.store.pending_outbox()[-1][2])["status"], "completed"
            )

    def test_waiting_more_than_ten_minutes_answer_resumes_normally(self):
        for provider in ("claude", "codex"):
            native = self.ready(provider, provider)
            key = self.store.event(
                native,
                Event(
                    Kind.QUESTION,
                    "turn-1",
                    request_id="q1",
                    payload={"question": "choose"},
                ),
            )
            self.assertIsNotNone(key)
            heartbeat = self.heartbeat(native)
            for _ in range(12):
                self.now += 60
                self.assertTrue(heartbeat.tick())
            self.assertEqual(
                self.store.resolve(native, "turn-1", allow_waiting=True).state,
                "waiting",
            )
            with self.assertRaises(BindingError):
                self.store.answer_question(native, "turn-1", "q1", {"accepted": True})
            self.store.answer_question(native, "turn-1", "q1", {"answer": "yes"})
            bound = self.store.admit_turn(
                native,
                "turn-2",
                validate_ticket=lambda _: True,
                validate_config=lambda _: True,
            )
            self.assertEqual(bound.state, "admitted")
            self.assertIsNotNone(self.store.event(native, self.result("turn-2")))

    def test_idle_heartbeat_and_validation_failure_halt_instead_of_revive(self):
        native = self.ready()
        self.store.event(native, self.result())
        beat = self.heartbeat(native)
        for _ in range(12):
            self.now += 60
            self.assertTrue(beat.tick())
        failure = Mock()
        bad = self.heartbeat(
            native, validate_config=lambda _: False, on_failure=failure
        )
        self.assertFalse(bad.tick())
        failure.assert_called_once()
        self.now += 301
        self.assertFalse(beat.tick())
        self.assertIsInstance(beat.error, BindingError)

    def test_actual_scheduler_runs_without_provider_events(self):
        native = self.ready()
        renewed = threading.Event()
        beat = self.heartbeat(native, interval=0.01)
        original = self.store.renew
        calls = []

        def observe(*args, **kwargs):
            calls.append(1)
            result = original(*args, **kwargs)
            if len(calls) > 1:
                renewed.set()
            return result

        with patch.object(self.store, "renew", side_effect=observe):
            beat.start()
            try:
                self.assertTrue(renewed.wait(1))
            finally:
                beat.stop()
        self.assertFalse(beat.thread.is_alive())
        for interval in (0, -1, 101, 300):
            with self.assertRaises(ValueError):
                self.heartbeat(native, interval=interval)

    def test_bnd_01_02_03_env_free_concurrent_same_cwd_exact_recipient_block(self):
        natives = [
            self.ready("a", "claude", ticket_id="PER-62"),
            self.ready("b", "codex", ticket_id="PER-63"),
        ]
        with patch.dict(
            "os.environ",
            {
                "GROKBOT_TASK_ID": "wrong",
                "GROKBOT_CALLBACK": "wrong",
                "REX_BLOCK": "wrong",
            },
            clear=True,
        ):
            with ThreadPoolExecutor(2) as pool:
                keys = list(
                    pool.map(
                        lambda native: self.store.event(native, self.result()), natives
                    )
                )
        self.assertEqual(len(set(keys)), 2)
        bodies = [json.loads(row[2]) for row in self.store.pending_outbox()]
        for body in bodies:
            name = body["run_id"]
            self.assertEqual(body["requester"], f"requester-{name}")
            self.assertEqual(body["callback_ref"], f"callback-{name}")
            self.assertEqual(body["rex_block"], f"block-{name}")
            self.assertEqual(body["ticket_id"], "PER-62" if name == "a" else "PER-63")

    def test_bnd_04_before_bind_turn_or_wrong_identity_has_zero_effects(self):
        plan = self.plan()
        native = identity(plan.spec)
        self.store.attach(plan)
        for bad in (native, replace(native, session_id="forged")):
            with self.assertRaises(BindingError):
                self.store.event(bad, self.result())
        self.store.bind(plan.spec.run_id, native)
        with self.assertRaises(BindingError):
            self.store.event(native, self.result())
        self.assertEqual(self.store.pending_outbox(), ())

    def test_bnd_06_restart_question_ack_keeps_pending_and_requires_resume(self):
        native = self.ready()
        self.store.event(
            native,
            Event(
                Kind.QUESTION, "turn-1", request_id="q1", payload={"question": "choose"}
            ),
        )
        reopened = ControllerStore(self.path, clock=lambda: self.now)
        reopened.fence_all()
        with self.assertRaises(BindingError):
            reopened.event(native, self.result())
        resumed = reopened.resume(
            native, validate_ticket=lambda _: True, validate_config=lambda _: True
        )
        self.assertEqual(resumed.state, "waiting")
        reopened.event(
            native, Event(Kind.QUESTION, "turn-1", request_id="q1", phase="ack")
        )
        self.assertEqual(len(reopened.pending_questions("one")), 1)
        self.assertIsNone(reopened.event(native, self.result()))

    def test_evt_01_stop_exit_restart_races_yield_one_logical_completion(self):
        native = self.ready()
        self.assertIsNone(self.store.event(native, Event(Kind.STOP, "turn-1")))
        with ThreadPoolExecutor(4) as pool:
            keys = list(
                pool.map(
                    lambda _: ControllerStore(self.path, clock=lambda: self.now).event(
                        native, self.result()
                    ),
                    range(8),
                )
            )
        self.assertEqual(len(set(keys)), 1)
        self.assertEqual(len(self.store.pending_outbox()), 1)
        self.store.admit_turn(
            native,
            "turn-2",
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        self.assertEqual(self.store.event(native, self.result()), keys[0])
        self.assertEqual(self.store.resolve(native, "turn-2").state, "admitted")

    def test_evt_03_04_question_children_schedule_outrank_completion(self):
        native = self.ready()
        for kind in ("child", "scheduled"):
            self.store.dependency(native, "turn-1", kind, kind, live=True)
        self.assertIsNone(self.store.event(native, self.result()))
        self.assertFalse(self.store.cleanup(native, close=Mock(return_value=True)))
        for kind in ("child", "scheduled"):
            self.store.dependency(native, "turn-1", kind, kind, live=False)
        self.assertIsNotNone(self.store.event(native, self.result()))

    def test_clr_01_only_current_unprotected_owner_with_output_and_outbox(self):
        native = self.ready()
        close = Mock(return_value=False)
        self.assertFalse(self.store.cleanup(native, close=close))
        close.assert_not_called()
        self.store.event(native, self.result())
        self.assertFalse(self.store.cleanup(native, close=close))
        close.return_value = True
        self.assertTrue(self.store.cleanup(native, close=close))
        self.assertEqual(close.call_args.args[0].rex_block, "block-one")
        with self.assertRaises(BindingError):
            self.store.cleanup(native, close=close)

    def test_cleanup_receipt_survives_lease_and_restart_without_model_authority(self):
        native = self.ready()
        self.store.event(native, self.result())
        self.store.close_model_authority(native)
        self.now += 1000
        self.store.fence_all()
        with self.assertRaises(BindingError):
            self.store.resolve(native, "turn-1")
        close = Mock(return_value=True)
        self.assertTrue(self.store.cleanup(native, close=close))
        self.assertEqual(close.call_args.args[0].rex_block, "block-one")
        newer = self.plan("new", rex_block="block-one")
        self.store.attach(newer)
        self.assertIsNotNone(self.store.event(native, self.result()))
        with self.assertRaises(BindingError):
            self.store.cleanup(native, close=close)

    def test_lost_receiver_ack_retries_dedup_and_retains_usage_and_real_result(self):
        native = self.ready()
        self.store.event(
            native,
            self.result(usage=UsageEvidence(True, "verified test", "fixture-v1")),
        )
        bodies = []

        def send(key, body):
            bodies.append(body)
            self.store.receive(key, body)
            return len(bodies) > 1  # Receiver commits, first acknowledgement lost.

        self.assertEqual(self.store.dispatch(send), 0)
        reopened = ControllerStore(self.path, clock=lambda: self.now)
        self.assertEqual(reopened.dispatch(send), 1)
        self.assertEqual(bodies[0], bodies[1])
        self.assertEqual(reopened.pending_outbox(), ())
        with closing(reopened._connect()) as db:
            rows = db.execute("SELECT * FROM runtime_inbox").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["notify"], 1)
        self.assertEqual(json.loads(rows[0]["payload"])["status"], "blocked")
        self.assertEqual(
            json.loads(rows[0]["payload"])["last_message"], "review findings"
        )

    def test_limit_only_filter_retains_internal_blocked_state(self):
        native = self.ready()
        self.assertIsNone(
            self.store.event(
                native,
                Event(
                    Kind.UNKNOWN, "turn-1", usage=UsageEvidence(True, "verified test")
                ),
            )
        )
        self.assertEqual(
            self.store.resolve(native, "turn-1", allow_waiting=True).state, "waiting"
        )
        self.assertEqual(self.store.pending_outbox(), ())
        # Later genuine output must not disappear behind the usage-only filter.
        self.store.event(native, Event(Kind.RESULT, "turn-1", result="actual findings"))
        self.store.event(
            native, Event(Kind.RESULT, "turn-1", completed=True, success=True)
        )
        key, _, payload = self.store.pending_outbox()[0]
        retained = json.loads(payload)
        self.assertTrue(self.store.receive(key, retained))
        with closing(self.store._connect()) as db:
            self.assertEqual(
                db.execute("SELECT count(*) FROM runtime_usage").fetchone()[0], 1
            )
        self.assertEqual(retained["suggested_label"], "Blocked")
        self.assertIsNone(retained["resolved_backend"])
        self.assertTrue(retained["usage_limit"])
        self.assertEqual(retained["last_message"], "actual findings")

    def test_controller_failure_outbox_is_idempotent_and_keeps_question_pending(self):
        native = self.ready()
        self.store.event(
            native,
            Event(
                Kind.QUESTION, "turn-1", request_id="q1", payload={"question": "choose"}
            ),
        )
        for _ in range(2):
            self.store.controller_failure(
                self.plan().spec, "turn-1", "NativeAdapterError"
            )
        events = self.store.pending_outbox()
        rejected = [
            json.loads(body) for _, kind, body in events if kind == "run_rejected"
        ]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["status"], "waiting")
        self.assertEqual(rejected[0]["rex_block"], "block-one")
        self.assertEqual(len(self.store.pending_questions("one")), 1)
        self.assertEqual(
            self.store.resolve(native, "turn-1", allow_waiting=True).state, "waiting"
        )

    def test_written_answer_then_terminal_failure_emits_one_failed_result(self):
        native = self.ready()
        self.store.event(
            native,
            Event(
                Kind.QUESTION, "turn-1", request_id="q1", payload={"question": "choose"}
            ),
        )
        self.store.queue_native_answer(native, "turn-1", "q1", {"answer": "yes"})
        self.assertEqual(
            self.store.claim_native_answers(native, "turn-1"),
            (("q1", {"answer": "yes"}),),
        )
        self.store.native_answer_receipt(native, "turn-1", "q1", delivered=True)
        failure = Event(
            Kind.RESULT,
            "turn-1",
            result="usage cap reached",
            completed=True,
            success=False,
            usage=UsageEvidence(True, "limit", "provider"),
        )
        key = self.store.event(native, failure)
        self.assertIsNotNone(key)
        self.assertEqual(self.store.event(native, failure), key)
        events = self.store.pending_outbox()
        self.assertEqual(len(events), 2)  # needs_input plus exactly one run_finished
        finished = [
            json.loads(body) for _, kind, body in events if kind == "run_finished"
        ]
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0]["status"], "blocked")
        self.assertEqual(finished[0]["last_message"], "usage cap reached")
        with closing(self.store._connect()) as db:
            self.assertEqual(
                db.execute("SELECT state FROM runtime_answers").fetchone()[0],
                "delivered",
            )

    def test_unanswered_question_failure_emits_failure_and_preserves_waiting_question(
        self,
    ):
        native = self.ready()
        question_key = self.store.event(
            native,
            Event(
                Kind.QUESTION, "turn-1", request_id="q1", payload={"question": "choose"}
            ),
        )
        failure = Event(
            Kind.RESULT, "turn-1", result="native failed", completed=True, success=False
        )
        key = self.store.event(native, failure)
        self.assertIsNotNone(key)
        self.assertEqual(self.store.event(native, failure), key)
        events = self.store.pending_outbox()
        self.assertEqual(len(events), 2)
        self.assertEqual(events[0][0], question_key)
        finished = [
            json.loads(body) for _, kind, body in events if kind == "run_finished"
        ]
        self.assertEqual(len(finished), 1)
        self.assertEqual(finished[0]["status"], "failed")
        self.assertEqual(len(self.store.pending_questions("one")), 1)
        self.assertEqual(
            self.store.resolve(native, "turn-1", allow_waiting=True).state, "waiting"
        )

    def test_controller_binds_and_admits_before_release_and_starts_heartbeat(self):
        plan = self.plan()
        native = identity(plan.spec)
        provider = Mock()
        provider.open_idle.return_value = native
        provider.reserve_turn.return_value = "turn-1"

        def release(n, turn):
            self.assertEqual(self.store.resolve(n, turn).spec, plan.spec)

        provider.release_turn.side_effect = release
        controller = RunController(
            self.store,
            provider,
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        self.addCleanup(controller.stop)
        bound = controller.start(plan)
        self.assertEqual(bound.identity, native)
        self.assertIn(native, controller.heartbeats)
        provider.halt.assert_not_called()

    def test_duplicate_start_does_not_suspend_the_original_turn(self):
        plan = self.plan()
        native = identity(plan.spec)
        provider = Mock()
        provider.open_idle.return_value = native
        provider.reserve_turn.return_value = "turn-1"
        controller = RunController(
            self.store,
            provider,
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        self.addCleanup(controller.stop)
        controller.start(plan)
        with self.assertRaises(BindingError):
            controller.start(plan)
        self.assertEqual(self.store.resolve(native, "turn-1").state, "admitted")
        provider.open_idle.assert_called_once()
        provider.halt.assert_not_called()

    def test_concurrent_bootstrap_claim_has_one_native_opener(self):
        plan = self.plan()

        def claim(_):
            try:
                self.store.claim_bootstrap(plan)
                return True
            except BindingError:
                return False

        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(pool.map(claim, range(4))), 1)

    def test_mismatched_serving_connection_refuses_before_bind_and_release(self):
        plan = self.plan()
        provider = Mock()
        provider.open_idle.return_value = replace(
            identity(plan.spec), connection_id="other"
        )
        controller = RunController(
            self.store,
            provider,
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        with self.assertRaisesRegex(BindingError, "conflicts"):
            controller.start(plan)
        provider.release_turn.assert_not_called()
        provider.halt.assert_called_once()

    def test_recover_restarts_waiting_heartbeat_without_admitting_another_turn(self):
        native = self.ready()
        self.store.event(
            native,
            Event(
                Kind.QUESTION, "turn-1", request_id="q1", payload={"question": "choose"}
            ),
        )
        self.store.fence_all()
        provider = Mock()
        provider.reconnect.return_value = native
        controller = RunController(
            self.store,
            provider,
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        self.addCleanup(controller.stop)
        self.assertEqual(controller.recover(native).state, "waiting")
        for _ in range(12):
            self.now += 60
            self.assertTrue(controller.heartbeats[native].tick())
        provider.reserve_turn.assert_not_called()
        self.assertEqual(len(self.store.pending_questions("one")), 1)
        provider.reconnect.return_value = replace(native, server_id="restarted-epoch")
        other = RunController(
            self.store,
            provider,
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        with self.assertRaisesRegex(BindingError, "changed"):
            other.recover(native)

    def test_heartbeat_initial_validation_failure_halts_once_and_preserves_error(self):
        plan = self.plan()
        native = identity(plan.spec)
        provider = Mock()
        provider.open_idle.return_value = native
        provider.reserve_turn.return_value = "turn-1"
        validations = iter((True, False))
        controller = RunController(
            self.store,
            provider,
            validate_ticket=lambda _: next(validations),
            validate_config=lambda _: True,
        )
        with self.assertRaisesRegex(BindingError, "initial lease"):
            controller.start(plan)
        provider.halt.assert_called_once_with(native)
        provider.release_turn.assert_not_called()
        rejected = [
            json.loads(body)
            for _, kind, body in self.store.pending_outbox()
            if kind == "run_rejected"
        ]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["rex_block"], plan.spec.rex_block)
        self.assertTrue(self.store.cleanup_bootstrap(plan.spec, close=lambda _: True))

    def test_bootstrap_failed_validation_never_releases_turn(self):
        plan = self.plan()
        native = identity(plan.spec)
        provider = Mock()
        provider.open_idle.return_value = native
        provider.reserve_turn.return_value = "turn-1"
        controller = RunController(
            self.store,
            provider,
            validate_ticket=lambda _: False,
            validate_config=lambda _: True,
        )
        with self.assertRaises(BindingError):
            controller.start(plan)
        provider.release_turn.assert_not_called()
        provider.halt.assert_called_once_with(native)
        rejected = [
            json.loads(body)
            for _, kind, body in self.store.pending_outbox()
            if kind == "run_rejected"
        ]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["rex_block"], plan.spec.rex_block)
        self.assertTrue(self.store.cleanup_bootstrap(plan.spec, close=lambda _: True))

    def test_before_release_failure_is_rejected_and_cleanup_can_retire_owned_block(
        self,
    ):
        plan = self.plan()
        native = identity(plan.spec)
        provider = Mock()
        provider.open_idle.return_value = native
        provider.reserve_turn.return_value = "turn-1"

        def fail_before_release(_bound):
            raise RuntimeError("pre-release check failed")

        controller = RunController(
            self.store,
            provider,
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
            before_release=fail_before_release,
        )
        with self.assertRaisesRegex(RuntimeError, "pre-release"):
            controller.start(plan)
        provider.release_turn.assert_not_called()
        provider.halt.assert_called_once_with(native)
        rejected = [
            json.loads(body)
            for _, kind, body in self.store.pending_outbox()
            if kind == "run_rejected"
        ]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["rex_block"], plan.spec.rex_block)
        self.assertTrue(self.store.cleanup_bootstrap(plan.spec, close=lambda _: True))

    def test_uncertain_release_failure_cannot_be_cleaned_as_bootstrap_rejection(self):
        plan = self.plan()
        native = identity(plan.spec)
        provider = Mock()
        provider.open_idle.return_value = native
        provider.reserve_turn.return_value = "turn-1"
        provider.release_turn.side_effect = RuntimeError("release outcome uncertain")
        controller = RunController(
            self.store,
            provider,
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            controller.start(plan)
        with self.assertRaisesRegex(BindingError, "pre-release"):
            self.store.abort_bootstrap(plan.spec, "late failure")
        self.assertFalse(self.store.cleanup_bootstrap(plan.spec, close=lambda _: True))

    def test_attached_request_rejected_before_controller_claim_can_be_cleaned(self):
        plan = self.plan()
        self.store.attach(plan)
        self.store.abort_bootstrap(plan.spec, "request publication failed")
        rejected = [
            json.loads(body)
            for _, kind, body in self.store.pending_outbox()
            if kind == "run_rejected"
        ]
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["rex_block"], plan.spec.rex_block)
        self.assertTrue(self.store.cleanup_bootstrap(plan.spec, close=lambda _: True))

    def test_heartbeat_and_shutdown_race_halts_native_only_once(self):
        native = self.ready()
        provider = Mock()
        controller = RunController(
            self.store,
            provider,
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )

        class YieldingSet(set):
            def __contains__(self, key):
                found = super().__contains__(key)
                # Force a context switch between checking and recording the
                # halt claim. Without the controller lock both threads win.
                time.sleep(0.02)
                return found

        controller.halted = YieldingSet()
        started = threading.Barrier(2)

        def halt(_):
            started.wait(timeout=2)
            controller._halt(native, "one")

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(halt, range(2)))
        provider.halt.assert_called_once_with(native)


if __name__ == "__main__":
    unittest.main()
