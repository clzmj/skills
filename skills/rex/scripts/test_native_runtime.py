"""Process-alive native-shaped stubs through real Unix/HTTP transports."""

import json
from contextlib import closing
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, Mock
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from urllib.parse import urlsplit

from callback_receiver import ReceiverStore, make_handler
from native_providers import ClaudePrintAdapter, CodexAppServerAdapter
from native_resolver import (
    ResolverClient,
    ResolverConfig,
    ResolverServer,
    ResolverService,
)
from native_runner import NativeRuntime, main, read_request, write_request
from run_controller import ControllerStore, LaunchPlan
from provider_events import Event, Kind
from test_guard_binding import spec
from test_guard_binding import identity
import native_runner
import ticket_guard

STUB = r"""
import json,os,sys
if sys.argv[1:3]==["auth","status"]:
    print(json.dumps({"loggedIn":True,"authMethod":"claude.ai"}))
    raise SystemExit(0)
if "--version" in sys.argv:
    print("offline-stub 1")
    raise SystemExit(0)
def send(v):
    print(json.dumps(v),flush=True)
mode=os.environ["FIXTURE_MODE"]
if mode=="codex":
    for line in sys.stdin:
        req=json.loads(line)
        if req.get("method")=="initialize":
            send({"id":req["id"],"result":{"serverInfo":{"name":"fixture","version":"1"}}})
        elif req.get("method")=="account/read":
            send({"id":req["id"],"result":{"account":{"type":"chatgpt"}}})
        elif req.get("method")=="thread/start":
            send({"id":req["id"],"result":{"thread":{"id":"native-fixture-thread"}}})
        elif req.get("method")=="turn/start":
            send({"id":req["id"],"result":{"turn":{"id":"native-fixture-turn"}}})
            send({"id":7,"method":"item/tool/requestUserInput","params":{"threadId":"native-fixture-thread","turnId":"native-fixture-turn","questions":[{"id":"choice","question":"Choose?"}]}})
            if os.environ.get("FIXTURE_FLOOD"):
                for _ in range(400):
                    send({"method":"turn/started","params":{"threadId":"native-fixture-thread","turnId":"native-fixture-turn","padding":"x"*2048}})
                from pathlib import Path
                Path(os.environ["FIXTURE_FRAMES_MARKER"]).write_text("all frames emitted")
            answer=json.loads(sys.stdin.readline())
            if answer.get("id")!=7 or "result" not in answer:
                raise SystemExit(6)
            if os.environ.get("FIXTURE_RESULT") in ("failed","limited"):
                error="usageLimitExceeded" if os.environ["FIXTURE_RESULT"]=="limited" else "internalServerError"
                send({"method":"turn/completed","params":{"threadId":"native-fixture-thread","turn":{"id":"native-fixture-turn","status":"failed","error":{"codexErrorInfo":error}}}})
            else:
                send({"method":"item/completed","params":{"threadId":"native-fixture-thread","turnId":"native-fixture-turn","item":{"id":"out","type":"agentMessage","phase":"final_answer","text":"native final findings"}}})
                send({"method":"turn/completed","params":{"threadId":"native-fixture-thread","turn":{"id":"native-fixture-turn","status":"completed"}}})
else:
    initial=json.loads(sys.stdin.readline())
    session=initial["session_id"]
    send({"type":"system","subtype":"init","session_id":session})
    send({"type":"control_request","request_id":"q1","request":{"subtype":"can_use_tool","tool_name":"AskUserQuestion","input":{"questions":[{"question":"Choose?"}]},"tool_use_id":"tool-q1"}})
    answer=json.loads(sys.stdin.readline())
    if answer.get("type")!="control_response":
        raise SystemExit(7)
    send({"type":"result","session_id":session,"subtype":"success","is_error":False,"result":"native final findings"})
# Keep native process alive through wrapper persistence; halt terminates it.
sys.stdin.read()
"""


class NativeRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="p62-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.worktree = self.root / "worktree"
        self.worktree.mkdir()
        self.store = ControllerStore(self.root / "controller/bindings.sqlite")
        self.config = ResolverConfig(
            self.root / "resolver/sock",
            self.store.path,
            self.root / "control.key",
            self.root / "requester.key",
            "requester-one",
        )
        for path, key in (
            (self.config.control_key_file, "c" * 64),
            (self.config.requester_key_file, "r" * 64),
        ):
            path.write_text(key)
            path.chmod(0o600)
        self.service = ResolverService(self.store, "c" * 64, "r" * 64, "requester-one")
        self.server = ResolverServer(self.config.socket_path, self.service)
        threading.Thread(
            target=self.server.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        ).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.client = ResolverClient(self.config)
        self.receiver = ReceiverStore(self.root / "receiver/inbox.sqlite")
        self.http = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.receiver, b"fixture-auth")
        )
        threading.Thread(
            target=self.http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        ).start()
        self.addCleanup(self.http.server_close)
        self.addCleanup(self.http.shutdown)
        self.stub = self.root / "native-stub.py"
        self.stub.write_text(
            '#!/usr/bin/env -S uv run --script\n# /// script\n# requires-python = ">=3.11"\n# dependencies = []\n# ///\n'
            + STUB
        )
        self.stub.chmod(0o700)

    def test_each_native_process_waits_for_real_requester_then_captures_and_delivers(
        self,
    ):
        for provider, cls in (
            ("codex", CodexAppServerAdapter),
            ("claude", ClaudePrintAdapter),
        ):
            with self.subTest(provider=provider):
                run = spec(
                    "one",
                    provider,
                    worktree=str(self.worktree),
                    artifact_roots=(str(self.root / provider),),
                    rex_block=f"block-{provider}",
                )
                # Each provider gets distinct immutable run/ownership; requester is fixed.
                if provider == "claude":
                    from dataclasses import replace

                    run = replace(run, run_id="two", task_id="task-two")
                plan = LaunchPlan(
                    run,
                    f"{provider}-stdio",
                    None,
                    None,
                    f"connection-{provider}",
                    "offline",
                )
                adapter = cls(
                    executable=str(self.stub),
                    env={**os.environ, "FIXTURE_MODE": provider},
                    prompt="trusted brief",
                )
                runtime = NativeRuntime(
                    plan,
                    adapter,
                    self.client,
                    ticket_check=lambda _: True,
                    config_check=lambda _: True,
                )
                results = []

                def execute():
                    try:
                        results.append(runtime.run(timeout=10))
                    except Exception as error:
                        results.append(error)

                with patch(
                    "grokbot_callback.bound_config",
                    return_value=(
                        urlsplit(f"http://127.0.0.1:{self.http.server_port}/callback"),
                        "Authorization",
                        "fixture-auth",
                    ),
                ):
                    thread = threading.Thread(target=execute)
                    thread.start()
                    deadline = time.monotonic() + 5
                    question = None
                    while time.monotonic() < deadline:
                        question = next(
                            (
                                body
                                for _, body in self.receiver.pending()
                                if body.get("event") == "needs_input"
                                and body.get("run_id") == run.run_id
                            ),
                            None,
                        )
                        if question:
                            break
                        time.sleep(0.01)
                    self.assertIsNotNone(question, results)
                    self.assertIsNone(adapter.process.process.poll())
                    self.client.answer(
                        run.run_id,
                        1,
                        question["turn_id"],
                        question["request_id"],
                        {"answers": {"choice": {"answers": ["yes"]}}}
                        if provider == "codex"
                        else {"answers": {"Choose?": "yes"}},
                    )
                    thread.join(10)
                self.assertFalse(thread.is_alive())
                self.assertEqual(len(results), 1)
                self.assertIsInstance(results[0], str, results)
                output = runtime.capture.path.read_text()
                self.assertIn("native final findings", output)
                self.assertNotIn("trusted brief", output)
                self.assertEqual(
                    stat.S_IMODE(runtime.capture.path.stat().st_mode), 0o600
                )
                finals = [
                    body
                    for _, body in self.receiver.pending()
                    if body.get("event") == "run_finished"
                    and body.get("run_id") == run.run_id
                ]
                self.assertEqual(len(finals), 1)
                self.assertEqual(finals[0]["last_message"], "native final findings")
                self.assertEqual(finals[0]["rex_block"], run.rex_block)
                self.assertTrue(self.store.completed(runtime.identity))

    def test_cli_refuses_before_request_read_and_cannot_select_legacy_profile(self):
        with patch("native_runner.read_request", side_effect=AssertionError("read")):
            self.assertEqual(
                main(
                    [
                        "--request",
                        "/missing",
                        "--provider",
                        "codex",
                        "--guard-profile",
                        "codex_review_read_only",
                    ]
                ),
                15,
            )
        with self.assertRaises(SystemExit):
            main(
                [
                    "--request",
                    "/missing",
                    "--provider",
                    "claude",
                    "--guard-profile",
                    "legacy_claude_mode_2",
                ]
            )

    def test_recover_same_alive_pipe_after_controller_fence_preserves_question(self):
        run = spec(
            "one",
            "codex",
            worktree=str(self.worktree),
            artifact_roots=(str(self.root / "resume"),),
        )
        plan = LaunchPlan(
            run, "codex-app-server-stdio", None, None, "connection-resume", "offline"
        )
        adapter = CodexAppServerAdapter(
            executable=str(self.stub),
            env={**os.environ, "FIXTURE_MODE": "codex"},
            prompt="brief",
        )
        old = NativeRuntime(
            plan,
            adapter,
            self.client,
            ticket_check=lambda _: True,
            config_check=lambda _: True,
        )
        bound = old.controller.start(plan)
        frame = adapter.poll(2)
        self.assertEqual(frame.event.kind.value, "question")
        self.client.event(old.channel, frame.event)
        old.request_map.write_text(
            json.dumps({frame.event.request_id: frame.request_id})
        )
        old.request_map.chmod(0o600)
        for heartbeat in old.controller.heartbeats.values():
            heartbeat.stop()
        old.controller.heartbeats.clear()
        old.capture.close()
        self.store.fence_all()
        resumed = NativeRuntime(
            plan,
            adapter,
            self.client,
            ticket_check=lambda _: True,
            config_check=lambda _: True,
            resume=True,
        )
        result = []

        def execute():
            try:
                result.append(resumed.run(timeout=10, recover_identity=bound.identity))
            except Exception as error:
                result.append(error)

        with patch(
            "grokbot_callback.bound_config",
            return_value=(
                urlsplit(f"http://127.0.0.1:{self.http.server_port}/callback"),
                "Authorization",
                "fixture-auth",
            ),
        ):
            thread = threading.Thread(target=execute)
            thread.start()
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not any(
                body.get("event") == "needs_input"
                for _, body in self.receiver.pending()
            ):
                time.sleep(0.01)
            self.assertIsNone(adapter.process.process.poll())
            self.client.answer(
                run.run_id,
                1,
                bound.current_turn,
                frame.event.request_id,
                {"answers": {"choice": {"answers": ["yes"]}}},
            )
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(result[0], str, result)
        self.assertIn("native final findings", resumed.capture.path.read_text())

    def test_private_launch_request_roundtrip_preserves_exact_scope(self):
        plan = LaunchPlan(
            spec("one"), "codex-app-server-stdio", None, None, "connection-1", "offline"
        )
        path = self.root / "launch/request.json"
        write_request(path, plan, "codex_review_read_only")
        actual, profile = read_request(path)
        self.assertEqual((actual, profile), (plan, "codex_review_read_only"))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        with self.assertRaises(FileExistsError):
            write_request(path, plan, "codex_review_read_only")
        self.assertEqual(read_request(path)[0], plan)

    def test_wrapper_transport_failure_is_durable_and_never_success(self):
        run = spec(
            "one",
            "codex",
            worktree=str(self.worktree),
            artifact_roots=(str(self.root / "failed"),),
        )
        plan = LaunchPlan(
            run, "codex-app-server-stdio", None, None, "connection-failed", "offline"
        )
        adapter = CodexAppServerAdapter(
            executable=str(self.stub),
            env={**os.environ, "FIXTURE_MODE": "codex"},
            prompt="brief",
        )
        runtime = NativeRuntime(
            plan,
            adapter,
            self.client,
            ticket_check=lambda _: True,
            config_check=lambda _: True,
            send=lambda *_: False,
        )
        with patch.object(
            adapter, "poll", side_effect=RuntimeError("fixture transport EOF")
        ):
            with self.assertRaises(RuntimeError):
                runtime.run(timeout=2)
        failures = [
            json.loads(body)
            for _, kind, body in self.store.pending_outbox()
            if kind == "run_rejected"
        ]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["status"], "failed")
        self.assertEqual(failures[0]["ticket_id"], run.ticket_id)
        self.assertIsNone(failures[0]["usage_limit"])
        self.assertIsNotNone(adapter.process.process.poll())

    def test_one_second_sqlite_lock_does_not_drop_native_failure_callback(self):
        run = spec(
            "busy-failure",
            "codex",
            worktree=str(self.worktree),
            artifact_roots=(str(self.root / "busy-failure"),),
        )
        plan = LaunchPlan(
            run, "codex-app-server-stdio", None, None, "connection-busy", "offline"
        )
        adapter = CodexAppServerAdapter(
            executable=str(self.stub),
            env={**os.environ, "FIXTURE_MODE": "codex"},
            prompt="brief",
        )
        runtime = NativeRuntime(
            plan,
            adapter,
            self.client,
            ticket_check=lambda _: True,
            config_check=lambda _: True,
            send=lambda *_: False,
        )
        polling = threading.Event()
        fail_transport = threading.Event()

        def failed_poll(_timeout):
            polling.set()
            self.assertTrue(fail_transport.wait(5))
            raise RuntimeError("fixture transport EOF")

        result = []

        def execute():
            try:
                runtime.run(timeout=5)
            except Exception as error:
                result.append(error)

        with patch.object(adapter, "poll", side_effect=failed_poll):
            thread = threading.Thread(target=execute)
            thread.start()
            try:
                self.assertTrue(polling.wait(5))
                with closing(self.store._connect()) as blocker:
                    blocker.execute("BEGIN IMMEDIATE")
                    fail_transport.set()
                    time.sleep(1.1)
                    blocker.execute("COMMIT")
            finally:
                fail_transport.set()
                thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(result), 1)
        self.assertIsInstance(result[0], RuntimeError)
        failures = [
            json.loads(body)
            for _, kind, body in self.store.pending_outbox()
            if kind == "run_rejected" and json.loads(body).get("run_id") == run.run_id
        ]
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0]["status"], "failed")
        with closing(self.store._connect()) as db:
            state = db.execute(
                "SELECT state FROM runs WHERE run_id=?", (run.run_id,)
            ).fetchone()[0]
        self.assertEqual(state, "suspended")

    def test_slow_receiver_cannot_kill_or_block_native_output(self):
        run = spec(
            "one",
            "codex",
            worktree=str(self.worktree),
            artifact_roots=(str(self.root / "slow-receiver"),),
        )
        plan = LaunchPlan(
            run, "codex-app-server-stdio", None, None, "connection-slow", "offline"
        )
        marker = self.root / "frames-emitted"
        adapter = CodexAppServerAdapter(
            executable=str(self.stub),
            env={
                **os.environ,
                "FIXTURE_MODE": "codex",
                "FIXTURE_FLOOD": "1",
                "FIXTURE_FRAMES_MARKER": str(marker),
            },
            prompt="brief",
        )
        sending, release = threading.Event(), threading.Event()

        def slow_send(key, body):
            if body.get("event") == "needs_input":
                sending.set()
                release.wait(8)
            return True

        runtime = NativeRuntime(
            plan,
            adapter,
            self.client,
            ticket_check=lambda _: True,
            config_check=lambda _: True,
            send=slow_send,
        )
        result = []

        def execute():
            try:
                result.append(runtime.run(timeout=12))
            except Exception as error:
                result.append(error)

        thread = threading.Thread(target=execute)
        thread.start()
        try:
            self.assertTrue(sending.wait(3))
            deadline = time.monotonic() + 4
            while not marker.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(marker.exists(), result)
            self.assertIsNone(adapter.process.process.poll())
            self.assertTrue(thread.is_alive())
            self.client.answer(
                run.run_id,
                1,
                runtime.turn,
                "7",
                {"answers": {"choice": {"answers": ["yes"]}}},
            )
        finally:
            release.set()
            thread.join(12)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(result[0], str, result)

    def test_runner_preflight_and_missing_request_reject_then_allow_owned_cleanup(self):
        for missing in (False, True):
            name = "missing" if missing else "preflight"
            run = spec(
                name,
                "codex",
                mode="review",
                worktree=str(self.worktree),
                artifact_roots=(str(self.root / name),),
            )
            plan = LaunchPlan(
                run,
                "codex-app-server-stdio",
                None,
                None,
                f"connection-{name}",
                "offline",
            )
            self.store.attach(plan)
            path = self.root / name / "request.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            if not missing:
                write_request(path, plan, "codex_review_read_only")
            args = [
                "--request",
                str(path),
                "--provider",
                "codex",
                "--guard-profile",
                "codex_review_read_only",
            ]
            with (
                patch("native_runner.guard_profiles.require_launch"),
                patch("native_runner.ResolverConfig.load", return_value=self.config),
                patch("native_runner.validate_ticket", return_value=False),
                patch("native_runner.time.monotonic", side_effect=[0, 11])
                if missing
                else patch("native_runner.validate_config", return_value=False),
            ):
                self.assertEqual(main(args), 1)
            failures = [
                json.loads(body)
                for _, kind, body in self.store.pending_outbox()
                if kind == "run_rejected" and json.loads(body)["run_id"] == name
            ]
            self.assertEqual(len(failures), 1)
            with (
                patch("native_runner.guard_profiles.require_launch"),
                patch("native_runner.ResolverConfig.load", return_value=self.config),
                patch("native_runner.discard_owned_record"),
                patch("native_runner.close_owned_rex", return_value=True) as close,
            ):
                self.assertEqual(main([*args, "--cleanup"]), 0)
                self.assertEqual(close.call_args.args[0].rex_block, run.rex_block)

    def test_answer_then_native_failure_or_limit_emits_terminal_callback_without_hang(
        self,
    ):
        for scenario, status in (("failed", "failed"), ("limited", "blocked")):
            with self.subTest(scenario=scenario):
                run = spec(
                    scenario,
                    "codex",
                    requester="requester-one",
                    worktree=str(self.worktree),
                    artifact_roots=(str(self.root / scenario),),
                )

                plan = LaunchPlan(
                    run,
                    "codex-app-server-stdio",
                    None,
                    None,
                    f"connection-{scenario}",
                    "offline",
                )
                adapter = CodexAppServerAdapter(
                    executable=str(self.stub),
                    env={
                        **os.environ,
                        "FIXTURE_MODE": "codex",
                        "FIXTURE_RESULT": scenario,
                    },
                    prompt="brief",
                )
                runtime = NativeRuntime(
                    plan,
                    adapter,
                    self.client,
                    ticket_check=lambda _: True,
                    config_check=lambda _: True,
                )
                result = []

                def execute():
                    try:
                        result.append(runtime.run(timeout=8))
                    except Exception as error:
                        result.append(error)

                with patch(
                    "grokbot_callback.bound_config",
                    return_value=(
                        urlsplit(f"http://127.0.0.1:{self.http.server_port}/callback"),
                        "Authorization",
                        "fixture-auth",
                    ),
                ):
                    thread = threading.Thread(target=execute)
                    thread.start()
                    deadline = time.monotonic() + 3
                    question = None
                    while time.monotonic() < deadline:
                        question = next(
                            (
                                body
                                for _, body in self.receiver.pending()
                                if body.get("event") == "needs_input"
                                and body.get("run_id") == run.run_id
                            ),
                            None,
                        )
                        if question:
                            break
                        time.sleep(0.01)
                    self.assertIsNotNone(question, result)
                    self.client.answer(
                        run.run_id,
                        1,
                        question["turn_id"],
                        question["request_id"],
                        {"answers": {"choice": {"answers": ["yes"]}}},
                    )
                    thread.join(8)
                self.assertFalse(thread.is_alive())
                self.assertIsInstance(result[0], str, result)
                from contextlib import closing

                with closing(self.receiver._connect()) as db:
                    rows = [
                        json.loads(row[0])
                        for row in db.execute("SELECT payload FROM inbox").fetchall()
                    ]
                terminal = [
                    body
                    for body in rows
                    if body.get("event") == "run_finished"
                    and body.get("run_id") == run.run_id
                ]
                self.assertEqual(len(terminal), 1)
                self.assertEqual(terminal[0]["status"], status)

    def test_duplicate_runner_cannot_reject_the_launch_owner(self):
        from dataclasses import replace

        run = spec(
            "duplicate",
            "codex",
            mode="review",
            worktree=str(self.worktree),
            artifact_roots=(str(self.root / "duplicate"),),
        )
        run = replace(run, brief_ref=str(self.root / "brief.md"))
        plan = LaunchPlan(
            run, "codex-app-server-stdio", None, None, "connection-duplicate", "offline"
        )
        self.store.attach(plan)
        request = self.root / "duplicate/request.json"
        write_request(request, plan, "codex_review_read_only")
        Path(run.brief_ref).write_text("offline brief")
        Path(run.brief_ref).chmod(0o600)
        self.store.claim_bootstrap(plan)
        bound_identity = identity(run)
        self.store.bind(run.run_id, bound_identity)
        self.store.admit_turn(
            bound_identity,
            "startup-turn",
            validate_ticket=lambda _: True,
            validate_config=lambda _: True,
        )
        args = [
            "--request",
            str(request),
            "--provider",
            "codex",
            "--guard-profile",
            "codex_review_read_only",
        ]
        owner_entered = threading.Event()
        release_owner = threading.Event()
        owner_result = []
        runtime_calls = [0]

        def owner_run(runtime):
            runtime_calls[0] += 1
            if runtime_calls[0] > 1:
                raise RuntimeError("duplicate startup failed")
            owner_entered.set()
            self.assertTrue(release_owner.wait(5))
            runtime.store.mark_release_started(run, "startup-turn")
            return "released"

        with (
            patch("native_runner.ResolverConfig.load", return_value=self.config),
            patch("native_runner.guard_profiles.require_launch"),
            patch("native_runner.validate_ticket", return_value=True),
            patch("native_runner.validate_config", return_value=True),
            patch("native_runner.NativeRuntime.run", owner_run),
            patch("native_providers.CodexAppServerAdapter", return_value=Mock()),
        ):
            owner = threading.Thread(target=lambda: owner_result.append(main(args)))
            owner.start()
            try:
                self.assertTrue(owner_entered.wait(5))
                # The first runner owns the admitted startup while release is pending.
                self.assertEqual(main(args), 1)
                # Cleanup with the wrong immutable profile must not reject it either.
                self.assertEqual(main([*args[:-1], "mechanical", "--cleanup"]), 1)
                with closing(self.store._connect()) as db:
                    state = db.execute(
                        "SELECT state FROM runs WHERE run_id=?", (run.run_id,)
                    ).fetchone()[0]
                self.assertEqual(state, "admitted")
            finally:
                release_owner.set()
                owner.join(5)
        self.assertFalse(owner.is_alive())
        self.assertEqual(owner_result, [0])
        with closing(self.store._connect()) as db:
            released = db.execute(
                "SELECT release_started FROM runtime_bootstraps WHERE run_id=?",
                (run.run_id,),
            ).fetchone()[0]
        self.assertEqual(released, 1)

    def test_runner_waits_for_launcher_registration_before_taking_ownership(self):
        from dataclasses import replace

        run = replace(
            spec("late-attach", "codex", mode="review"),
            worktree=str(self.worktree),
            brief_ref=str(self.root / "late-brief.md"),
            artifact_roots=(str(self.root / "late-attach"),),
        )
        Path(run.artifact_roots[0]).mkdir(mode=0o700)
        Path(run.brief_ref).write_text("offline brief")
        Path(run.brief_ref).chmod(0o600)
        plan = LaunchPlan(
            run, "codex-app-server-stdio", None, None, "late-connection", "offline"
        )
        request = Path(run.artifact_roots[0]) / "request.json"

        def publish_after_pane_start(*_args):
            self.store.attach(plan)
            write_request(request, plan, "codex_review_read_only")

        with (
            patch("native_runner.ResolverConfig.load", return_value=self.config),
            patch(
                "native_runner.guard_profiles.require_launch",
                side_effect=publish_after_pane_start,
            ),
            patch("native_runner.validate_ticket", return_value=True),
            patch("native_runner.validate_config", return_value=True),
            patch("native_runner.NativeRuntime") as runtime,
            patch("native_providers.CodexAppServerAdapter", return_value=Mock()),
        ):
            self.assertEqual(
                main(
                    [
                        "--request",
                        str(request),
                        "--provider",
                        "codex",
                        "--guard-profile",
                        "codex_review_read_only",
                    ]
                ),
                0,
            )
        runtime.assert_called_once()
        runtime.return_value.run.assert_called_once()

    def test_cleanup_through_main_bypasses_refused_launch_gate_and_closes_owned_pane(
        self,
    ):
        run = spec(
            "gate-cleanup",
            "codex",
            mode="review",
            worktree=str(self.worktree),
            artifact_roots=(str(self.root / "gate-cleanup"),),
        )
        Path(run.artifact_roots[0]).mkdir(parents=True)
        plan = LaunchPlan(
            run, "codex-app-server-stdio", None, None, "connection-cleanup", "offline"
        )
        self.store.attach(plan)
        args = [
            "--request",
            str(self.root / "gate-cleanup/request.json"),
            "--provider",
            "codex",
            "--guard-profile",
            "codex_review_read_only",
        ]
        with (
            patch("native_runner.ResolverConfig.load", return_value=self.config),
            patch("native_runner.read_request", side_effect=AssertionError("read")),
        ):
            self.assertEqual(main(args), 15)
        with (
            patch("native_runner.ResolverConfig.load", return_value=self.config),
            patch("native_runner.discard_owned_record"),
            patch("native_runner.close_owned_rex", return_value=True) as close,
        ):
            self.assertEqual(main([*args, "--cleanup"]), 0)
            self.assertEqual(close.call_args.args[0].rex_block, run.rex_block)

    def test_wait_over_24_hours_keeps_lease_marks_bot_and_queues_answer_until_reverified(
        self,
    ):
        now = [datetime.now(UTC).timestamp()]

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(now[0], tz)

        run = spec(
            "one",
            "codex",
            mode="review",
            worktree=str(self.worktree),
            artifact_roots=(str(self.root / "long-wait"),),
        )
        path = self.root / "ticket.json"
        record = {
            "task_id": run.task_id,
            "ticket_id": run.ticket_id,
            "ticket_url": f"https://linear.app/clzmj/issue/{run.ticket_id}",
            "status": "In Progress",
            "verified_by": "dinesh",
            "verified_at": datetime.fromtimestamp(now[0], UTC).isoformat(),
        }
        path.write_text(json.dumps(record))
        path.chmod(0o600)
        plan = LaunchPlan(
            run, "codex-app-server-stdio", None, None, "connection-1", "offline"
        )
        provider = Mock()
        native = identity(run)
        provider.open_idle.return_value = native
        provider.reserve_turn.return_value = "turn-1"
        provider._client_build = provider._server_build = None
        runtime = NativeRuntime(
            plan, provider, self.client, config_check=lambda _: True
        )
        runtime.store.clock = self.store.clock = lambda: now[0]
        self.addCleanup(runtime.capture.close)
        self.addCleanup(runtime.controller.stop)
        with (
            patch("ticket_guard.record_path", return_value=path),
            patch("ticket_guard.datetime", Clock),
            patch(
                "native_runner.subprocess.run",
                return_value=type("Git", (), {"stdout": run.reviewed_head})(),
            ),
        ):
            runtime.controller.start(plan)
            self.client.event(
                runtime.channel,
                Event(
                    Kind.QUESTION,
                    "turn-1",
                    request_id="q1",
                    payload={"question": "choose"},
                ),
            )
            heartbeat = runtime.controller.heartbeats[native]
            for _ in range(376):
                now[0] += 240
                self.assertTrue(heartbeat.tick())
            provider.halt.assert_not_called()
            self.assertFalse(native_runner.validate_ticket(run))
            self.assertTrue(native_runner.validate_live_ticket(run))
            markers = [
                json.loads(body)
                for _, _, body in runtime.store.pending_outbox()
                if json.loads(body).get("kind") == "ticket_verification"
            ]
            self.assertEqual(len(markers), 1)
            self.assertEqual(
                runtime.store.resolve(native, "turn-1", allow_waiting=True).state,
                "waiting",
            )
            answer = {"answers": {"choose": {"answers": ["yes"]}}}
            self.client.answer(run.run_id, 1, "turn-1", "q1", answer)
            runtime.native_requests["q1"] = "q1"
            runtime._answers()
            provider.answer.assert_not_called()
            record["verified_at"] = datetime.fromtimestamp(now[0], UTC).isoformat()
            path.write_text(json.dumps(record))
            runtime._answers()
            provider.answer.assert_called_once_with("q1", answer)
            self.assertTrue(heartbeat.tick())
            self.assertIsNotNone(
                runtime.store.event(
                    native,
                    Event(
                        Kind.RESULT,
                        "turn-1",
                        completed=True,
                        success=True,
                        result="finished",
                    ),
                )
            )
            record["status"] = ticket_guard.TicketStatus.DONE.value
            path.write_text(json.dumps(record))
            self.assertFalse(heartbeat.tick())
            provider.halt.assert_called_once_with(native)

    def test_gate_closes_after_attach_rejects_registered_pane_without_reading_request(
        self,
    ):
        run = spec(
            "gate-closed",
            "codex",
            mode="review",
            worktree=str(self.worktree),
            artifact_roots=(str(self.root / "gate-closed"),),
        )
        Path(run.artifact_roots[0]).mkdir(parents=True)
        self.store.attach(
            LaunchPlan(
                run, "codex-app-server-stdio", None, None, "connection-gate", "offline"
            )
        )
        args = [
            "--request",
            str(self.root / "gate-closed/request.json"),
            "--provider",
            "codex",
            "--guard-profile",
            "codex_review_read_only",
        ]
        with (
            patch("native_runner.ResolverConfig.load", return_value=self.config),
            patch(
                "native_runner.read_request", side_effect=AssertionError("request read")
            ),
        ):
            self.assertEqual(main(args), 15)
        self.assertTrue(self.store.cleanup_bootstrap(run, close=lambda _: True))

    def test_head_pin_applies_to_review_not_implementation_or_mechanical(self):
        from dataclasses import replace

        run = spec("head", "codex", mode="review")
        with (
            patch("native_runner.ticket_observation", return_value=(None, False)),
            patch(
                "native_runner.subprocess.run",
                return_value=type("Git", (), {"stdout": "new-head"})(),
            ) as git,
        ):
            self.assertFalse(native_runner.validate_ticket(run))
            git.reset_mock()
            self.assertTrue(
                native_runner.validate_ticket(replace(run, mode="implement"))
            )
            self.assertTrue(
                native_runner.validate_ticket(replace(run, mode="mechanical"))
            )
            git.assert_not_called()


if __name__ == "__main__":
    unittest.main()
