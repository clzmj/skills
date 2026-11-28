#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import codex_sessions as cs

A = "01a1a940-6afe-72e0-9c4d-3b7d8b69ecd0"
B = "01a1a940-6afe-72e0-9c4d-3b7d8b69ecd1"
C = "01a1a940-6afe-72e0-9c4d-3b7d8b69ecd2"


class CoordinationTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.db = patch.object(cs, "DB", Path(self.folder.name) / "state.sqlite3")
        self.db.start()
        self.addCleanup(self.db.stop)
        cs.register("task", A, "main", activate=True)
        cs.register("task", B, "worker")

    def test_callback_failures_do_not_replace_hook_result_or_exception(self):
        result = {"hookSpecificOutput": {"hookEventName": "SessionStart"}}
        for failure, target in (("callback_context", cs), ("callback_members", cs)):
            with (
                self.subTest(failure=failure),
                patch.object(cs, "lifecycle_hook", return_value=result),
                patch.object(
                    target, failure, side_effect=RuntimeError("private callback detail")
                ),
            ):
                self.assertIs(cs.handle_hook({"session_id": A}), result)
            original = ValueError("original lifecycle failure")
            with (
                self.subTest(failure=failure, lifecycle="raises"),
                patch.object(cs, "lifecycle_hook", side_effect=original),
                patch.object(
                    target, failure, side_effect=RuntimeError("private callback detail")
                ),
            ):
                with self.assertRaises(ValueError) as raised:
                    cs.handle_hook({"session_id": A})
                self.assertIs(raised.exception, original)
        with (
            patch.object(cs, "lifecycle_hook", return_value=result),
            patch.object(
                cs.grokbot_callback,
                "notify",
                side_effect=RuntimeError("private callback detail"),
            ),
        ):
            self.assertIs(cs.handle_hook({"session_id": A}), result)

    def test_coordination_database_is_private(self):
        self.assertEqual(cs.DB.stat().st_mode & 0o777, 0o600)

    def test_prompt_and_followup_mark_work_without_treating_messages_as_work(self):
        cs.handle_hook({"session_id": A, "hook_event_name": "UserPromptSubmit"})
        self.assertEqual(cs.member("task", A)["state"], "working")
        for tool, expected in (
            ("send_message", "reported"),
            ("followup_task", "working"),
        ):
            cs.state("task", B, "reported")
            cs.handle_hook(
                {
                    "session_id": A,
                    "hook_event_name": "PostToolUse",
                    "tool_name": tool,
                    "tool_input": {"target": B, "message": "Continue"},
                }
            )
            self.assertEqual(cs.member("task", B)["state"], expected)

    def test_opaque_content_marker_does_not_swallow_ordinary_text(self):
        self.assertEqual(
            cs.native_content("gAAAAA is a literal prefix"),
            "gAAAAA is a literal prefix",
        )

    def test_rejects_cross_team_and_invalid_ids(self):
        with self.assertRaises(ValueError):
            cs.member("other", B)
        with self.assertRaises(ValueError):
            cs.register("task", "../../other", "invalid")

    def test_exact_uuid_takes_precedence_over_alias(self):
        cs.register("task", C, B)
        self.assertEqual(cs.member("task", B)["thread"], B)

    def test_native_hook_preserves_unknown_authorship(self):
        cs.handle_hook(
            {
                "session_id": A,
                "hook_event_name": "PostToolUse",
                "tool_name": "send_message",
                "tool_input": {"target": B, "message": "Progress"},
            }
        )
        self.assertEqual(
            cs.snapshot("task")["events"][-1]["sender"],
            "native hook (actor unavailable)",
        )

    def test_queue_is_not_acknowledgment(self):
        with (
            patch.object(cs.shutil, "which", return_value="codex"),
            patch.object(
                cs.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "queued", ""),
            ) as run,
        ):
            result = cs.send(
                "task", "main", "worker", "Check the shared interface", wake=True
            )
        self.assertEqual(result["status"], "queued")
        self.assertFalse(result["acknowledged"])
        self.assertIn("--resume", run.call_args.args[0])
        self.assertIn(B, run.call_args.args[0])
        self.assertNotIn("--remote", run.call_args.args[0])
        cs.acknowledge("task", B, result["message_id"])
        cs.acknowledge("task", B, result["message_id"])
        self.assertEqual(
            sum(e["kind"] == "ack" for e in cs.snapshot("task")["events"]), 1
        )
        with self.assertRaises(ValueError):
            cs.acknowledge("task", A, result["message_id"])

    def test_queue_uses_configured_codex_binary(self):
        with (
            patch.object(cs, "CODEX_BINARY", "custom-codex", create=True),
            patch.object(
                cs.shutil,
                "which",
                side_effect=lambda name: (
                    "/tools/custom-codex" if name == "custom-codex" else None
                ),
            ),
            patch.object(
                cs.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "queued", ""),
            ) as run,
        ):
            result = cs.send("task", A, B, "Review")
        self.assertEqual(result["status"], "queued")
        self.assertEqual(
            run.call_args.args[0][:4], ["/tools/custom-codex", "queue", "--thread", B]
        )

    def test_queue_resume_warning_is_preserved(self):
        with (
            patch.object(cs.shutil, "which", return_value="codex"),
            patch.object(
                cs.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(
                    [], 0, "", "warning: failed to resume"
                ),
            ),
        ):
            result = cs.send("task", A, B, "Report back", wake=True)
        self.assertEqual(result["status"], "queued")
        self.assertIn("failed to resume", result["notice"])

    def test_uncertain_queue_is_never_retried(self):
        with (
            patch.object(cs.shutil, "which", return_value="codex"),
            patch.object(
                cs.subprocess, "run", side_effect=subprocess.TimeoutExpired("codex", 20)
            ) as run,
            self.assertRaisesRegex(ValueError, "uncertain"),
        ):
            cs.send("task", A, B, "Review")
        self.assertEqual(run.call_count, 1)
        self.assertEqual(cs.snapshot("task")["events"][-1]["kind"], "queue_uncertain")

    def test_native_message_uses_native_transport(self):
        cs.register("task", C, "native", mode="native")
        with (
            patch.object(cs.subprocess, "run") as run,
            self.assertRaisesRegex(ValueError, "native"),
        ):
            cs.send("task", A, C, "Hello")
        run.assert_not_called()

    def test_lifecycle_names_do_not_collide_on_uuid_prefix(self):
        for child in (B, C):
            cs.handle_hook(
                {
                    "session_id": A,
                    "agent_id": child,
                    "agent_type": "worker",
                    "hook_event_name": "SubagentStart",
                }
            )
        self.assertEqual(len(cs.snapshot("task")["members"]), 3)

    def test_late_result_stays_with_its_original_assignment(self):
        cs.handle_hook(
            {
                "session_id": A,
                "agent_id": C,
                "agent_type": "worker",
                "hook_event_name": "SubagentStart",
            }
        )
        cs.register("other", A, "main", activate=True)
        cs.handle_hook(
            {
                "session_id": A,
                "agent_id": C,
                "hook_event_name": "SubagentStop",
                "last_assistant_message": "Verified",
            }
        )
        self.assertEqual(cs.member("task", C)["state"], "reported")
        self.assertFalse(cs.snapshot("other")["events"])
        with self.assertRaises(ValueError):
            cs.member("other", C)

    def test_explicit_join_refines_hook_parent_and_late_result_recipient(self):
        cs.register("task", B, "coordinator", parent=A, role="coordinator")
        cs.handle_hook(
            {"session_id": A, "agent_id": C, "hook_event_name": "SubagentStart"}
        )
        cs.register("task", C, "implementation", parent=B, rename=True)
        self.assertEqual(cs.member("task", C)["parent"], B)
        with cs.database() as db:
            self.assertEqual(
                tuple(
                    db.execute(
                        "SELECT parent,team FROM delegations WHERE child=?", (C,)
                    ).fetchone()
                ),
                (B, "task"),
            )
        cs.register("other", A, "main", activate=True)
        cs.handle_hook(
            {
                "session_id": A,
                "agent_id": C,
                "hook_event_name": "SubagentStop",
                "last_assistant_message": "Verified",
            }
        )
        self.assertEqual(cs.snapshot("task")["events"][-1]["recipient"], B)
        self.assertEqual(cs.member("task", C)["parent"], B)
        self.assertEqual(cs.member("task", C)["parent_source"], "explicit")
        self.assertFalse(cs.snapshot("other")["events"])

    def test_opaque_native_content_is_unavailable(self):
        opaque = "gAAAAA" + "A" * 200
        cs.handle_hook(
            {
                "session_id": A,
                "hook_event_name": "PostToolUse",
                "tool_name": "send_message",
                "tool_input": {"target": B, "message": opaque},
            }
        )
        text = cs.snapshot("task")["events"][-1]["text"]
        self.assertNotIn(opaque, text)
        self.assertIn("content unavailable", text)
        self.assertIn("native Codex thread", text)

    def test_refinement_cannot_change_explicit_owner_or_team(self):
        cs.register("task", B, "coordinator", parent=A)
        cs.handle_hook(
            {"session_id": A, "agent_id": C, "hook_event_name": "SubagentStart"}
        )
        cs.register("task", C, "worker", parent=B)
        for override in (False, True):
            with (
                self.subTest(override=override),
                self.assertRaisesRegex(ValueError, "established parent"),
            ):
                cs.register("task", C, "worker", parent=A, refine_hook_parent=override)
        cs.register("other", A, "root")
        with self.assertRaisesRegex(ValueError, "another team"):
            cs.register("other", C, "worker", parent=A, refine_hook_parent=True)
        self.assertEqual(cs.delegated_team(C), "task")

    def test_refinement_rejects_cycle_and_parent_from_other_team(self):
        cs.handle_hook(
            {"session_id": A, "agent_id": C, "hook_event_name": "SubagentStart"}
        )
        cs.register("task", B, "nested", parent=C)
        with self.assertRaisesRegex(ValueError, "cycle"):
            cs.register("task", C, "worker", parent=B)
        other = "01a1a940-6afe-72e0-9c4d-3b7d8b69ecd3"
        cs.register("other", other, "root")
        with self.assertRaisesRegex(ValueError, "parent"):
            cs.register("task", C, "worker", parent=other)
        self.assertEqual(cs.member("task", C)["parent"], A)

    def test_legacy_native_edge_requires_explicit_confirmation(self):
        cs.register("task", B, "coordinator", parent=A)
        cs.handle_hook(
            {"session_id": A, "agent_id": C, "hook_event_name": "SubagentStart"}
        )
        with cs.database() as db:
            db.execute(
                "UPDATE members SET parent_source='unknown' WHERE thread=?", (C,)
            )
        with self.assertRaisesRegex(ValueError, "established parent"):
            cs.register("task", C, "worker", parent=B)
        cs.register("task", C, "worker", parent=B, refine_hook_parent=True)
        self.assertEqual(cs.member("task", C)["parent_source"], "explicit")
        with self.assertRaisesRegex(ValueError, "established parent"):
            cs.register("task", C, "worker", parent=A, refine_hook_parent=True)

    def test_legacy_confirmation_requires_native_matching_delegation(self):
        cs.register("task", B, "worker", parent=A)
        with cs.database() as db:
            db.execute(
                "UPDATE members SET parent_source='unknown' WHERE thread=?", (B,)
            )
        cs.register("task", C, "coordinator")
        with self.assertRaisesRegex(ValueError, "established parent"):
            cs.register("task", B, "worker", parent=C, refine_hook_parent=True)
        with cs.database() as db:
            db.execute("UPDATE members SET mode='native' WHERE thread=?", (B,))
        with self.assertRaisesRegex(ValueError, "established parent"):
            cs.register("task", B, "worker", parent=C, refine_hook_parent=True)
        with cs.database() as db:
            db.execute("INSERT INTO delegations VALUES (?,?,?)", (B, C, "task"))
        with self.assertRaisesRegex(ValueError, "established parent"):
            cs.register("task", B, "worker", parent=C, refine_hook_parent=True)

    def test_join_renames_without_hook_overwriting_name(self):
        cs.register("task", A, "lead", rename=True)
        cs.handle_hook({"session_id": A, "hook_event_name": "SessionStart"})
        self.assertEqual(cs.member("task", A)["name"], "lead")

    def test_root_and_nested_coordinator_metadata(self):
        self.assertEqual(cs.member("task", A)["role"], "coordinator")
        cs.register(
            "task",
            B,
            "worker",
            parent=A,
            role="worker",
            model="gpt-6-luna",
            effort="low",
        )
        cs.register(
            "task",
            C,
            "child-coordinator",
            parent=B,
            role="coordinator",
            model="gpt-6.1-sol",
            effort="medium",
        )
        self.assertEqual(cs.member("task", B)["parent"], A)
        self.assertEqual(cs.member("task", B)["model"], "gpt-6-luna")
        self.assertEqual(cs.member("task", C)["parent"], B)
        self.assertEqual(cs.member("task", C)["role"], "coordinator")
        with self.assertRaisesRegex(ValueError, "cycle"):
            cs.register("task", A, "main", parent=C)

    def test_parent_must_belong_to_the_same_team(self):
        cs.register("other", C, "other-root")
        with self.assertRaisesRegex(ValueError, "parent"):
            cs.register("task", B, "worker", parent=C)


if __name__ == "__main__":
    unittest.main()
