#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Offline process tests for native provider wire adapters."""

from __future__ import annotations

import os
import json
import stat
import sys
import tempfile
import textwrap
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from native_providers import (  # noqa: E402
    ClaudePrintAdapter,
    CodexAppServerAdapter,
    NativeAdapterError,
    NativeFrame,
    StdioProcess,
)
from guard_binding import RunSpec  # noqa: E402
from guard_policy import Provider  # noqa: E402
from provider_events import Event  # noqa: E402
from run_controller import LaunchPlan  # noqa: E402


def make_plan(tmp: Path, provider: Provider) -> LaunchPlan:
    spec = RunSpec(
        run_id="run-62",
        generation=1,
        provider=provider,
        task_id="PER-62",
        ticket_id="PER-62",
        requester="test",
        callback_ref="callback",
        label="offline fixture prompt",
        mode="test",
        worktree=str(tmp),
        reviewed_head="abc",
        brief_ref="brief",
        artifact_roots=(str(tmp),),
        parent_run_id=None,
        rex_session="session",
        rex_window="window",
        rex_block="block",
        config_digest="cfg",
        policy_digest="policy",
        ticket_verified_at="2026-01-01T00:00:00Z",
        model_request="fixture-model",
        model_effort="low",
    )
    return LaunchPlan(spec, "candidate", None, None, "fixture-connection", "capability")


FIXTURE = r"""import json, os, sys, time
if sys.argv[1:3] == ["auth", "status"]:
    print(json.dumps({"loggedIn":True,"authMethod":"claude.ai"}))
    raise SystemExit(0)
mode = os.environ.get("FIXTURE_MODE", "codex")
sys.stderr.write("fixture diagnostic " * 10000)
sys.stderr.flush()
def send(value):
    data = (json.dumps(value) + "\n").encode()
    for offset in range(0, len(data), 3):
        sys.stdout.buffer.write(data[offset:offset + 3])
        sys.stdout.buffer.flush()
        time.sleep(0.001)
if mode == "codex":
    for line in sys.stdin:
        req = json.loads(line)
        method = req.get("method")
        if method == "initialize":
            send({"id": req["id"], "result": {"serverInfo": {"name":"fake-server", "version":"fixture"}}})
        elif method == "account/read":
            send({"id":req["id"],"result":{"account":{"type":"chatgpt"}}})
        elif method == "model/list":
            send({"id":req["id"],"result":{"data":[{"model":"fixture-model","supportedReasoningEfforts":[{"reasoningEffort":"low"}]}],"nextCursor":None}})
        elif method == "thread/start":
            send({"id": req["id"], "result": {"threadId":"thread-fixture"}})
        elif method == "turn/start":
            send({"method":"turn/started", "params":{"threadId":"thread-fixture", "turnId":"turn-fixture"}})
            send({"id":req["id"], "result":{"turn":{"id":"turn-fixture"}}})
            send({"jsonrpc":"2.0", "id":43, "method":"item/tool/requestUserInput", "params":{"threadId":"thread-fixture", "turnId":"turn-fixture", "questions":[{"id":"q1", "question":"Continue?"}]}})
            response = json.loads(sys.stdin.readline())
            if response.get("id") != 43:
                sys.exit(4)
            send({"method":"item/agentMessage/delta", "params":{"threadId":"thread-fixture", "turnId":"turn-fixture", "itemId":"item-1", "delta":"done"}})
            send({"method":"item/completed", "params":{"threadId":"thread-fixture", "turnId":"turn-fixture", "item":{"id":"item-1", "type":"agentMessage", "phase":"final_answer", "text":"done"}}})
            send({"method":"turn/completed", "params":{"threadId":"thread-fixture", "turn":{"id":"turn-fixture", "status":"completed", "items":[]}}})
        elif method == "stop":
            break
else:
    first = sys.stdin.readline()
    if not first:
        sys.exit(3)
    msg = json.loads(first)
    send({"type":"control_request", "session_id":msg.get("session_id"),
          "request_id":"tool-request", "request":{"subtype":"can_use_tool",
          "tool_name":"AskUserQuestion", "input":{"questions":[{"question":"Continue?", "multiSelect":False}]}}})
    response = json.loads(sys.stdin.readline())
    if response.get("type") != "control_response":
        sys.exit(5)
    send({"type":"result", "subtype":"success", "is_error":False, "session_id":msg.get("session_id"), "result":"done"})
    # Keep the process alive for the controller output pump.
    while sys.stdin.readline():
        pass
"""


class NativeProviderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.stub = self.root / "native-stub.py"
        self.stub.write_text(
            "#!/usr/bin/env -S uv run --script\n"
            '# /// script\n# requires-python = ">=3.11"\n# dependencies = []\n# ///\n'
            + textwrap.dedent(FIXTURE)
        )
        self.stub.chmod(self.stub.stat().st_mode | stat.S_IXUSR)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def require_frame(self, frame: NativeFrame | None) -> NativeFrame:
        assert frame is not None
        return frame

    def require_event(self, frame: NativeFrame) -> Event:
        assert frame.event is not None
        return frame.event

    def test_codex_handshake_and_turn_id_race_stays_unqualified(self) -> None:
        adapter = CodexAppServerAdapter(
            executable=str(self.stub),
            env={**os.environ, "FIXTURE_MODE": "codex"},
            prompt="trusted brief text",
        )
        try:
            identity = adapter.open_idle(make_plan(self.root, Provider.CODEX))
            process = adapter.process
            assert process is not None
            token = adapter.reserve_turn(identity)
            self.assertTrue(token)
            adapter.release_turn(identity, token)
            early = self.require_frame(adapter.poll(1))
            approval = self.require_frame(adapter.poll(1))
            early_event = self.require_event(early)
            approval_event = self.require_event(approval)
            self.assertTrue(early.qualified)
            self.assertTrue(early.observed_before_correlation)
            self.assertEqual(early_event.turn_id, token)
            self.assertEqual(approval.kind, "control_request")
            self.assertEqual(approval.request_id, 43)
            self.assertEqual(approval_event.turn_id, token)
            assert approval.request_id is not None
            adapter.answer(
                approval.request_id, {"answers": {"q1": {"answers": ["yes"]}}}
            )
            delta = self.require_frame(adapter.poll(1))
            item = self.require_frame(adapter.poll(1))
            completed = self.require_frame(adapter.poll(1))
            delta_event = self.require_event(delta)
            item_event = self.require_event(item)
            completed_event = self.require_event(completed)
            self.assertEqual(delta_event.result, "done")
            self.assertTrue(delta.qualified)
            self.assertEqual(item_event.result, "done")
            self.assertEqual(item_event.kind.value, "result")
            self.assertFalse(item_event.completed)
            self.assertEqual(completed_event.result, "done")
            self.assertEqual(completed_event.turn_id, token)
            self.assertTrue(completed_event.success)
            self.assertLessEqual(process.stderr_size, 65_536)
        finally:
            if adapter.process is not None:
                adapter.process.close()

    def test_claude_waits_for_release_and_keeps_stream_alive_for_answer(self) -> None:
        adapter = ClaudePrintAdapter(
            executable=str(self.stub),
            env={**os.environ, "FIXTURE_MODE": "claude"},
            prompt="trusted brief text",
        )
        try:
            identity = adapter.open_idle(make_plan(self.root, Provider.CLAUDE))
            process = adapter.process
            assert process is not None
            self.assertIn("--restricted", process.argv)
            self.assertIn("Read,Glob,Grep,AskUserQuestion", process.argv)
            token = adapter.reserve_turn(identity)
            self.assertIsNone(adapter.poll(0.05))
            adapter.release_turn(identity, token)
            question = self.require_frame(adapter.poll(1))
            question_event = self.require_event(question)
            self.assertEqual(question.kind, "control_request")
            self.assertEqual(question_event.kind.value, "question")
            self.assertEqual(question_event.turn_id, token)
            self.assertIsNone(question.native_turn_id)
            self.assertTrue(question.qualified)
            assert question.request_id is not None
            adapter.answer(
                question.request_id,
                {"answers": {"Continue?": "yes"}},
            )
            result = self.require_frame(adapter.poll(1))
            result_event = self.require_event(result)
            self.assertTrue(result.qualified)
            self.assertEqual(result_event.result, "done")
            self.assertIsNone(process.process.poll())
        finally:
            if adapter.process is not None:
                adapter.process.close()

    def test_exited_process_fails_closed(self) -> None:
        adapter = CodexAppServerAdapter(
            executable=str(self.stub), env={**os.environ, "FIXTURE_MODE": "codex"}
        )
        identity = adapter.open_idle(make_plan(self.root, Provider.CODEX))
        process = adapter.process
        assert process is not None
        process.close()
        with self.assertRaises(NativeAdapterError):
            adapter.poll(0.1)
        adapter.halt(identity)
        self.assertTrue(process.closed)

    def test_codex_daemon_proxy_preserves_controller_connection(self) -> None:
        plan = replace(make_plan(self.root, Provider.CODEX), route="codex-daemon-proxy")
        adapter = CodexAppServerAdapter(
            executable=str(self.stub), env={**os.environ, "FIXTURE_MODE": "codex"}
        )
        version = SimpleNamespace(stdout="codex fixture", stderr="", returncode=0)
        daemon = SimpleNamespace(
            stdout=json.dumps(
                {
                    "status": "running",
                    "socketPath": "/tmp/codex-daemon-control.sock",
                    "appServerVersion": "daemon fixture",
                }
            ),
            stderr="",
            returncode=0,
        )
        try:
            with (
                patch("native_providers.subprocess.run", side_effect=[version, daemon]),
                patch("native_websocket.WebSocketStdioProcess", StdioProcess),
            ):
                identity = adapter.open_idle(plan)
            process = adapter.process
            assert process is not None
            self.assertEqual(adapter.transport, "daemon-proxy")
            self.assertEqual(identity.connection_id, plan.server_connection)
            self.assertNotEqual(identity.server_id, adapter.server_build)
            self.assertEqual(adapter.server_build, "fake-server fixture")
            self.assertEqual(
                process.argv[process.argv.index("--sock") + 1],
                "/tmp/codex-daemon-control.sock",
            )
        finally:
            if adapter.process is not None:
                adapter.process.close()

    def test_subscription_environment_removes_api_auth(self) -> None:
        from native_providers import subscription_environment

        clean = subscription_environment(
            {
                "HOME": "/home/test",
                "OPENAI_API_KEY": "secret",
                "ANTHROPIC_API_KEY": "secret2",
                "CLAUDE_CODE_TOKEN": "secret3",
                "TERM": "xterm",
            }
        )
        self.assertEqual(clean, {"HOME": "/home/test", "TERM": "xterm"})

    def test_declared_native_usage_error_is_limited_but_generic_throttle_unknown(self):
        adapter = CodexAppServerAdapter(prompt="fixture")
        adapter._pending["controller-turn"] = "released:native-turn"
        for code, expected in (
            ("usageLimitExceeded", True),
            ("rateLimitExceeded", None),
        ):
            raw = {
                "method": "turn/completed",
                "params": {
                    "turn": {
                        "id": "native-turn",
                        "status": "failed",
                        "error": {"codexErrorInfo": code},
                    }
                },
            }
            event = adapter._frame(raw).event
            self.assertEqual(event.usage.value, expected)
            self.assertEqual(event.turn_id, "controller-turn")
            self.assertFalse(event.success)

    def test_default_environment_does_not_forward_bot_or_project_secrets(self):
        from native_providers import subscription_environment

        with patch.dict(
            os.environ,
            {
                "DOPPLER_TOKEN": "fixture",
                "GROKBOT_CALLBACK": "wrong",
                "SSH_AUTH_SOCK": "socket",
            },
        ):
            clean = subscription_environment()
        self.assertNotIn("DOPPLER_TOKEN", clean)
        self.assertNotIn("GROKBOT_CALLBACK", clean)
        self.assertNotIn("SSH_AUTH_SOCK", clean)

    def test_api_account_refuses_before_first_turn(self):
        adapter = CodexAppServerAdapter(
            executable=str(self.stub),
            env={**os.environ, "FIXTURE_MODE": "codex"},
            prompt="brief",
        )
        with patch.object(
            adapter, "_rpc", side_effect=[{}, {"account": {"type": "apiKey"}}]
        ):
            with self.assertRaisesRegex(NativeAdapterError, "subscription"):
                adapter.open_idle(make_plan(self.root, Provider.CODEX))
        process = adapter.process
        assert process is not None
        self.assertIsNotNone(process.process.poll())
        other = ClaudePrintAdapter(executable=str(self.stub), prompt="brief")
        result = type(
            "Result",
            (),
            {"stdout": '{"loggedIn":true,"authMethod":"api_key"}', "returncode": 0},
        )()
        with (
            patch("native_providers.subprocess.run", return_value=result),
            patch.object(other, "_start", side_effect=AssertionError("process")),
        ):
            with self.assertRaisesRegex(NativeAdapterError, "subscription"):
                other.open_idle(make_plan(self.root, Provider.CLAUDE))


if __name__ == "__main__":
    unittest.main()
