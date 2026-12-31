"""Process-alive native-shaped stubs through real Unix/HTTP transports."""

import json
import os
from pathlib import Path
import stat
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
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
from test_guard_binding import spec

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
            answer=json.loads(sys.stdin.readline())
            if answer.get("id")!=7 or "result" not in answer:
                raise SystemExit(6)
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
        self.temp = tempfile.TemporaryDirectory(dir="/private/tmp")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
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


if __name__ == "__main__":
    unittest.main()
