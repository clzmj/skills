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
import ticket_guard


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
    def test_legacy_claude_normalize_evaluate_encode_matches_live_guard(self) -> None:
        context = PolicyContext(Profile.LEGACY_CLAUDE_MODE_2)
        events = (
            claude("Write", {"file_path": "x", "content": "private"}),
            claude("Bash", {"command": "git status --short"}),
            claude("Bash", {"command": "touch x"}),
            claude("Bash", {"command": "touch x"})
            | {"permission_mode": "bypassPermissions"},
            claude("EnterWorktree", {}),
            claude("mcp__linear__ListIssues", {}),
            claude("mcp__linear__save_issue", {"team": "PER", "title": "new"}),
            claude("mcp__linear__save_issue", {"id": "PER-59", "title": "update"}),
            claude("mcp__linear", {}),
            claude("mcp__my.server__write", {"id": "PER-59"}),
            claude("mcp__other_server__write", {"id": "PER-59"}),
        )
        for event in events:
            with self.subTest(name=event["tool_name"], args=event["tool_input"]):
                native = normalize_claude(event)
                decision = evaluate(native, context)
                live = ticket_guard.unticketed_decision(event)
                if live is None:
                    self.assertEqual(decision.kind, DecisionKind.ALLOW)
                    self.assertIsNone(encode_claude(decision.kind, decision.reason))
                else:
                    live_decision, _ = live
                    expected = (
                        "ask" if live_decision == ticket_guard.Decision.ASK else "deny"
                    )
                    encoded = encode_claude(decision.kind, decision.reason)
                    self.assertEqual(
                        encoded["hookSpecificOutput"]["permissionDecision"], expected
                    )

    def test_malformed_event_and_tool_name_are_denied_in_legacy_claude(self) -> None:
        context = PolicyContext(Profile.LEGACY_CLAUDE_MODE_2)
        for name in ("mcp__linear", "mcp__my.server__write"):
            intent = normalize_claude(claude(name, {}))
            decision = evaluate(intent, context)
            self.assertEqual(decision.kind, DecisionKind.DENY)
            self.assertEqual(
                encode_claude(decision.kind, decision.reason)["hookSpecificOutput"][
                    "permissionDecision"
                ],
                "deny",
            )
        malformed = malformed_intent("claude")
        self.assertEqual(evaluate(malformed, context).kind, DecisionKind.DENY)
        with self.assertRaises(ValueError):
            normalize_claude(
                {"hook_event_name": "Stop", "tool_name": "Bash", "tool_input": {}}
            )

    def test_readonly_shell_custom_options_and_overrides_never_allow(self) -> None:
        profiles = (Profile.STRICT_NO_TICKET, Profile.CODEX_REVIEW_CONSTRAINED)
        unsafe_args = (
            {"cmd": "git status", "shell": "/worktree/evil.sh"},
            {"cmd": "git status", "env": {"PATH": "/worktree/bin"}},
            {"cmd": "git status", "unknown_future_option": True},
            {"cmd": "git status", "shell": "/bin/sh", "args": ["-c", "git status"]},
            {"cmd": "git status", "env": {"PATH": "/usr/bin"}},
            {"cmd": "git status", "path": "/worktree/bin/git"},
        )
        for profile in profiles:
            for args in unsafe_args:
                with self.subTest(profile=profile, args=args):
                    intent = normalize_codex(codex("exec_command", args))
                    self.assertNotEqual(
                        evaluate(intent, PolicyContext(profile)).kind,
                        DecisionKind.ALLOW,
                    )

    def test_claude_bash_metadata_is_ignored_but_unknown_fields_remain_closed(
        self,
    ) -> None:
        metadata_shapes = (
            {"description": "Check the worktree status"},
            {"timeout": 120000},
            {"run_in_background": False},
            {"run_in_background": True},
            {
                "description": "Check the worktree status",
                "timeout": 120000,
                "run_in_background": False,
            },
        )
        for profile in (Profile.STRICT_NO_TICKET, Profile.CODEX_REVIEW_CONSTRAINED):
            for metadata in metadata_shapes:
                safe = normalize_claude(
                    claude("Bash", {"command": "git status", **metadata})
                )
                with self.subTest(profile=profile, metadata=metadata):
                    self.assertEqual(
                        evaluate(safe, PolicyContext(profile)).kind, DecisionKind.ALLOW
                    )
            for metadata in metadata_shapes:
                for extra in (
                    {"shell": "/bin/sh"},
                    {"args": ["-c", "git status"]},
                    {"env": {"PATH": "/tmp/bin"}},
                    {"future_option": True},
                ):
                    with self.subTest(profile=profile, metadata=metadata, extra=extra):
                        unsafe = normalize_claude(
                            claude(
                                "Bash", {"command": "git status", **metadata, **extra}
                            )
                        )
                        self.assertNotEqual(
                            evaluate(unsafe, PolicyContext(profile)).kind,
                            DecisionKind.ALLOW,
                        )

    def test_provider_name_and_profile_types_are_shared(self) -> None:
        from guard_profiles import Profile as AdmissionProfile, Provider
        from guard_policy import Profile as SharedProfile

        self.assertIs(AdmissionProfile, SharedProfile)
        self.assertEqual(Provider.CLAUDE.value, "claude")
        self.assertEqual(Provider.parse("claude-code"), Provider.CLAUDE)
        for previous_cli_value, expected in (
            ("claude-compatibility", SharedProfile.LEGACY),
            ("strict-mode2", SharedProfile.MODE2),
            ("review-no-command", SharedProfile.REVIEW),
            ("review-constrained-command", SharedProfile.CONSTRAINED_REVIEW),
        ):
            self.assertEqual(AdmissionProfile.parse(previous_cli_value), expected)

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
        self.assertNotEqual(invalid.tool_name, "mcp__linear")
        self.assertEqual(
            evaluate(invalid, PolicyContext(profile=Profile.STRICT_NO_TICKET)).kind,
            DecisionKind.DENY,
        )

    def test_fake_linear_server_and_method_are_not_rewritten(self) -> None:
        intent = normalize_codex(codex("mcp__linear_clone__ListIssues", {}))
        self.assertEqual(intent.tool_name, "mcp__linear_clone__ListIssues")
        for profile in (Profile.LEGACY_CLAUDE_MODE_2, Profile.STRICT_NO_TICKET):
            decision = evaluate(intent, PolicyContext(profile=profile))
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
