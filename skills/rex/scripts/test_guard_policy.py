#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Stable acceptance cases for provider-neutral tool policy."""

import unittest

from guard_policy import (
    DecisionKind,
    PolicyContext,
    Profile,
    RemoteGrant,
    ToolIntent,
    evaluate,
)


class GuardPolicyTests(unittest.TestCase):
    def strict(self, grants=(), profile=Profile.STRICT_NO_TICKET, **kwargs):
        return PolicyContext(
            profile,
            ticket_id=kwargs.pop("ticket_id", "PER-60"),
            remote_grants=tuple(grants),
            **kwargs,
        )

    def decision(self, intent, context):
        return evaluate(intent, context).kind

    def test_m2_01_file_writes_denied(self):
        for name in ("Write", "Edit", "NotebookEdit", "apply_patch"):
            with self.subTest(name=name):
                self.assertEqual(
                    self.decision(ToolIntent(name, {}), self.strict()),
                    DecisionKind.DENY,
                )

    def test_m2_02_known_read_shell_allowed_and_unsafe_forms_denied(self):
        context = self.strict()
        self.assertEqual(
            self.decision(
                ToolIntent("Bash", {"command": "git status --short"}), context
            ),
            DecisionKind.ALLOW,
        )
        for command in (
            "git status && touch x",
            "echo $(cat secret)",
            "git push",
            "true > output",
        ):
            with self.subTest(command=command):
                self.assertEqual(
                    self.decision(ToolIntent("Bash", {"command": command}), context),
                    DecisionKind.PENDING,
                )

    def test_m2_03_strict_ask_is_denied(self):
        self.assertEqual(
            self.decision(ToolIntent("Bash", {"command": "touch x"}), self.strict()),
            DecisionKind.PENDING,
        )

    def test_m2_04_bypass_permission_does_not_allow_shell(self):
        self.assertEqual(
            self.decision(
                ToolIntent("Bash", {"command": "touch x"}, "bypassPermissions"),
                self.strict(),
            ),
            DecisionKind.PENDING,
        )
        self.assertEqual(
            self.decision(
                ToolIntent("Bash", {"command": "git status"}, "bypassPermissions"),
                self.strict(),
            ),
            DecisionKind.PENDING,
        )
        self.assertEqual(
            self.decision(
                ToolIntent(
                    "Bash",
                    {
                        "command": "git status",
                        "sandbox_permissions": "require_escalated",
                    },
                ),
                self.strict(),
            ),
            DecisionKind.PENDING,
        )

    def test_m2_05_unknown_and_child_tools_denied(self):
        context = self.strict()
        for name in ("UnknownTool", "EnterWorktree", "RemoteTrigger", "spawn_agent"):
            with self.subTest(name=name):
                self.assertEqual(
                    self.decision(ToolIntent(name, {}), context), DecisionKind.DENY
                )

    def test_m2_06_isolation_denied(self):
        self.assertEqual(
            self.decision(
                ToolIntent("Bash", {"command": "git status", "isolation": "worktree"}),
                self.strict(),
            ),
            DecisionKind.DENY,
        )

    def test_m2_07_exact_remote_grant_is_required(self):
        from guard_policy import matching_remote_grant

        name = "mcp__linear__ListIssues"
        intent = ToolIntent(name, {})
        grant = RemoteGrant(
            "PER-60", "linear", "ListIssues", "read", intent.arguments_digest
        )
        self.assertEqual(
            self.decision(intent, self.strict([grant])), DecisionKind.ALLOW
        )
        approved_once = RemoteGrant(
            "PER-60",
            "linear",
            "ListIssues",
            "read",
            intent.arguments_digest,
            approval_id="controller-approval-1",
        )
        self.assertEqual(
            matching_remote_grant(intent, self.strict([approved_once])), approved_once
        )
        wrong_ticket = RemoteGrant(
            "PER-59", "linear", "ListIssues", "read", intent.arguments_digest
        )
        self.assertEqual(
            self.decision(intent, self.strict([wrong_ticket])), DecisionKind.DENY
        )
        wrong_server = RemoteGrant(
            "PER-60", "claude_ai_Linear", "ListIssues", "read", intent.arguments_digest
        )
        self.assertEqual(
            self.decision(intent, self.strict([wrong_server])), DecisionKind.DENY
        )

    def test_m2_08_save_issue_is_create_only_and_unknown_remote_denied(self):
        from guard_policy import matching_remote_grant

        name = "mcp__linear__save_issue"
        create = ToolIntent(name, {"team": "PER", "title": "Task"})
        update = ToolIntent(name, {"team": "PER", "title": "Task", "id": "PER-1"})
        grants = (
            RemoteGrant(
                "PER-60",
                "linear",
                "save_issue",
                "create_issue",
                create.arguments_digest,
            ),
        )
        context = self.strict(grants)
        self.assertEqual(self.decision(create, context), DecisionKind.ALLOW)
        self.assertEqual(self.decision(update, context), DecisionKind.DENY)
        update_grant = RemoteGrant(
            "PER-60", "linear", "save_issue", "update_issue", update.arguments_digest
        )
        self.assertEqual(
            self.decision(update, self.strict([update_grant])), DecisionKind.DENY
        )
        shadow_read_grant = RemoteGrant(
            "PER-60", "linear", "save_issue", "read", create.arguments_digest
        )
        self.assertEqual(
            self.decision(create, self.strict([shadow_read_grant, grants[0]])),
            DecisionKind.ALLOW,
        )
        self.assertEqual(
            matching_remote_grant(create, self.strict([shadow_read_grant, grants[0]])),
            grants[0],
        )
        self.assertEqual(
            self.decision(ToolIntent("mcp__linear__CreateIssueTypo", {}), context),
            DecisionKind.DENY,
        )

    def test_ticket_scope_cannot_be_supplied_by_tool_arguments(self):
        intent = ToolIntent("mcp__linear__ListIssues", {"ticket_id": "PER-60"})
        grant = RemoteGrant(
            "PER-60", "linear", "ListIssues", "read", intent.arguments_digest
        )
        self.assertEqual(
            self.decision(intent, self.strict([grant], ticket_id="PER-59")),
            DecisionKind.DENY,
        )
        changed_payload = ToolIntent("mcp__linear__ListIssues", {"filter": "PER-59"})
        self.assertEqual(
            self.decision(changed_payload, self.strict([grant])), DecisionKind.DENY
        )

    def test_intent_arguments_are_deep_immutable_snapshots(self):
        source = {"nested": {"items": ["before"]}}
        intent = ToolIntent("Read", source)
        source["nested"]["items"].append("after")
        self.assertEqual(intent.arguments["nested"]["items"], ("before",))
        with self.assertRaises(TypeError):
            intent.arguments["new"] = "value"
        with self.assertRaises(ValueError):
            ToolIntent("Read", {"bad": float("inf")})

    def test_legacy_mode_2_retains_ask_and_bypass_behavior(self):
        context = PolicyContext(Profile.LEGACY_CLAUDE_MODE_2)
        self.assertEqual(
            self.decision(ToolIntent("Bash", {"command": "touch x"}), context),
            DecisionKind.ASK,
        )
        self.assertEqual(
            self.decision(
                ToolIntent("Bash", {"command": "touch x"}, "bypassPermissions"), context
            ),
            DecisionKind.ALLOW,
        )

    def test_tool_intent_payload_round_trips_as_plain_json(self):
        intent = ToolIntent(
            "Bash",
            {"command": "git status --short", "nested": {"items": ["a"]}},
            "default",
        )
        payload = intent.payload()
        self.assertEqual(
            payload,
            {
                "tool_name": "Bash",
                "arguments": {
                    "command": "git status --short",
                    "nested": {"items": ["a"]},
                },
                "permission_mode": "default",
            },
        )
        self.assertEqual(ToolIntent(**payload), intent)
        payload["arguments"]["nested"]["items"].append("changed")
        self.assertEqual(intent.arguments["nested"]["items"], ("a",))

    def test_readonly_and_constrained_review_are_distinct(self):
        context = self.strict(profile=Profile.CODEX_REVIEW_READ_ONLY)
        for name in ("Read", "Grep", "Glob"):
            self.assertEqual(
                self.decision(ToolIntent(name, {}), context), DecisionKind.ALLOW
            )
        remote = ToolIntent("mcp__linear__ListIssues", {})
        grant = RemoteGrant(
            "PER-60", "linear", "ListIssues", "read", remote.arguments_digest
        )
        self.assertEqual(
            self.decision(
                remote, self.strict([grant], profile=Profile.CODEX_REVIEW_READ_ONLY)
            ),
            DecisionKind.DENY,
        )
        for name in ("Bash", "Write", "MCP"):
            self.assertEqual(
                self.decision(ToolIntent(name, {}), context), DecisionKind.DENY
            )
        with_output = self.strict(
            profile=Profile.CODEX_REVIEW_READ_ONLY,
            review_output_available_to_model=True,
        )
        self.assertEqual(
            self.decision(ToolIntent("Read", {}), with_output), DecisionKind.DENY
        )
        self.assertEqual(
            self.decision(ToolIntent("Bash", {"command": "git status"}), context),
            DecisionKind.DENY,
        )
        constrained = self.strict(profile=Profile.CODEX_REVIEW_CONSTRAINED)
        self.assertEqual(
            self.decision(ToolIntent("Read", {}), constrained), DecisionKind.ALLOW
        )
        self.assertEqual(
            self.decision(ToolIntent("Bash", {"command": "git status"}), constrained),
            DecisionKind.ALLOW,
        )


if __name__ == "__main__":
    unittest.main()
