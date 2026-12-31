#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Offline acceptance tests for the controller binding persistence boundary."""

import tempfile
from concurrent.futures import ThreadPoolExecutor
import unittest
import json
import os
import threading
import time
from pathlib import Path
from unittest.mock import patch

from guard_binding import BindingError, BindingRegistry, NativeIdentity, RunSpec


def spec(run_id: str, provider: str = "codex", **changes: object) -> RunSpec:
    values = {
        "run_id": run_id,
        "generation": 1,
        "provider": provider,
        "task_id": f"task-{run_id}",
        "ticket_id": "PER-60",
        "requester": f"requester-{run_id}",
        "callback_ref": f"callback-{run_id}",
        "label": run_id,
        "mode": "implement",
        "worktree": "/worktree/shared",
        "reviewed_head": "abc123",
        "brief_ref": "brief-1",
        "artifact_roots": ("/artifacts/owned",),
        "parent_run_id": None,
        "rex_session": "session-1",
        "rex_window": f"window-{run_id}",
        "rex_block": f"block-{run_id}",
        "config_digest": "config-sha256",
        "policy_digest": "policy-sha256",
        "ticket_verified_at": "2026-12-30T00:00:00Z",
    }
    values.update(changes)
    return RunSpec(**values)


def identity(
    run: RunSpec,
    *,
    server: str = "server-1",
    connection: str = "connection-1",
    session: str | None = None,
) -> NativeIdentity:
    return NativeIdentity(
        run.provider,
        server,
        connection,
        session or f"native-{run.run_id}",
        "root",
        run.generation,
    )


