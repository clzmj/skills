#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import claude_sessions as claude
import codex_sessions as store


class ClaudeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)
        for item in (
            patch.object(store, "DB", self.path / "coordination.sqlite3"),
            patch.dict(os.environ, {}, clear=True),
        ):
            item.start()
            self.addCleanup(item.stop)
        self.session = "opaque-session:not-a-uuid"
        self.root = claude.identity(self.session)
        self.team = "claude-" + self.session

    def hook(self, event, **data):
        return claude.handle_hook(
            {
                "session_id": self.session,
                "hook_event_name": event,
                "cwd": str(self.path),
                **data,
            }
        )

    def test_callback_failures_do_not_replace_hook_result_or_exception(self):
        result = {"hookSpecificOutput": {"hookEventName": "SessionStart"}}
        for failure in ("callback_context", "callback_members"):
            with (
                self.subTest(failure=failure),
                patch.object(claude, "lifecycle_hook", return_value=result),
                patch.object(
                    store, failure, side_effect=RuntimeError("private callback detail")
                ),
            ):
                self.assertIs(claude.handle_hook({"session_id": self.session}), result)
            original = ValueError("original lifecycle failure")
            with (
                self.subTest(failure=failure, lifecycle="raises"),
                patch.object(claude, "lifecycle_hook", side_effect=original),
                patch.object(
                    store, failure, side_effect=RuntimeError("private callback detail")
                ),
            ):
                with self.assertRaises(ValueError) as raised:
                    claude.handle_hook({"session_id": self.session})
                self.assertIs(raised.exception, original)
        with (
            patch.object(claude, "lifecycle_hook", return_value=result),
            patch.object(
                store.grokbot_callback,
                "notify",
                side_effect=RuntimeError("private callback detail"),
            ),
        ):
            self.assertIs(claude.handle_hook({"session_id": self.session}), result)

    def test_identity_is_provider_namespaced_stable_and_preserves_opaque_ids(self):
        actor_key = store.grokbot_callback.actor_key
        with patch.object(
            store.grokbot_callback, "actor_key", wraps=actor_key
        ) as shared_actor_key:
            child_id = claude.identity(self.session, "agent-a7")
        shared_actor_key.assert_called_once_with(
            claude.AgentKind.CLAUDE, self.session, "agent-a7"
        )
        self.assertEqual(
            child_id, actor_key(claude.AgentKind.CLAUDE, self.session, "agent-a7")
        )
        self.assertEqual(child_id, claude.identity(self.session, "agent-a7"))
        self.assertNotEqual(
            claude.identity(self.session), claude.identity(self.session, "agent-a7")
        )
        self.assertNotEqual(
            claude.identity(self.session, "agent-a7"),
            claude.identity("other", "agent-a7"),
        )
        self.hook("SessionStart", model="haiku", transcript_path="root.jsonl")
        self.hook("SubagentStart", agent_id="agent-a7", agent_type="researcher")
        child = store.member(self.team, claude.identity(self.session, "agent-a7"))
        self.assertEqual(
            (child["provider"], child["native_session"], child["native_id"]),
            ("claude", self.session, "agent-a7"),
        )
        self.assertEqual(child["parent"], self.root)
        self.assertEqual(child["parent_source"], "hook")
        self.assertEqual(
            child["model"], ""
        )  # Hook does not claim an unobserved inherited model.
        self.assertEqual(store.member(self.team, self.root)["model"], "haiku")
        self.assertEqual(child["transcript"], "")
        for invalid in ("", "line\nbreak", 123, "x" * 257):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                claude.identity(invalid)

    def test_native_tool_actor_does_not_overwrite_root_and_parent_can_be_refined(self):
        self.hook("SessionStart")
        for agent in ("first", "second"):
            self.hook("SubagentStart", agent_id=agent)
        claude.register(
            self.team, self.session, "second", parent_agent="first", provisional=False
        )
        self.hook(
            "PreToolUse",
            agent_id="second",
            tool_name="Bash",
            transcript_path="root.jsonl",
        )
        child = store.member(self.team, claude.identity(self.session, "second"))
        self.assertEqual(child["parent"], claude.identity(self.session, "first"))
        self.assertEqual(child["parent_source"], "explicit")
        self.assertEqual(child["state"], "working")
        self.assertEqual(child["transcript"], "")
        self.assertEqual(store.member(self.team, self.root)["state"], "idle")

    def test_stop_payload_is_authoritative_and_background_work_stays_waiting(self):
        self.hook("UserPromptSubmit")
        self.hook(
            "Stop",
            last_assistant_message="Waiting for the worker",
            background_tasks=[
                {
                    "id": "t1",
                    "type": "subagent",
                    "status": "running",
                    "command": "do not log",
                }
            ],
        )
        self.assertEqual(store.member(self.team, self.root)["state"], "waiting")
        self.assertNotIn("do not log", store.snapshot(self.team)["events"][-1]["text"])
        self.hook("TeammateIdle", teammate_name="unknown-id")
        self.assertEqual(store.member(self.team, self.root)["state"], "waiting")
        self.hook(
            "SubagentStop",
            agent_id="agent-a7",
            agent_transcript_path="child.jsonl",
            last_assistant_message="Exact final result",
        )
        child = store.member(self.team, claude.identity(self.session, "agent-a7"))
        self.assertEqual(
            (child["transcript"], child["state"]), ("child.jsonl", "reported")
        )
        self.assertEqual(
            store.snapshot(self.team)["events"][-1]["text"], "Exact final result"
        )
        self.hook("StopFailure", error="rate_limit")
        self.assertEqual(store.member(self.team, self.root)["state"], "blocked")
        self.hook("SessionEnd")
        self.assertEqual(store.member(self.team, self.root)["state"], "ended")

    def test_stop_with_only_finished_or_monitor_tasks_is_not_waiting(self):
        self.hook("UserPromptSubmit")
        self.hook(
            "Stop",
            background_tasks=[
                {"id": "s1", "type": "shell", "status": "completed"},
                {"id": "m1", "type": "monitor", "status": "running"},
            ],
        )
        self.assertEqual(store.member(self.team, self.root)["state"], "idle")

    def test_permission_and_idle_notifications_are_informational(self):
        self.hook("UserPromptSubmit")
        self.hook("Stop")
        for notification in ("permission_prompt", "idle_prompt"):
            self.hook(
                "Notification",
                notification_type=notification,
                message="May I continue?",
            )
            self.assertEqual(store.member(self.team, self.root)["state"], "idle")
        self.hook("StopFailure", error="failed")
        self.hook("Notification", notification_type="idle_prompt")
        self.assertEqual(store.member(self.team, self.root)["state"], "blocked")

    def test_late_approval_input_is_filtered_before_registration(self):
        callback = store.grokbot_callback
        for state in ("completed", "failed", "ended"):
            with self.subTest(state=state):
                self.hook("SessionStart")
                session = "terminal-" + state
                event = {
                    "session_id": session,
                    "hook_event_name": "PermissionRequest",
                    "tool_name": "Bash",
                }
                actor = claude.identity(session)
                team = "claude-" + session
                with (
                    patch.object(
                        callback, "input_request", return_value=("approval", "Bash")
                    ),
                    patch.object(
                        callback, "input_blocked", return_value=True
                    ) as blocked,
                ):
                    claude.handle_hook(event)
                    blocked.assert_called_once_with("claude", event)
                with self.assertRaises(ValueError):
                    store.member(team, actor)

    def test_session_end_finishes_only_children_of_that_native_session(self):
        self.hook("SubagentStart", agent_id="child")
        claude.handle_hook(
            {
                "session_id": "independent-background",
                "hook_event_name": "UserPromptSubmit",
            }
        )
        self.hook("SessionEnd")
        self.assertEqual(
            store.member(self.team, claude.identity(self.session, "child"))["state"],
            "ended",
        )
        self.assertEqual(
            store.member(
                "claude-independent-background",
                claude.identity("independent-background"),
            )["state"],
            "working",
        )

    def test_independent_background_inherits_provisional_parent_and_explicit_join_refines_it(
        self,
    ):
        self.hook("SessionStart")
        self.hook("SubagentStart", agent_id="actual-caller")
        with patch.dict(
            os.environ,
            {
                "REX_COORD_THREAD": self.root,
                "REX_COORD_SESSION": self.session,
                "REX_COORD_TEAM": self.team,
            },
        ):
            claude.handle_hook(
                {
                    "session_id": "background-native-id",
                    "hook_event_name": "SessionStart",
                    "model": "haiku",
                }
            )
        background = claude.identity("background-native-id")
        row = store.member(self.team, background)
        self.assertEqual((row["parent"], row["parent_source"]), (self.root, "hook"))
        claude.register(
            self.team,
            "background-native-id",
            parent_session=self.session,
            parent_agent="actual-caller",
            provisional=False,
        )
        row = store.member(self.team, background)
        self.assertEqual(
            (row["parent"], row["parent_source"]),
            (claude.identity(self.session, "actual-caller"), "explicit"),
        )
        self.assertEqual(row["role"], "coordinator")
        claude.handle_hook(
            {"session_id": "background-native-id", "hook_event_name": "Stop"}
        )
        self.assertEqual(
            store.member(self.team, background)["parent_source"], "explicit"
        )

    def test_claude_cannot_enter_codex_queue(self):
        self.hook("SessionStart")
        with patch.object(store.subprocess, "run") as execute:
            with self.assertRaisesRegex(ValueError, "Codex queue"):
                store.send(self.team, self.root, self.root, "message")
            execute.assert_not_called()

    def test_session_environment_uses_supported_file_and_not_codex_identity(self):
        path = self.path / "environment"
        with (
            patch.dict(
                os.environ, {"CLAUDE_ENV_FILE": str(path), "GROKBOT_CALLBACK": "bot"}
            ),
            patch.object(store.grokbot_callback, "notify"),
        ):
            self.hook("SessionStart")
        content = path.read_text()
        self.assertIn("export REX_COORD_PROVIDER=claude", content)
        self.assertIn("REX_COORD_THREAD", content)
        self.assertIn("export GROKBOT_PARENT_SESSION=" + self.session, content)
        self.assertNotIn("CODEX_THREAD_ID", content)
        self.hook(
            "PostToolUse",
            agent_id="worker",
            tool_name="SendMessage",
            tool_input={
                "recipient": "lead",
                "content": "do not duplicate private message",
            },
        )
        self.assertEqual(
            store.snapshot(self.team)["events"][-1]["text"],
            "Native SendMessage to lead",
        )


if __name__ == "__main__":
    unittest.main()
