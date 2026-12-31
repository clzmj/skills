#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Stable native adapter cases for Claude and Codex guard events."""

import unittest

from guard_adapters import (
    encode_codex,
    encode_claude,
    malformed_intent,
    normalize_claude,
    normalize_codex,
)
from guard_policy import DecisionKind, PolicyContext, Profile, evaluate


def codex(tool_name: str, tool_input: object, **extra: object) -> dict[str, object]:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": tool_input,
        "permission_mode": "default",
        "session_id": "native-session-a",
        "turn_id": "turn-a",
        **extra,
    }


def claude(tool_name: str, tool_input: object) -> dict[str, object]:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool_name,
        "tool_input": tool_input,
        "permission_mode": "default",
        "session_id": "native-session-a",
    }


class NativeNormalizerTests(unittest.TestCase):
    def test_tkt_validity_is_not_inferred_from_native_session_fields(self) -> None:
        intent = normalize_codex(
            codex("Bash", {"command": "git status --short"}, task_id="PER-60")
        )
        self.assertNotIn("task_id", intent.arguments)
        self.assertEqual(intent.tool_name, "Bash")
        self.assertEqual(intent.arguments["command"], "git status --short")

    def test_shell_aliases_normalize_without_rewriting_arguments(self) -> None:
        for name in ("Bash", "Monitor", "PowerShell"):
            with self.subTest(name=name):
                intent = normalize_codex(codex(name, {"command": "git status"}))
                self.assertEqual(intent.tool_name, name)
                self.assertEqual(intent.arguments["command"], "git status")

    def test_exec_cmd_field_is_normalized_without_dropping_permissions(self) -> None:
        for name in ("exec_command", "functions.exec_command", "unified_exec"):
            with self.subTest(name=name):
                intent = normalize_codex(
                    codex(
                        name,
                        {
                            "cmd": "git status --short",
                            "sandbox_permissions": ["network"],
                        },
                    )
                )
                self.assertEqual(intent.tool_name, "Bash")
                self.assertEqual(intent.arguments["command"], "git status --short")
                self.assertEqual(intent.arguments["sandbox_permissions"], ("network",))

    def test_conflicting_exec_command_fields_refuse(self) -> None:
        with self.assertRaises(ValueError):
            normalize_codex(
                codex("exec_command", {"cmd": "git status", "command": "git push"})
            )

    def test_shell_list_arguments_remain_non_readonly(self) -> None:
        intent = normalize_codex(codex("shell", {"cmd": ["git", "status"]}))
        self.assertEqual(intent.tool_name, "shell")
        self.assertEqual(
            evaluate(intent, PolicyContext(profile=Profile.STRICT_NO_TICKET)).kind,
            DecisionKind.DENY,
        )

    def test_write_and_patch_are_kept_as_mutation_intents(self) -> None:
        for event, tool in (
            (
                normalize_claude(claude("Write", {"file_path": "x", "content": "a"})),
                "Write",
            ),
            (
                normalize_codex(codex("apply_patch", {"command": "*** Begin Patch"})),
                "apply_patch",
            ),
        ):
            with self.subTest(tool=tool):
                self.assertEqual(event.tool_name, tool)

    def test_interactive_stdin_is_not_promoted_to_a_fresh_authorization(self) -> None:
        intent = normalize_codex(
            codex("write_stdin", {"session_id": "proc-1", "chars": "git push"})
        )
        self.assertEqual(intent.tool_name, "write_stdin")
        decision = evaluate(intent, PolicyContext(profile=Profile.STRICT_NO_TICKET))
        self.assertEqual(decision.kind, DecisionKind.DENY)

    def test_mcp_names_are_exact_and_malformed_names_are_unknown(self) -> None:
        valid = normalize_codex(codex("mcp__linear__ListIssues", {"query": "PER-60"}))
        invalid = normalize_codex(codex("mcp__linear", {}))
        self.assertEqual(valid.tool_name, "mcp__linear__ListIssues")
        self.assertEqual(invalid.tool_name, "Unknown")
        self.assertEqual(
            evaluate(invalid, PolicyContext(profile=Profile.STRICT_NO_TICKET)).kind,
            DecisionKind.DENY,
        )

    def test_fake_linear_server_and_method_are_not_rewritten(self) -> None:
        intent = normalize_codex(codex("mcp__linear_clone__ListIssues", {}))
        self.assertEqual(intent.tool_name, "mcp__linear_clone__ListIssues")
        decision = evaluate(intent, PolicyContext(profile=Profile.STRICT_NO_TICKET))
        self.assertEqual(decision.kind, DecisionKind.DENY)

    def test_nested_code_mode_mcp_reaches_same_policy_without_source_parsing(
        self,
    ) -> None:
        nested = normalize_codex(
            codex("mcp__linear__CreateIssue", {"title": "example"})
        )
        self.assertEqual(
            evaluate(nested, PolicyContext(profile=Profile.STRICT_NO_TICKET)).kind,
            DecisionKind.DENY,
        )
        # Arbitrary JS execution is never parsed as an authorization language.
        code = normalize_codex(
            codex(
                "functions.exec", {"code": "await tools.mcp__linear__CreateIssue(...)"}
            )
        )
        self.assertEqual(
            evaluate(code, PolicyContext(profile=Profile.STRICT_NO_TICKET)).kind,
            DecisionKind.DENY,
        )

    def test_unknown_tools_and_missing_fields_deny(self) -> None:
        for event in (
            codex("future_tool", {}),
            {"hook_event_name": "PreToolUse", "tool_name": "Bash"},
        ):
            with self.subTest(event=event):
                if "tool_input" not in event:
                    with self.assertRaises(ValueError):
                        normalize_codex(event)
                    intent = malformed_intent("codex")
                else:
                    intent = normalize_codex(event)
                self.assertEqual(
                    evaluate(
                        intent, PolicyContext(profile=Profile.STRICT_NO_TICKET)
                    ).kind,
                    DecisionKind.DENY,
                )

    def test_non_pretool_event_and_non_object_arguments_fail_closed(self) -> None:
        with self.assertRaises(ValueError):
            normalize_codex(
                {"hook_event_name": "Stop", "tool_name": "Bash", "tool_input": {}}
            )
        with self.assertRaises(ValueError):
            normalize_claude(claude("Bash", ["git", "status"]))


class NativeResponseTests(unittest.TestCase):
    def test_codex_deny_uses_supported_hook_shape(self) -> None:
        result = encode_codex(DecisionKind.DENY, "ticket stale")
        self.assertEqual(
            result,
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "ticket stale",
                }
            },
        )

    def test_codex_ask_or_pending_becomes_deny(self) -> None:
        result = encode_codex(DecisionKind.PENDING, "pending authorization")
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_allow_never_elevates_native_permissions(self) -> None:
        self.assertIsNone(encode_codex(DecisionKind.ALLOW))
        self.assertIsNone(encode_claude(DecisionKind.ALLOW))

    def test_claude_legacy_ask_remains_native_ask(self) -> None:
        result = encode_claude("ask", "confirm command")
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "ask")


if __name__ == "__main__":
    unittest.main()