class BindingRegistryTests(unittest.TestCase):
    def test_renew_validator_does_not_hold_other_runs_write_lock(self):
        first = self.ready(spec("slow"))
        other = self.ready(spec("other"))
        entered, released = threading.Event(), threading.Event()

        def validate(_):
            entered.set()
            return released.wait(3)

        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(
                lambda: self.registry.renew(
                    first, validate_ticket=validate, validate_config=lambda _: True
                )
            )
            self.assertTrue(entered.wait(1))
            start = time.monotonic()
            try:
                self.registry.enqueue_question(
                    other, "turn-1", "q1", {"question": "choose"}
                )
            finally:
                released.set()
            self.assertLess(time.monotonic() - start, 1)
            self.assertEqual(future.result(1).spec.run_id, "slow")

    def test_renew_rechecks_fencing_after_validation(self):
        native = self.ready(spec("fenced"))

        def validation(_):
            self.registry.suspend("fenced")
            return True

        with self.assertRaises(BindingError):
            self.registry.renew(
                native, validate_ticket=validation, validate_config=lambda _: True
            )

    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.now = 1000.0
        self.registry = BindingRegistry(
            Path(self.temp.name) / "controller" / "bindings.sqlite",
            clock=lambda: self.now,
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def ready(self, run: RunSpec, turn: str = "turn-1") -> NativeIdentity:
        native = identity(run)
        self.registry.prepare(run)
        self.registry.bind(run.run_id, native)
        self.registry.admit_turn(
            native, turn, validate_ticket=lambda _: True, validate_config=lambda _: True
        )
        return native

    def test_bnd_01_warm_daemon_without_environment_uses_native_identity(self) -> None:
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                run = spec(provider, provider)
                native = self.ready(run)
                self.assertEqual(
                    self.registry.resolve(native, "turn-1").spec.ticket_id, "PER-60"
                )

    def test_provider_identity_uses_the_shared_closed_set_and_alias(self) -> None:
        from guard_policy import Provider

        run = spec("provider-alias", "claude-code")
        self.assertIs(run.provider, Provider.CLAUDE)
        self.assertIs(identity(run).provider, Provider.CLAUDE)
        self.assertEqual(run.provider.value, "claude")

    def test_bnd_02_conflicting_ambient_values_do_not_select_authority(self) -> None:
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                run = spec(f"bound-{provider}", provider)
                native = self.ready(run)
                environment = {
                    "GROKBOT_TASK_ID": "another-task",
                    "GROKBOT_TICKET": "PER-59",
                    "GROKBOT_CALLBACK": "another-requester",
                    "REX_BLOCK": "another-block",
                    "REX_SESSION": "another-session",
                }
                # Conflicting launcher environment is not a resolver input.
                with patch.dict(os.environ, environment, clear=False):
                    resolved = self.registry.resolve(native, "turn-1")
                    self.assertEqual(
                        (
                            resolved.spec.task_id,
                            resolved.spec.ticket_id,
                            resolved.spec.callback_ref,
                            resolved.spec.rex_block,
                        ),
                        (run.task_id, run.ticket_id, run.callback_ref, run.rex_block),
                    )
                    self.assertEqual(self.registry.pending_outbox(), ())
                # A stale native binding is independently refused.
                stale = NativeIdentity(
                    provider,
                    "stale-server",
                    "stale-connection",
                    native.session_id,
                    "root",
                    1,
                )
                with self.assertRaises(BindingError):
                    self.registry.resolve(stale, "turn-1")

    def test_bnd_03_same_cwd_concurrent_runs_keep_ticket_callback_and_block_separate(
        self,
    ) -> None:
        for provider in ("claude", "codex"):
            with self.subTest(provider=provider):
                left = spec(f"left-{provider}", provider, ticket_id="PER-60")
                right = spec(f"right-{provider}", provider, ticket_id="PER-59")
                self.registry.prepare(left)
                self.registry.prepare(right)
                li, ri = identity(left), identity(right)
                self.registry.bind(left.run_id, li)
                self.registry.bind(right.run_id, ri)
                self.registry.admit_turn(
                    li,
                    "turn-left",
                    validate_ticket=lambda _: True,
                    validate_config=lambda _: True,
                )
                self.registry.admit_turn(
                    ri,
                    "turn-right",
                    validate_ticket=lambda _: True,
                    validate_config=lambda _: True,
                )
                self.assertEqual(
                    self.registry.resolve(li, "turn-left").spec.ticket_id, "PER-60"
                )
                self.assertEqual(
                    self.registry.resolve(li, "turn-left").spec.callback_ref,
                    f"callback-left-{provider}",
                )
                self.assertEqual(
                    self.registry.resolve(ri, "turn-right").spec.ticket_id, "PER-59"
                )
                self.assertEqual(
                    self.registry.resolve(ri, "turn-right").spec.rex_block,
                    f"block-right-{provider}",
                )
                with self.assertRaises(BindingError):
                    self.registry.resolve(li, "turn-right")
                for run, native, turn in (
                    (left, li, "turn-left"),
                    (right, ri, "turn-right"),
                ):
                    key = self.registry.enqueue_question(
                        native,
                        turn,
                        "native-request",
                        {"callback_ref": "forged-recipient"},
                    )
                    payload = json.loads(
                        next(
                            item[2]
                            for item in self.registry.pending_outbox()
                            if item[0] == key
                        )
                    )
                    self.assertEqual(
                        (
                            payload["task_id"],
                            payload["ticket_id"],
                            payload["callback_ref"],
                            payload["rex_block"],
                        ),
                        (run.task_id, run.ticket_id, run.callback_ref, run.rex_block),
                    )

    def test_binding_compare_and_set_race_has_one_owner(self) -> None:
        runs = (spec("race-a"), spec("race-b"))
        for run in runs:
            self.registry.prepare(run)
        same_native = NativeIdentity(
            "codex", "server-race", "connection-race", "one-native-session", "root", 1
        )

        def attempt(run: RunSpec) -> str:
            try:
                self.registry.bind(run.run_id, same_native)
                return "bound"
            except BindingError:
                return "denied"

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, runs))
        self.assertCountEqual(outcomes, ["bound", "denied"])

    def test_question_insert_and_retirement_race_cannot_resurrect_authority(
        self,
    ) -> None:
        run = spec("question-retire-race")
        native = self.ready(run)

        def enqueue() -> str:
            try:
                return self.registry.enqueue_question(
                    native, "turn-1", "request-1", {"ask": "choose"}
                )
            except BindingError:
                return "denied"

        with ThreadPoolExecutor(max_workers=2) as pool:
            question = pool.submit(enqueue)
            retirement = pool.submit(self.registry.retire, run.run_id, run.generation)
            key = question.result()
            retirement.result()
        self.assertTrue(key == "denied" or key.startswith("needs_input:"))
        with self.assertRaises(BindingError):
            self.registry.resolve(native, "turn-1")
        if key != "denied":
            self.assertEqual(len(self.registry.pending_questions(run.run_id)), 1)

    def test_bnd_04_missing_stale_conflicting_and_forged_bindings_deny(self) -> None:
        run = spec("deny")
        self.registry.prepare(run)
        native = identity(run)
        with self.assertRaises(BindingError):
            self.registry.resolve(native, "turn-1")
        with self.assertRaises(BindingError):
            self.registry.bind(
                run.run_id, NativeIdentity("claude", "s", "c", "n", "root", 1)
            )
        self.registry.bind(run.run_id, native)
        forged = NativeIdentity(
            "codex",
            "other-server",
            native.connection_id,
            native.session_id,
            native.agent_id,
            native.generation,
        )
        with self.assertRaises(BindingError):
            self.registry.resolve(forged, "turn-1")
        self.now += 301
        with self.assertRaises(BindingError):
            self.registry.admit_turn(
                native,
                "turn-1",
                validate_ticket=lambda _: True,
                validate_config=lambda _: True,
            )

    def test_bnd_05_resume_revalidates_and_fork_needs_explicit_new_spec(self) -> None:
        run = spec("resume", provider="claude")
        native = self.ready(run)
        self.registry.suspend(run.run_id)
        with self.assertRaises(BindingError):
            self.registry.resume(
                native, validate_ticket=lambda _: False, validate_config=lambda _: True
            )
        resumed = self.registry.resume(
            native, validate_ticket=lambda _: True, validate_config=lambda _: True
        )
        self.assertEqual(resumed.state, "bound")
        with self.assertRaises(BindingError):
            self.registry.resolve(native, "turn-1")
        child = spec(
            "child",
            parent_run_id=run.run_id,
            requester="child-requester",
            callback_ref="child-callback",
            rex_block="child-block",
        )
        self.registry.prepare(child)
        self.assertEqual(child.parent_run_id, run.run_id)
        self.assertEqual(child.callback_ref, "child-callback")

    def test_bnd_06_restart_style_reopen_stays_durable_but_suspended(self) -> None:
        run = spec("restart")
        native = self.ready(run)
        self.registry.suspend(run.run_id)
        restarted = BindingRegistry(self.registry.path, clock=lambda: self.now)
        with self.assertRaises(BindingError):
            restarted.resolve(native, "turn-1")
        self.assertEqual(
            restarted.resume(
                native, validate_ticket=lambda _: True, validate_config=lambda _: True
            ).spec.task_id,
            run.task_id,
        )

    def test_binding_is_idempotent_but_cannot_be_reassigned(self) -> None:
        run = spec("idempotent")
        native = identity(run)
        self.registry.prepare(run)
        self.registry.bind(run.run_id, native)
        self.registry.bind(run.run_id, native)
        with self.assertRaises(BindingError):
            self.registry.bind(run.run_id, identity(run, session="different"))
        with self.assertRaises(BindingError):
            self.registry.prepare(spec("idempotent", task_id="different-task"))

    def test_active_native_session_cannot_be_claimed_by_new_generation(self) -> None:
        old = spec("old-run")
        old_identity = identity(old, session="shared-native-session")
        self.registry.prepare(old)
        self.registry.bind(old.run_id, old_identity)
        newer = spec("new-run", generation=2)
        self.registry.prepare(newer)
        new_identity = identity(newer, session="shared-native-session")
        with self.assertRaises(BindingError):
            self.registry.bind(newer.run_id, new_identity)
        self.registry.retire(old.run_id, old.generation)
        self.registry.bind(newer.run_id, new_identity)

    def test_ticket_and_effective_config_are_revalidated_before_admission(self) -> None:
        run = spec("pre-effect")
        self.registry.prepare(run)
        native = identity(run)
        self.registry.bind(run.run_id, native)
        with self.assertRaises(BindingError):
            self.registry.admit_turn(
                native,
                "turn",
                validate_ticket=lambda _: False,
                validate_config=lambda _: True,
            )
        with self.assertRaises(BindingError):
            self.registry.resolve(native, "turn")
        with self.assertRaises(BindingError):
            self.registry.admit_turn(
                native,
                "turn",
                validate_ticket=lambda _: True,
                validate_config=lambda _: False,
            )
        self.assertEqual(
            self.registry.admit_turn(
                native,
                "turn",
                validate_ticket=lambda _: True,
                validate_config=lambda _: True,
            ).current_turn,
            "turn",
        )

    def test_question_delivery_is_durable_idempotent_and_ack_is_not_answer(
        self,
    ) -> None:
        run = spec("question")
        native = self.ready(run)
        event = self.registry.enqueue_question(
            native, "turn-1", "request-1", {"ask": "choice"}
        )
        self.assertEqual(
            self.registry.enqueue_question(
                native, "turn-1", "request-1", {"ask": "choice"}
            ),
            event,
        )
        self.registry.acknowledge_question_delivery(event)
        self.assertEqual(self.registry.pending_outbox(), ())
        with self.assertRaises(BindingError):
            self.registry.answer_question(
                native, "turn-1", "request-1", {"accepted": True}
            )
        self.assertEqual(
            self.registry.pending_questions(run.run_id)[0][:2],
            ("turn-1", "request-1"),
        )
        self.assertEqual(
            json.loads(self.registry.pending_questions(run.run_id)[0][2])["request"],
            {"ask": "choice"},
        )
        self.registry.answer_question(native, "turn-1", "request-1", {"selection": "a"})
        self.assertEqual(self.registry.pending_questions(run.run_id), ())
        with self.assertRaises(BindingError):
            self.registry.enqueue_question(
                native, "turn-1", "request-1", {"ask": "choice"}
            )
        self.assertEqual(self.registry.pending_questions(run.run_id), ())
        self.registry.admit_turn(
            native,
            "turn-2",
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )

    def test_retired_generation_rejects_late_events(self) -> None:
        run = spec("retire")
        native = self.ready(run)
        self.registry.retire(run.run_id, 1)
        with self.assertRaises(BindingError):
            self.registry.resolve(native, "turn-1")

    def test_guarded_effect_rechecks_after_preflight_and_runs_only_while_current(
        self,
    ) -> None:
        run = spec("effect-race")
        native = self.ready(run)
        self.registry.resolve(native, "turn-1")  # Broker's earlier preflight.
        calls = []
        self.registry.retire(run.run_id, run.generation)
        with self.assertRaises(BindingError):
            self.registry.guarded_effect(
                native, "turn-1", lambda _: calls.append("forbidden")
            )
        self.assertEqual(calls, [])

        fresh = spec("effect-active")
        fresh_native = self.ready(fresh)
        result = self.registry.guarded_effect(
            fresh_native,
            "turn-1",
            lambda bound: (calls.append(bound.spec.ticket_id), "ok")[1],
        )
        self.assertEqual(result, "ok")
        self.assertEqual(calls, ["PER-60"])

    def test_turns_are_serialized_and_old_native_turn_ids_cannot_replay(self) -> None:
        run = spec("turn-order")
        native = self.ready(run, "turn-old")
        with self.assertRaises(BindingError):
            self.registry.admit_turn(
                native,
                "turn-new",
                validate_ticket=lambda _: True,
                validate_config=lambda _: True,
            )
        self.registry.finish_turn(native, "turn-old")
        with self.assertRaises(BindingError):
            self.registry.admit_turn(
                native,
                "turn-old",
                validate_ticket=lambda _: True,
                validate_config=lambda _: True,
            )
        self.registry.admit_turn(
            native,
            "turn-new",
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        self.assertEqual(
            self.registry.resolve(native, "turn-new").current_turn, "turn-new"
        )

    def test_controller_startup_fences_all_before_resume(self) -> None:
        first, second = spec("fence-a"), spec("fence-b")
        first_id, second_id = self.ready(first), self.ready(second)
        self.assertEqual(self.registry.fence_all(), 2)
        with self.assertRaises(BindingError):
            self.registry.resolve(first_id, "turn-1")
        self.assertEqual(
            self.registry.resume(
                first_id, validate_ticket=lambda _: True, validate_config=lambda _: True
            ).state,
            "bound",
        )
        self.assertEqual(
            self.registry.resume(
                second_id,
                validate_ticket=lambda _: True,
                validate_config=lambda _: True,
            ).spec.run_id,
            second.run_id,
        )

    def test_expired_prepared_run_cannot_be_bound(self) -> None:
        run = spec("expired-prepared")
        self.registry.prepare(run, lease_seconds=1)
        self.now += 2
        with self.assertRaises(BindingError):
            self.registry.bind(run.run_id, identity(run))

    def test_pending_question_survives_startup_fence_and_blocks_new_turn(self) -> None:
        run = spec("question-fence")
        native = self.ready(run)
        self.registry.enqueue_question(native, "turn-1", "request-1", {"ask": "choose"})
        self.now += 301
        self.assertEqual(self.registry.fence_all(), 1)
        resumed = self.registry.resume(
            native, validate_ticket=lambda _: True, validate_config=lambda _: True
        )
        self.assertEqual((resumed.state, resumed.current_turn), ("waiting", "turn-1"))
        with self.assertRaises(BindingError):
            self.registry.admit_turn(
                native,
                "turn-next",
                validate_ticket=lambda _: True,
                validate_config=lambda _: True,
            )
        self.registry.answer_question(native, "turn-1", "request-1", {"choice": "one"})
        self.registry.admit_turn(
            native,
            "turn-next",
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )

    def test_expired_pending_question_recovers_across_registry_restart_only_with_valid_authority(
        self,
    ) -> None:
        for invalid in (None, "ticket", "config", "identity"):
            run = spec(f"restart-pending-expired-{invalid}")
            native = self.ready(run)
            self.registry.enqueue_question(
                native, "turn-1", "request-1", {"ask": "choose"}
            )
            self.now += 301
            self.registry.fence_all()
            reopened = BindingRegistry(self.registry.path, clock=lambda: self.now)
            candidate = native
            if invalid == "identity":
                candidate = NativeIdentity(
                    "codex",
                    "other-server",
                    native.connection_id,
                    native.session_id,
                    native.agent_id,
                    native.generation,
                )
            with self.subTest(invalid=invalid):
                if invalid:
                    with self.assertRaises(BindingError):
                        reopened.resume(
                            candidate,
                            validate_ticket=lambda _: invalid != "ticket",
                            validate_config=lambda _: invalid != "config",
                        )
                    # Failed revalidation never renews or admits the expired run.
                    if invalid == "identity":
                        continue
                    with self.assertRaises(BindingError):
                        reopened.resolve(native, "turn-1", allow_waiting=True)
                resumed = reopened.resume(
                    native,
                    validate_ticket=lambda _: True,
                    validate_config=lambda _: True,
                )
                self.assertEqual(
                    (resumed.state, resumed.current_turn), ("waiting", "turn-1")
                )
                self.assertGreater(resumed.lease_until, self.now)
                reopened.answer_question(
                    native, "turn-1", "request-1", {"selection": "yes"}
                )
                self.assertEqual(reopened.pending_questions(run.run_id), ())

    def test_expired_suspended_run_without_pending_question_cannot_resume(self) -> None:
        run = spec("restart-active-expired")
        native = self.ready(run)
        self.now += 301
        self.registry.fence_all()
        with self.assertRaises(BindingError):
            self.registry.resume(
                native, validate_ticket=lambda _: True, validate_config=lambda _: True
            )

    def test_pending_question_survives_suspend_resume_without_admitting_work(
        self,
    ) -> None:
        run = spec("pending-restart")
        native = self.ready(run)
        self.registry.enqueue_question(native, "turn-1", "request-1", {"ask": "choose"})
        self.registry.suspend(run.run_id)
        resumed = self.registry.resume(
            native, validate_ticket=lambda _: True, validate_config=lambda _: True
        )
        self.assertEqual(resumed.state, "waiting")
        self.assertEqual(resumed.current_turn, "turn-1")
        with self.assertRaises(BindingError):
            self.registry.resolve(native, "turn-1")
        self.registry.answer_question(native, "turn-1", "request-1", {"choice": "one"})
        self.assertEqual(self.registry.pending_questions(run.run_id), ())

    def test_active_turn_lease_renews_with_ticket_and_config_revalidation(self) -> None:
        run = spec("lease-active")
        native = self.ready(run)
        self.now += 240
        calls = []
        renewed = self.registry.renew(
            native,
            validate_ticket=lambda value: (
                calls.append(("ticket", value.run_id)) or True
            ),
            validate_config=lambda value: (
                calls.append(("config", value.run_id)) or True
            ),
            lease_seconds=300,
        )
        self.assertEqual(renewed.state, "admitted")
        self.assertEqual(renewed.current_turn, "turn-1")
        self.assertGreater(renewed.lease_until, self.now + 299)
        self.assertEqual(calls, [("ticket", run.run_id), ("config", run.run_id)])
        self.now += 240
        self.assertEqual(
            self.registry.resolve(native, "turn-1").spec.run_id, run.run_id
        )

    def test_expired_waiting_lease_renews_then_late_answer_resumes(self) -> None:
        run = spec("lease-waiting")
        native = self.ready(run)
        self.registry.enqueue_question(native, "turn-1", "request-1", {"ask": "choose"})
        self.now += 301
        calls = []
        renewed = self.registry.renew(
            native,
            validate_ticket=lambda value: (
                calls.append(("ticket", value.run_id)) or True
            ),
            validate_config=lambda value: (
                calls.append(("config", value.run_id)) or True
            ),
            lease_seconds=300,
        )
        self.assertEqual((renewed.state, renewed.current_turn), ("waiting", "turn-1"))
        self.assertEqual(calls, [("ticket", run.run_id), ("config", run.run_id)])
        self.registry.answer_question(
            native, "turn-1", "request-1", {"selection": "yes"}
        )
        self.assertEqual(self.registry.pending_questions(run.run_id), ())
        self.assertEqual(
            self.registry.admit_turn(
                native,
                "turn-2",
                validate_ticket=lambda _: True,
                validate_config=lambda _: True,
            ).current_turn,
            "turn-2",
        )

    def test_answer_question_refreshes_lease_and_late_answer_is_accepted(self) -> None:
        run = spec("answer-refresh")
        native = self.ready(run)
        self.registry.enqueue_question(native, "turn-1", "request-1", {"ask": "choose"})
        self.now += 301
        self.registry.answer_question(
            native, "turn-1", "request-1", {"selection": "yes"}
        )
        self.assertEqual(self.registry.pending_questions(run.run_id), ())
        # The answer's state transition recovers the waiting lease. Admission
        # still performs fresh ticket/config checks before the next turn.
        admitted = self.registry.admit_turn(
            native,
            "turn-2",
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        self.assertEqual(
            (admitted.state, admitted.current_turn), ("admitted", "turn-2")
        )

    def test_answer_before_expiry_refreshes_the_following_turn_lease(self) -> None:
        run = spec("answer-near-expiry")
        native = self.ready(run)
        self.registry.enqueue_question(native, "turn-1", "request-1", {"ask": "choose"})
        self.now += 299
        self.registry.answer_question(
            native, "turn-1", "request-1", {"selection": "yes"}
        )
        self.now += 2
        self.assertEqual(
            self.registry.admit_turn(
                native,
                "turn-2",
                validate_ticket=lambda _: True,
                validate_config=lambda _: True,
            ).current_turn,
            "turn-2",
        )

    def test_enqueue_near_expiry_refreshes_waiting_lease_for_late_answer(self) -> None:
        run = spec("enqueue-refresh")
        native = self.ready(run)
        self.now += 299
        self.registry.enqueue_question(native, "turn-1", "request-1", {"ask": "choose"})
        self.now += 2
        self.registry.answer_question(
            native, "turn-1", "request-1", {"selection": "yes"}
        )
        self.assertEqual(self.registry.pending_questions(run.run_id), ())
        self.registry.admit_turn(
            native,
            "turn-2",
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )

    def test_identical_pending_retry_refreshes_but_conflicting_retry_does_not(
        self,
    ) -> None:
        run = spec("enqueue-retry-refresh")
        native = self.ready(run)
        payload = {"tool_name": "Bash", "command": "git push"}
        self.now += 299
        self.registry.enqueue_question(native, "turn-1", "request-1", payload)
        first_lease = self.registry.resolve(
            native, "turn-1", allow_waiting=True
        ).lease_until
        self.now += 200
        self.registry.enqueue_question(native, "turn-1", "request-1", payload)
        renewed = self.registry.resolve(
            native, "turn-1", allow_waiting=True
        ).lease_until
        self.assertGreater(renewed, first_lease)
        self.now += 301
        with self.assertRaises(BindingError):
            self.registry.enqueue_question(
                native,
                "turn-1",
                "request-1",
                {"tool_name": "Bash", "command": "git push other"},
            )
        current = self.registry.resolve(native, "turn-1", allow_waiting=True)
        self.assertLessEqual(current.lease_until, self.now)
        self.assertEqual(len(self.registry.pending_questions(run.run_id)), 1)

    def test_finish_turn_refreshes_lease_for_delayed_next_turn(self) -> None:
        run = spec("finish-refresh")
        native = self.ready(run)
        self.now += 299
        self.registry.finish_turn(native, "turn-1")
        self.now += 2
        admitted = self.registry.admit_turn(
            native,
            "turn-2",
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        self.assertEqual(
            (admitted.state, admitted.current_turn), ("admitted", "turn-2")
        )

    def test_invalid_answer_and_finish_do_not_renew_or_finish_expired_active_work(
        self,
    ) -> None:
        waiting = spec("invalid-answer-refresh")
        waiting_identity = self.ready(waiting)
        self.registry.enqueue_question(
            waiting_identity, "turn-1", "request-1", {"ask": "choose"}
        )
        self.now += 301
        with self.assertRaises(BindingError):
            self.registry.answer_question(
                waiting_identity, "turn-1", "wrong-request", {"selection": "yes"}
            )
        with self.assertRaises(BindingError):
            self.registry.answer_question(
                waiting_identity, "turn-1", "request-1", {"accepted": True}
            )
        observed = self.registry.resolve(waiting_identity, "turn-1", allow_waiting=True)
        self.assertEqual(observed.state, "waiting")
        self.assertLessEqual(observed.lease_until, self.now)
        self.assertEqual(len(self.registry.pending_questions(waiting.run_id)), 1)
        with self.assertRaises(BindingError):
            self.registry.guarded_effect(
                waiting_identity,
                "turn-1",
                lambda _: self.fail("expired waiting effect ran"),
            )

        active = spec("expired-finish")
        active_identity = self.ready(active)
        self.now += 301
        with self.assertRaises(BindingError):
            self.registry.finish_turn(active_identity, "turn-1")
        with self.assertRaises(BindingError):
            self.registry.resolve(active_identity, "turn-1")

    def test_approval_replay_has_a_distinct_typed_failure(self) -> None:
        from guard_binding import ApprovalConsumed

        run = spec("approval-typed-replay")
        native = self.ready(run)
        digest = "f" * 64
        self.registry.consume_approval(native, "turn-1", "grant", digest, digest)
        with self.assertRaises(ApprovalConsumed):
            self.registry.consume_approval(native, "turn-1", "grant", digest, digest)
        with self.assertRaises(BindingError) as mismatch:
            self.registry.consume_approval(
                native, "turn-1", "other-grant", digest, "e" * 64
            )
        self.assertNotIsInstance(mismatch.exception, ApprovalConsumed)

        # Only a byte-for-byte same-payload replay is classified as consumed.
        # Reusing the ID for another payload is an authorization mismatch that
        # the broker must not skip in favor of a later grant.
        different = "e" * 64
        with self.assertRaises(BindingError) as altered:
            self.registry.consume_approval(
                native, "turn-1", "grant", different, different
            )
        self.assertNotIsInstance(altered.exception, ApprovalConsumed)

    def test_expired_waiting_question_can_be_inspected_but_not_effected(self) -> None:
        run = spec("lease-inspect")
        native = self.ready(run)
        self.registry.enqueue_question(
            native, "turn-1", "request-1", {"kind": "authorization"}
        )
        self.now += 301
        with self.assertRaises(BindingError):
            self.registry.resolve(native, "turn-1")
        observed = self.registry.resolve(native, "turn-1", allow_waiting=True)
        self.assertEqual(observed.state, "waiting")
        with self.assertRaises(BindingError):
            self.registry.guarded_effect(native, "turn-1", lambda _: "must not run")

    def test_expired_waiting_lease_recovery_rejects_stale_ticket_or_config(
        self,
    ) -> None:
        for validator in ("ticket", "config"):
            run = spec(f"lease-invalid-{validator}")
            native = self.ready(run)
            self.registry.enqueue_question(
                native, "turn-1", "request-1", {"ask": "choose"}
            )
            self.now += 301
            checks = {
                "validate_ticket": lambda _: validator != "ticket",
                "validate_config": lambda _: validator != "config",
            }
            with self.subTest(validator=validator), self.assertRaises(BindingError):
                self.registry.renew(native, **checks)
            # A human answer only resolves the question. It does not bypass the
            # fresh ticket/config barrier for the next admitted turn.
            self.registry.answer_question(
                native, "turn-1", "request-1", {"selection": "yes"}
            )
            with self.assertRaises(BindingError):
                self.registry.admit_turn(native, "turn-2", **checks)
            with self.assertRaises(BindingError):
                self.registry.guarded_effect(
                    native, "turn-2", lambda _: self.fail("unvalidated work ran")
                )

    def test_remote_approval_is_single_use_bound_to_payload_and_persisted_before_effect(
        self,
    ) -> None:
        run = spec("single-use-approval")
        native = self.ready(run)
        approved = "a" * 64
        self.registry.consume_approval(native, "turn-1", "grant-1", approved, approved)
        # An external effect can happen and then report an uncertain failure.
        # The committed approval remains consumed across controller restart.
        effects = []

        def uncertain_gateway():
            effects.append("created")
            raise TimeoutError("remote response lost")

        with self.assertRaises(TimeoutError):
            uncertain_gateway()
        reopened = BindingRegistry(self.registry.path, clock=lambda: self.now)
        for request_id, payload in (
            ("request-1", approved),
            ("request-2", approved),
            ("request-3", "b" * 64),
        ):
            with self.subTest(request_id=request_id), self.assertRaises(BindingError):
                reopened.consume_approval(
                    native, "turn-1", "grant-1", approved, payload
                )
        self.assertEqual(effects, ["created"])

    def test_remote_approval_payload_mismatch_does_not_consume_the_approved_payload(
        self,
    ) -> None:
        run = spec("approval-payload")
        native = self.ready(run)
        approved, altered = "d" * 64, "e" * 64
        with self.assertRaises(BindingError):
            self.registry.consume_approval(
                native, "turn-1", "grant-1", approved, altered
            )
        self.registry.consume_approval(native, "turn-1", "grant-1", approved, approved)

    def test_remote_approval_claim_is_atomic_under_concurrent_replays(self) -> None:
        run = spec("approval-race")
        native = self.ready(run)
        approved = "c" * 64

        def claim(_: int) -> str:
            try:
                self.registry.consume_approval(
                    native, "turn-1", "grant-1", approved, approved
                )
                return "consumed"
            except BindingError:
                return "denied"

        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(claim, range(8)))
        self.assertEqual(outcomes.count("consumed"), 1)
        self.assertEqual(outcomes.count("denied"), 7)


if __name__ == "__main__":
    unittest.main()
