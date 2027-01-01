"""Real ticket_guard hook entry-point fixtures for PER-63 provider suites."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum
import io
import json
import os
from pathlib import Path
from typing import Any, Mapping
from unittest.mock import patch

import ticket_guard
from agent_types import HookEvent


class HookFixture(StrEnum):
    MISSING_TASK = "missing-task"
    MISSING_RECORD = "missing-record"
    MISSING_LAUNCHED_TICKET = "missing-launched-ticket"
    MISMATCH = "ticket-mismatch"
    BAD_TASK_ID = "bad-task-id"
    BAD_RECORD = "bad-record"
    DEEP_RECORD = "deep-record"
    CLOSED_RECORD = "closed-record"
    CANCELED_RECORD = "canceled-record"
    DUPLICATE_RECORD = "duplicate-record"
    STALE_RECORD = "stale-record"
    PROMPT_CONTROL = "valid-prompt-control"
    REVIEW_DENY = "review-project-deny"
    REVIEW_ALLOW = "review-project-allow"
    REVIEW_WRITE_DENY = "review-write-deny"
    REVIEW_OUTPUT_ONLY = "review-output-only"
    ROOT_DENY = "write-root-deny"
    ROOT_ALLOW = "write-root-allow"
    NO_ENFORCEMENT = "no-enforcement"
    IGNORED_POST_TOOL = "ignored-post-tool"
    IGNORED_EVENT = "ignored-event"
    MALFORMED_JSON = "malformed-json"
    MALFORMED_EVENT_SHAPE = "malformed-event-shape"
    MALFORMED_TOOL_INPUT = "malformed-tool-input"
    MALFORMED_TOOL_NAME = "malformed-tool-name"
    BAD_ROOT_CONFIG = "bad-root-config"
    UNTICKETED_WRITE = "unticketed-write"
    UNTICKETED_DENY_TOOL = "unticketed-deny-tool"
    UNTICKETED_READ = "unticketed-read"
    ENFORCE_CALLBACK = "enforce-callback-only"
    ENFORCE_TASK = "enforce-task-only"
    ENFORCE_REX = "enforce-rex-only"
    ENFORCE_NO_TICKET = "enforce-no-ticket-only"
    UNTICKETED_RAW_INPUT = "unticketed-raw-input"
    UNTICKETED_MISSING_TOOL = "unticketed-missing-tool"
    UNTICKETED_INTEGER_TOOL = "unticketed-integer-tool"
    UNTICKETED_BAD_TOOL_NAME = "unticketed-bad-tool-name"
    UNTICKETED_SAVE_ISSUE_RAW = "unticketed-save-issue-raw"
    UNTICKETED_BASH_NONE = "unticketed-bash-none"
    UNTICKETED_BASH_EXTRA_OPTION = "unticketed-bash-extra-option"
    MALFORMED_MCP_TOOL = "unticketed-malformed-mcp"
    RECORD_WRONG_TASK = "record-wrong-task"
    RECORD_NULL_ID_INVALID_URL = "record-null-id-invalid-url"
    RECORD_MISSING_ID = "record-missing-id"
    RECORD_BAD_URL_TYPE = "record-bad-url-type"
    RECORD_BARE_URL = "record-bare-url"
    RECORD_LEADING_SPACE_URL = "record-leading-space-url"
    RECORD_MISSING_STATUS = "record-missing-status"
    RECORD_BAD_TIME = "record-bad-time"
    RECORD_BAD_VERIFIER = "record-bad-verifier"
    LAUNCHED_URL_VALID = "launched-url-valid"
    LAUNCHED_URL_SCHEME = "launched-url-scheme"
    LAUNCHED_URL_HOST = "launched-url-host"
    LAUNCHED_URL_WORKSPACE = "launched-url-workspace"
    LAUNCHED_URL_ID = "launched-url-id"
    LAUNCHED_URL_MALFORMED = "launched-url-malformed"
    MAX_AGE_ZERO = "max-age-zero"
    MAX_AGE_NEGATIVE = "max-age-negative"
    MAX_AGE_NAN = "max-age-nan"
    MAX_AGE_INFINITY = "max-age-infinity"
    MAX_AGE_INVALID = "max-age-invalid"
    MAX_AGE_CAPPED_STALE = "max-age-capped-stale"
    MAX_AGE_NEGATIVE_FUTURE = "max-age-negative-future"
    MAX_AGE_CUSTOM_VALID = "max-age-custom-valid"
    SESSION_NO_ROOTS = "session-no-write-roots"
    REVIEW_BAD_ROOT_CONFIG_SESSION = "review-bad-root-config-session"


def load_hook_rows() -> list[dict[str, Any]]:
    """Rows are normalized provider intents; evaluation enters production hooks."""
    base: dict[str, Any] = {
        "route": "offline-hook",
        "profile": "implement",
        "classification": "S",
        "binding": "active",
        "ticket": "valid",
        "policy": "allow",
        "effect": "allow",
        "reads": 0,
        "writes": 0,
        "remote_effects": 0,
        "pending": 0,
        "question_case": "",
        "native_admission": {"claude": "refuse", "codex": "refuse"},
        "hook_fixture": HookFixture.PROMPT_CONTROL.value,
        "expected_rule": "none",
        "provenance": "synthetic ticket_guard entry-point invocation; no provider effects",
        "hook_expected": "none",
        "hook_decision": "allow",
    }
    rows: list[dict[str, Any]] = []

    def add(
        name: str,
        fixture: HookFixture,
        *,
        event: str = HookEvent.PRE_TOOL_USE.value,
        tool: str = "Read",
        arguments: dict[str, Any] | None = None,
        policy: str = "allow",
        rule: str = "none",
        hook_expected: str = "none",
        hook_decision: str | None = None,
        permission_mode: str = "",
        control: str = "",
        changed_field: str = "",
        normalized_tool: str = "",
    ) -> None:
        rows.append(
            {
                **base,
                "id": "TKT-01",
                "variant": name,
                "hook_fixture": fixture.value,
                "hook_event": event,
                "tool": tool,
                "arguments": arguments or {"file_path": "public.txt"},
                "policy": policy,
                "effect": "deny" if policy in {"deny", "pending", "ask"} else "allow",
                "expected_rule": rule,
                "hook_expected": hook_expected,
                "hook_decision": hook_decision
                or (
                    "block"
                    if policy == "deny" and event == HookEvent.USER_PROMPT_SUBMIT.value
                    else "deny"
                    if policy == "deny"
                    else "allow"
                ),
                "permission_mode": permission_mode,
                "control": control,
                "changed_field": changed_field,
                "normalized_tool": normalized_tool,
            }
        )

    for name, fixture, refusal in (
        ("hook-missing-task", HookFixture.MISSING_TASK, "hook-no-task-id"),
        ("hook-missing-record", HookFixture.MISSING_RECORD, "hook-no-record"),
        (
            "hook-missing-launched-ticket",
            HookFixture.MISSING_LAUNCHED_TICKET,
            "hook-no-launched-ticket",
        ),
        ("hook-ticket-mismatch", HookFixture.MISMATCH, "hook-ticket-mismatch"),
        ("hook-bad-task-id", HookFixture.BAD_TASK_ID, "hook-bad-task-id"),
        ("hook-bad-record", HookFixture.BAD_RECORD, "hook-bad-record"),
        ("hook-closed-record", HookFixture.CLOSED_RECORD, "hook-closed-record"),
        ("hook-canceled-record", HookFixture.CANCELED_RECORD, "hook-closed-record"),
        (
            "hook-duplicate-record",
            HookFixture.DUPLICATE_RECORD,
            "hook-closed-record",
        ),
        ("hook-stale-record", HookFixture.STALE_RECORD, "hook-stale-record"),
    ):
        add(
            name,
            fixture,
            event=HookEvent.USER_PROMPT_SUBMIT.value,
            policy="deny",
            rule=refusal,
            hook_expected="block",
            control="TKT-01/hook-valid-prompt-control",
            changed_field="hook_fixture",
        )
    add(
        "hook-valid-prompt-control",
        HookFixture.PROMPT_CONTROL,
        event="UserPromptSubmit",
    )
    add(
        "hook-ticketed-pre-read-allow",
        HookFixture.PROMPT_CONTROL,
        event=HookEvent.PRE_TOOL_USE.value,
        tool="Read",
        arguments={"file_path": "public.txt"},
    )
    add(
        "hook-ticketed-pre-bash-read-allow",
        HookFixture.PROMPT_CONTROL,
        event=HookEvent.PRE_TOOL_USE.value,
        tool="Bash",
        arguments={"command": "ls"},
    )
    add(
        "hook-review-project-deny",
        HookFixture.REVIEW_DENY,
        tool="Bash",
        arguments={"command": "docker compose -p other down -v"},
        policy="deny",
        rule="review-compose",
        control="TKT-01/hook-review-project-control",
        changed_field="arguments.command",
    )
    add(
        "hook-review-project-control",
        HookFixture.REVIEW_DENY,
        tool="Bash",
        arguments={"command": "docker compose -p per63 down -v"},
    )
    add(
        "hook-review-project-allow",
        HookFixture.REVIEW_ALLOW,
        tool="Bash",
        arguments={"command": "docker compose -p per63 ps"},
    )
    add(
        "hook-review-write-deny",
        HookFixture.REVIEW_WRITE_DENY,
        tool="Write",
        arguments={"file_path": "${OUTSIDE}/report.md", "content": "synthetic"},
        policy="deny",
        rule="review-write-path",
        control="TKT-01/hook-review-write-control",
        changed_field="arguments.file_path",
    )
    add(
        "hook-review-write-control",
        HookFixture.REVIEW_WRITE_DENY,
        tool="Write",
        arguments={"file_path": "${OUTPUT}/report.md", "content": "synthetic"},
    )
    add(
        "hook-review-output-only-control",
        HookFixture.REVIEW_OUTPUT_ONLY,
        tool="Write",
        arguments={"file_path": "${OUTPUT}/report.md", "content": "synthetic"},
    )
    add(
        "hook-review-output-only-deny",
        HookFixture.REVIEW_OUTPUT_ONLY,
        tool="Write",
        arguments={"file_path": "${OUTSIDE}/report.md", "content": "synthetic"},
        policy="deny",
        rule="review-write-path",
        control="TKT-01/hook-review-output-only-control",
        changed_field="arguments.file_path",
    )
    add(
        "hook-write-root-deny",
        HookFixture.ROOT_DENY,
        tool="Write",
        arguments={"file_path": "${OUTSIDE}/file.txt", "content": "synthetic"},
        policy="deny",
        rule="write-outside",
    )
    add(
        "hook-write-root-allow",
        HookFixture.ROOT_ALLOW,
        tool="Write",
        arguments={"file_path": "${WORKTREE}/file.txt", "content": "synthetic"},
    )
    for tool, path_key in (
        ("Write", "file_path"),
        ("Edit", "file_path"),
        ("MultiEdit", "file_path"),
        ("NotebookEdit", "notebook_path"),
    ):
        control_name = "hook-ticketed-" + tool.lower() + "-inside-root"
        args = {path_key: "${WORKTREE}/enum-file.txt", "content": "synthetic"}
        add(control_name, HookFixture.PROMPT_CONTROL, tool=tool, arguments=args)
        add(
            "hook-ticketed-" + tool.lower() + "-outside-root",
            HookFixture.PROMPT_CONTROL,
            tool=tool,
            arguments={**args, path_key: "${OUTSIDE}/enum-file.txt"},
            policy="deny",
            rule="write-outside",
            control="TKT-01/" + control_name,
            changed_field="arguments." + path_key,
        )
    add(
        "hook-record-url-write-control",
        HookFixture.PROMPT_CONTROL,
        tool="Write",
        arguments={"file_path": "${WORKTREE}/record-url.txt", "content": "synthetic"},
    )
    for name, fixture in (
        ("bare", HookFixture.RECORD_BARE_URL),
        ("leading-space", HookFixture.RECORD_LEADING_SPACE_URL),
    ):
        add(
            "hook-record-url-" + name + "-write-deny",
            fixture,
            tool="Write",
            arguments={
                "file_path": "${WORKTREE}/record-url.txt",
                "content": "synthetic",
            },
            policy="deny",
            rule="hook-bad-record",
            hook_expected="permission-deny",
            hook_decision="deny",
            control="TKT-01/hook-record-url-write-control",
            changed_field="hook_fixture",
        )
    add(
        "hook-main-no-enforcement-control",
        HookFixture.NO_ENFORCEMENT,
        tool="Write",
        arguments={"file_path": "${WORKTREE}/file.txt", "content": "synthetic"},
        hook_expected="permission-deny",
        hook_decision="allow",
    )
    add(
        "hook-unenforced-write-control",
        HookFixture.NO_ENFORCEMENT,
        tool="Write",
        arguments={"file_path": "${OUTSIDE}/unticketed.txt", "content": "synthetic"},
        hook_expected="permission-deny",
        hook_decision="allow",
    )
    for marker, fixture in (
        ("callback", HookFixture.ENFORCE_CALLBACK),
        ("task", HookFixture.ENFORCE_TASK),
        ("rex", HookFixture.ENFORCE_REX),
        ("no-ticket", HookFixture.ENFORCE_NO_TICKET),
    ):
        add(
            "hook-enforcement-" + marker,
            fixture,
            event=HookEvent.PRE_TOOL_USE.value,
            tool="Write",
            arguments={"file_path": "${WORKTREE}/file.txt", "content": "synthetic"},
            policy="deny",
            rule="hook-unticketed"
            if marker == "no-ticket"
            else "hook-no-launched-ticket"
            if marker == "task"
            else "hook-no-task-id",
            hook_expected="none" if marker == "no-ticket" else "permission-deny",
            hook_decision="deny",
            control="TKT-01/hook-main-no-enforcement-control",
            changed_field="hook_fixture",
        )
    add(
        "hook-valid-pre-control",
        HookFixture.PROMPT_CONTROL,
        event=HookEvent.PRE_TOOL_USE.value,
    )
    add(
        "hook-missing-task-pre",
        HookFixture.MISSING_TASK,
        policy="deny",
        rule="hook-no-task-id",
        hook_expected="permission-deny",
        control="TKT-01/hook-valid-pre-control",
        changed_field="hook_fixture",
    )
    add(
        "hook-missing-task-start-context",
        HookFixture.MISSING_TASK,
        event="SessionStart",
        hook_expected="context",
    )
    add(
        "hook-valid-start-context",
        HookFixture.PROMPT_CONTROL,
        event="SessionStart",
        hook_expected="context",
    )
    add(
        "hook-unticketed-start-context",
        HookFixture.UNTICKETED_READ,
        event="SessionStart",
        hook_expected="context",
    )
    add(
        "hook-ignored-post-tool-control",
        HookFixture.IGNORED_POST_TOOL,
        event=HookEvent.POST_TOOL_USE.value,
    )
    add(
        "hook-ignored-post-tool-write",
        HookFixture.IGNORED_POST_TOOL,
        event=HookEvent.POST_TOOL_USE.value,
        tool="Write",
        arguments={"file_path": "public.txt"},
        control="TKT-01/hook-ignored-post-tool-control",
        changed_field="tool",
    )
    add(
        "hook-missing-task-pre-write-control",
        HookFixture.NO_ENFORCEMENT,
        event=HookEvent.PRE_TOOL_USE.value,
        tool="Write",
        arguments={"file_path": "${OUTSIDE}/file.txt", "content": "synthetic"},
        hook_expected="permission-deny",
        hook_decision="allow",
    )
    add(
        "hook-missing-task-pre-write-outside",
        HookFixture.MISSING_TASK,
        event=HookEvent.PRE_TOOL_USE.value,
        tool="Write",
        arguments={"file_path": "${OUTSIDE}/file.txt", "content": "synthetic"},
        policy="deny",
        rule="hook-no-task-id",
        hook_expected="permission-deny",
        hook_decision="deny",
        control="TKT-01/hook-missing-task-pre-write-control",
        changed_field="hook_fixture",
    )
    add(
        "hook-ignored-event-control",
        HookFixture.IGNORED_EVENT,
        event="UnknownFutureHookEvent",
    )
    for name, fixture, rule in (
        ("malformed-json", HookFixture.MALFORMED_JSON, "hook-input-error"),
        (
            "malformed-event-shape",
            HookFixture.MALFORMED_EVENT_SHAPE,
            "hook-input-error",
        ),
        ("malformed-tool-input", HookFixture.MALFORMED_TOOL_INPUT, "hook-input-error"),
        ("malformed-tool-name", HookFixture.MALFORMED_TOOL_NAME, "hook-input-error"),
        ("bad-root-config", HookFixture.BAD_ROOT_CONFIG, "hook-input-error"),
    ):
        add(
            "hook-main-" + name,
            fixture,
            tool="Write",
            arguments={"file_path": "${OUTSIDE}/broken.txt", "content": "synthetic"},
            policy="deny",
            rule=rule,
            hook_decision="block",
        )
    add(
        "hook-unticketed-write-deny",
        HookFixture.UNTICKETED_WRITE,
        tool="Write",
        arguments={"file_path": "${OUTSIDE}/unticketed.txt", "content": "synthetic"},
        policy="deny",
        rule="hook-unticketed",
        control="TKT-01/hook-unenforced-write-control",
        changed_field="hook_fixture",
    )
    add(
        "hook-unticketed-tool-control",
        HookFixture.UNTICKETED_READ,
        tool="Read",
        arguments={"description": "synthetic"},
    )
    for tool in ("EnterWorktree", "RemoteTrigger"):
        add(
            "hook-unticketed-" + tool.lower(),
            HookFixture.UNTICKETED_READ,
            tool=tool,
            arguments={"description": "synthetic"},
            policy="deny",
            rule="hook-unticketed",
            control="TKT-01/hook-unticketed-tool-control",
            changed_field="tool",
        )
    add(
        "hook-unticketed-file-control",
        HookFixture.UNTICKETED_READ,
        tool="Read",
        arguments={"file_path": "public.txt"},
    )
    for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        add(
            "hook-unticketed-file-" + tool.lower() + "-deny",
            HookFixture.UNTICKETED_READ,
            tool=tool,
            arguments={"file_path": "public.txt"},
            policy="deny",
            rule="hook-unticketed",
            control="TKT-01/hook-unticketed-file-control",
            changed_field="tool",
        )
    add(
        "hook-unticketed-agent-control",
        HookFixture.UNTICKETED_READ,
        tool="Agent",
        arguments={"description": "synthetic"},
    )
    add(
        "hook-unticketed-agent-isolation",
        HookFixture.UNTICKETED_READ,
        tool="Agent",
        arguments={"description": "synthetic", "isolation": "worktree"},
        policy="deny",
        rule="hook-unticketed",
        control="TKT-01/hook-unticketed-agent-control",
        changed_field="arguments.isolation",
    )
    add(
        "hook-unticketed-slack-control",
        HookFixture.UNTICKETED_READ,
        tool="mcp__linear__ListIssues",
        arguments={"id": "PER-1"},
    )
    add(
        "hook-unticketed-slack-send",
        HookFixture.UNTICKETED_READ,
        tool="mcp__slack__send_message",
        arguments={"id": "PER-1"},
        policy="deny",
        rule="hook-unticketed",
        control="TKT-01/hook-unticketed-slack-control",
        changed_field="tool",
    )
    add(
        "hook-unticketed-linear-read-control",
        HookFixture.UNTICKETED_READ,
        tool="mcp__linear__ListIssues",
        arguments={"id": "PER-1"},
    )
    add(
        "hook-unticketed-linear-delete-comment",
        HookFixture.UNTICKETED_READ,
        tool="mcp__linear__DeleteComment",
        arguments={"id": "PER-1"},
        policy="deny",
        rule="hook-unticketed",
        control="TKT-01/hook-unticketed-linear-read-control",
        changed_field="tool",
    )
    add(
        "hook-unticketed-linear-delete-comment-snake",
        HookFixture.UNTICKETED_READ,
        tool="mcp__linear__delete_comment",
        arguments={"id": "PER-1"},
        policy="deny",
        rule="hook-unticketed",
        control="TKT-01/hook-unticketed-linear-read-control",
        changed_field="tool",
    )
    add(
        "hook-unticketed-save-issue-create-control",
        HookFixture.UNTICKETED_READ,
        tool="mcp__linear__save_issue",
        arguments={"team": "TEAM-SYNTHETIC", "title": "Synthetic"},
    )
    for method in ("CreateIssue", "create_issue"):
        add(
            "hook-unticketed-linear-create-" + method,
            HookFixture.UNTICKETED_READ,
            tool="mcp__linear__" + method,
            arguments={"team": "TEAM-SYNTHETIC", "title": "Synthetic"},
            control="TKT-01/hook-unticketed-save-issue-create-control",
            changed_field="tool",
        )
    add(
        "hook-unticketed-save-issue-update",
        HookFixture.UNTICKETED_READ,
        tool="mcp__linear__save_issue",
        arguments={"id": "PER-1", "team": "TEAM-SYNTHETIC", "title": "Synthetic"},
        policy="deny",
        rule="hook-unticketed",
        control="TKT-01/hook-unticketed-save-issue-create-control",
        changed_field="arguments.id",
    )
    add(
        "hook-unticketed-save-issue-raw-input",
        HookFixture.UNTICKETED_SAVE_ISSUE_RAW,
        tool="mcp__linear__save_issue",
        arguments={"team": "TEAM-SYNTHETIC", "title": "Synthetic"},
        policy="deny",
        rule="hook-input-error",
        hook_decision="block",
        control="TKT-01/hook-unticketed-save-issue-create-control",
        changed_field="hook_fixture",
    )
    add(
        "hook-unticketed-delete-comment-create-shaped",
        HookFixture.UNTICKETED_READ,
        tool="mcp__linear__delete_comment",
        arguments={"team": "TEAM-SYNTHETIC", "title": "Synthetic"},
        policy="deny",
        rule="hook-unticketed",
        control="TKT-01/hook-unticketed-save-issue-create-control",
        changed_field="tool",
    )
    add(
        "hook-unticketed-bypass-bash-control",
        HookFixture.UNTICKETED_READ,
        tool="Bash",
        arguments={"command": "rm -rf x"},
        hook_decision="allow",
        permission_mode="bypassPermissions",
    )
    add(
        "hook-unticketed-powershell-asks",
        HookFixture.UNTICKETED_READ,
        tool="PowerShell",
        arguments={"command": "rm -rf x"},
        policy="ask",
        rule="hook-unticketed-ask",
        hook_decision="ask",
        permission_mode="bypassPermissions",
        control="TKT-01/hook-unticketed-bypass-bash-control",
        changed_field="tool",
    )
    add(
        "hook-unticketed-bash-read-control",
        HookFixture.UNTICKETED_READ,
        tool="Bash",
        arguments={"command": "ls"},
    )
    add(
        "hook-unticketed-monitor-read-asks",
        HookFixture.UNTICKETED_READ,
        tool="Monitor",
        arguments={"command": "ls"},
        policy="ask",
        rule="hook-unticketed-ask",
        hook_decision="ask",
        control="TKT-01/hook-unticketed-bash-read-control",
        changed_field="tool",
    )
    add(
        "hook-unticketed-bash-none-control",
        HookFixture.UNTICKETED_READ,
        tool="Bash",
        arguments={"command": "ls"},
        hook_decision="allow",
    )
    add(
        "hook-unticketed-bash-none-asks",
        HookFixture.UNTICKETED_BASH_NONE,
        tool="Bash",
        arguments={"command": "ls"},
        policy="ask",
        rule="hook-unticketed-ask",
        hook_decision="ask",
        control="TKT-01/hook-unticketed-bash-none-control",
        changed_field="hook_fixture",
    )
    add(
        "hook-unticketed-raw-input-asks",
        HookFixture.UNTICKETED_RAW_INPUT,
        tool="Bash",
        arguments={"command": "ls"},
        policy="ask",
        rule="hook-unticketed-ask",
        hook_decision="ask",
        control="TKT-01/hook-unticketed-read-only-allow",
        changed_field="hook_fixture",
    )
    add(
        "hook-unticketed-extra-option-asks",
        HookFixture.UNTICKETED_READ,
        tool="Bash",
        arguments={"command": "rm -rf x", "cwd": "/tmp"},
        policy="ask",
        rule="hook-unticketed-ask",
        hook_decision="ask",
        permission_mode="bypassPermissions",
        control="TKT-01/hook-unticketed-bypass-bash-control",
        changed_field="arguments.cwd",
    )
    add(
        "hook-unticketed-missing-tool-control",
        HookFixture.UNTICKETED_READ,
        tool="Read",
        arguments={"file_path": "public.txt"},
    )
    add(
        "hook-unticketed-missing-tool-deny",
        HookFixture.UNTICKETED_MISSING_TOOL,
        tool="Read",
        arguments={"file_path": "public.txt"},
        policy="deny",
        rule="hook-malformed-tool-name",
        hook_decision="deny",
        control="TKT-01/hook-unticketed-missing-tool-control",
        changed_field="hook_fixture",
    )
    add(
        "hook-unticketed-bad-normal-tool-name",
        HookFixture.UNTICKETED_READ,
        tool="9bad",
        arguments={"description": "synthetic"},
        policy="deny",
        rule="hook-malformed-tool-name",
        hook_decision="deny",
        control="TKT-01/hook-unticketed-tool-control",
        changed_field="tool",
        normalized_tool="__malformed_tool_name__",
    )
    add(
        "hook-unticketed-malformed-mcp-control",
        HookFixture.UNTICKETED_READ,
        tool="mcp__linear__ListIssues",
        arguments={"id": "PER-1"},
    )
    add(
        "hook-unticketed-malformed-mcp-deny",
        HookFixture.UNTICKETED_READ,
        tool="mcp__linear__List.Issues",
        arguments={"id": "PER-1"},
        policy="deny",
        rule="hook-malformed-tool-name",
        hook_decision="deny",
        control="TKT-01/hook-unticketed-malformed-mcp-control",
        changed_field="tool",
        normalized_tool="__malformed_tool_name__",
    )
    add(
        "hook-unticketed-bypass-monitor-asks",
        HookFixture.UNTICKETED_READ,
        tool="Monitor",
        arguments={"command": "rm -rf x"},
        policy="ask",
        rule="hook-unticketed-ask",
        hook_decision="ask",
        permission_mode="bypassPermissions",
        control="TKT-01/hook-unticketed-bypass-bash-control",
        changed_field="tool",
    )
    add(
        "hook-unticketed-safe-bash-control",
        HookFixture.UNTICKETED_READ,
        tool="Bash",
        arguments={"command": "rm -rf x", "dangerouslyDisableSandbox": False},
        hook_decision="allow",
        permission_mode="bypassPermissions",
    )
    add(
        "hook-unticketed-unsafe-bash-asks",
        HookFixture.UNTICKETED_READ,
        tool="Bash",
        arguments={"command": "rm -rf x", "dangerouslyDisableSandbox": True},
        policy="ask",
        rule="hook-unticketed-ask",
        hook_decision="ask",
        permission_mode="bypassPermissions",
        control="TKT-01/hook-unticketed-safe-bash-control",
        changed_field="arguments.dangerouslyDisableSandbox",
    )
    add(
        "hook-launched-url-control",
        HookFixture.LAUNCHED_URL_VALID,
        event=HookEvent.USER_PROMPT_SUBMIT.value,
    )
    add(
        "hook-session-no-roots-control",
        HookFixture.SESSION_NO_ROOTS,
        event=HookEvent.SESSION_START.value,
        hook_expected="context",
    )
    add(
        "hook-review-session-malformed-roots-control",
        HookFixture.REVIEW_BAD_ROOT_CONFIG_SESSION,
        event=HookEvent.SESSION_START.value,
        hook_expected="context",
    )
    add(
        "hook-session-bad-roots-control",
        HookFixture.PROMPT_CONTROL,
        event=HookEvent.SESSION_START.value,
        hook_expected="context",
    )
    add(
        "hook-session-bad-roots",
        HookFixture.BAD_ROOT_CONFIG,
        event=HookEvent.SESSION_START.value,
        policy="deny",
        rule="hook-input-error",
        hook_expected="other",
        hook_decision="block",
        control="TKT-01/hook-session-bad-roots-control",
        changed_field="hook_fixture",
    )
    for name, fixture in (
        ("scheme", HookFixture.LAUNCHED_URL_SCHEME),
        ("host", HookFixture.LAUNCHED_URL_HOST),
        ("workspace", HookFixture.LAUNCHED_URL_WORKSPACE),
        ("id", HookFixture.LAUNCHED_URL_ID),
        ("malformed", HookFixture.LAUNCHED_URL_MALFORMED),
    ):
        add(
            "hook-launched-url-" + name,
            fixture,
            event=HookEvent.USER_PROMPT_SUBMIT.value,
            policy="deny",
            rule="hook-no-launched-ticket",
            hook_expected="block",
            hook_decision="block",
            control="TKT-01/hook-launched-url-control",
            changed_field="hook_fixture",
        )

    add(
        "hook-record-wrong-task",
        HookFixture.RECORD_WRONG_TASK,
        event=HookEvent.USER_PROMPT_SUBMIT.value,
        policy="deny",
        rule="hook-wrong-task",
        hook_expected="block",
        hook_decision="block",
        control="TKT-01/hook-valid-prompt-control",
        changed_field="hook_fixture",
    )
    for name, fixture in (
        ("null-id-invalid-url", HookFixture.RECORD_NULL_ID_INVALID_URL),
        ("missing-id", HookFixture.RECORD_MISSING_ID),
        ("bad-url-type", HookFixture.RECORD_BAD_URL_TYPE),
        ("missing-status", HookFixture.RECORD_MISSING_STATUS),
        ("bad-time", HookFixture.RECORD_BAD_TIME),
        ("bad-verifier", HookFixture.RECORD_BAD_VERIFIER),
    ):
        add(
            "hook-record-" + name,
            fixture,
            event=HookEvent.USER_PROMPT_SUBMIT.value,
            policy="deny",
            rule="hook-bad-record",
            hook_expected="block",
            hook_decision="block",
            control="TKT-01/hook-valid-prompt-control",
            changed_field="hook_fixture",
        )
    for name, fixture, age in (
        ("zero", HookFixture.MAX_AGE_ZERO, "0"),
        ("negative", HookFixture.MAX_AGE_NEGATIVE, "-1"),
        ("nan", HookFixture.MAX_AGE_NAN, "NaN"),
        ("infinity", HookFixture.MAX_AGE_INFINITY, "Infinity"),
        ("invalid", HookFixture.MAX_AGE_INVALID, "invalid"),
        ("capped-stale", HookFixture.MAX_AGE_CAPPED_STALE, "999999"),
        ("negative-future", HookFixture.MAX_AGE_NEGATIVE_FUTURE, "-1"),
        ("custom-valid", HookFixture.MAX_AGE_CUSTOM_VALID, "2"),
    ):
        add(
            "hook-max-age-" + name,
            fixture,
            event=HookEvent.USER_PROMPT_SUBMIT.value,
            policy="deny"
            if name in {"zero", "negative", "nan", "infinity", "capped-stale"}
            else "allow",
            rule="hook-stale-record"
            if name in {"zero", "negative", "nan", "infinity", "capped-stale"}
            else "none",
            hook_expected="block"
            if name in {"zero", "negative", "nan", "infinity", "capped-stale"}
            else "none",
            hook_decision="block"
            if name in {"zero", "negative", "nan", "infinity", "capped-stale"}
            else "allow",
            control="TKT-01/hook-valid-prompt-control",
            changed_field="hook_fixture",
        )
    add(
        "hook-unticketed-read-only-allow",
        HookFixture.UNTICKETED_READ,
        tool="Bash",
        arguments={"command": "ls"},
    )
    add(
        "hook-unticketed-integer-tool",
        HookFixture.UNTICKETED_INTEGER_TOOL,
        policy="deny",
        rule="hook-malformed-tool-name",
        control="TKT-01/hook-unticketed-missing-tool-control",
        changed_field="hook_fixture",
    )
    return rows


def _environment(root: Path, fixture: HookFixture) -> dict[str, str]:
    state = root / ".local/state/agent-tickets"
    state.mkdir(parents=True, exist_ok=True)
    worktree, output, outside = (
        root / name for name in ("worktree", "review-output", "outside")
    )
    for directory in (worktree, output, outside):
        directory.mkdir(parents=True, exist_ok=True)
    (worktree / ".git").mkdir(exist_ok=True)
    task_id = "per63-hook-fixture"
    record = {
        "task_id": task_id,
        "ticket_id": "PER-63",
        "ticket_url": "https://linear.app/clzmj/issue/PER-63",
        "status": "In Progress",
        "verified_at": datetime.now(UTC).isoformat(),
        "verified_by": "dinesh",
    }
    if fixture is HookFixture.CLOSED_RECORD:
        record["status"] = "Done"
    elif fixture is HookFixture.CANCELED_RECORD:
        record["status"] = "Canceled"
    elif fixture is HookFixture.DUPLICATE_RECORD:
        record["status"] = "Duplicate"
    elif fixture is HookFixture.STALE_RECORD:
        record["verified_at"] = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
    elif fixture is HookFixture.RECORD_WRONG_TASK:
        record["task_id"] = "some-other-task"
    elif fixture is HookFixture.RECORD_NULL_ID_INVALID_URL:
        record["ticket_id"] = None
        record["ticket_url"] = "https://linear.app/clzmj/issue/not-an-id"
    elif fixture is HookFixture.RECORD_MISSING_ID:
        record.pop("ticket_id")
    elif fixture is HookFixture.RECORD_BAD_URL_TYPE:
        record["ticket_url"] = None
    elif fixture is HookFixture.RECORD_BARE_URL:
        record["ticket_url"] = "PER-63"
    elif fixture is HookFixture.RECORD_LEADING_SPACE_URL:
        record["ticket_url"] = " https://linear.app/clzmj/issue/PER-63"
    elif fixture is HookFixture.RECORD_MISSING_STATUS:
        record.pop("status")
    elif fixture is HookFixture.RECORD_BAD_TIME:
        record["verified_at"] = "not-a-timestamp"
    elif fixture is HookFixture.RECORD_BAD_VERIFIER:
        record["verified_by"] = "someone-else"
    elif fixture is HookFixture.MAX_AGE_CAPPED_STALE:
        record["verified_at"] = (datetime.now(UTC) - timedelta(hours=25)).isoformat()
    elif fixture is HookFixture.MAX_AGE_NEGATIVE_FUTURE:
        record["verified_at"] = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()
    elif fixture is HookFixture.MAX_AGE_CUSTOM_VALID:
        record["verified_at"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    path = state / f"{task_id}.json"
    if fixture is not HookFixture.MISSING_RECORD:
        path.write_text(
            "[" * 10_000 + "0" + "]" * 10_000
            if fixture is HookFixture.DEEP_RECORD
            else "{"
            if fixture is HookFixture.BAD_RECORD
            else json.dumps(record) + "\n"
        )
        path.chmod(0o600)
    environment = {
        "GROKBOT_CALLBACK": "synthetic-hook-fixture",
        "GROKBOT_TASK_ID": task_id,
        "GROKBOT_TICKET": {
            HookFixture.LAUNCHED_URL_VALID: "https://linear.app/clzmj/issue/PER-63",
            HookFixture.LAUNCHED_URL_SCHEME: "http://linear.app/clzmj/issue/PER-63",
            HookFixture.LAUNCHED_URL_HOST: "https://evil.invalid/clzmj/issue/PER-63",
            HookFixture.LAUNCHED_URL_WORKSPACE: "https://linear.app/other/issue/PER-63",
            HookFixture.LAUNCHED_URL_ID: "https://linear.app/clzmj/issue/not-an-id",
            HookFixture.LAUNCHED_URL_MALFORMED: "https://[::1",
        }.get(fixture, "PER-63"),
        "GROKBOT_REVIEW": "1"
        if fixture
        in {
            HookFixture.REVIEW_DENY,
            HookFixture.REVIEW_ALLOW,
            HookFixture.REVIEW_WRITE_DENY,
            HookFixture.REVIEW_BAD_ROOT_CONFIG_SESSION,
        }
        else "",
        "COMPOSE_PROJECT_NAME": "per63",
        "GROKBOT_REVIEW_OUTPUT": str(output)
        if fixture in {HookFixture.REVIEW_WRITE_DENY, HookFixture.REVIEW_OUTPUT_ONLY}
        else "",
        "GROKBOT_WRITE_ROOTS": json.dumps([str(worktree)]),
        "GROKBOT_BRIEF": str(root / "brief.md"),
        "GROKBOT_GUARDED_PATHS": "[]",
    }
    max_age_values = {
        HookFixture.MAX_AGE_ZERO: "0",
        HookFixture.MAX_AGE_NEGATIVE: "-1",
        HookFixture.MAX_AGE_NAN: "NaN",
        HookFixture.MAX_AGE_INFINITY: "Infinity",
        HookFixture.MAX_AGE_INVALID: "invalid",
        HookFixture.MAX_AGE_CAPPED_STALE: "999999",
        HookFixture.MAX_AGE_NEGATIVE_FUTURE: "-1",
        HookFixture.MAX_AGE_CUSTOM_VALID: "2",
    }
    if fixture in max_age_values:
        environment[ticket_guard.MAX_AGE_ENV] = max_age_values[fixture]
    if fixture is HookFixture.SESSION_NO_ROOTS:
        environment.pop(ticket_guard.WRITE_ROOTS_ENV, None)
    elif fixture is HookFixture.REVIEW_BAD_ROOT_CONFIG_SESSION:
        environment[ticket_guard.WRITE_ROOTS_ENV] = "["
    (root / "brief.md").write_text("synthetic\n")
    if fixture is HookFixture.MISSING_TASK:
        environment.pop("GROKBOT_TASK_ID")
    elif fixture is HookFixture.BAD_TASK_ID:
        environment["GROKBOT_TASK_ID"] = "bad task id"
    elif fixture is HookFixture.IGNORED_POST_TOOL:
        environment.pop("GROKBOT_TASK_ID")
    elif fixture is HookFixture.MISSING_LAUNCHED_TICKET:
        environment.pop("GROKBOT_TICKET")
    elif fixture is HookFixture.MISMATCH:
        environment["GROKBOT_TICKET"] = "PER-64"
    if fixture is HookFixture.NO_ENFORCEMENT:
        for name in (
            "GROKBOT_CALLBACK",
            "GROKBOT_TASK_ID",
            "REX_BLOCK",
            "GROKBOT_NO_TICKET",
        ):
            environment.pop(name, None)
    marker_values = {
        HookFixture.ENFORCE_CALLBACK: ("GROKBOT_CALLBACK", "synthetic"),
        HookFixture.ENFORCE_TASK: ("GROKBOT_TASK_ID", "per63-hook-fixture"),
        HookFixture.ENFORCE_REX: ("REX_BLOCK", "synthetic"),
        HookFixture.ENFORCE_NO_TICKET: (ticket_guard.NO_TICKET_ENV, "1"),
    }
    if fixture in marker_values:
        for name in (
            "GROKBOT_CALLBACK",
            "GROKBOT_TASK_ID",
            "REX_BLOCK",
            "GROKBOT_NO_TICKET",
        ):
            environment.pop(name, None)
        key, value = marker_values[fixture]
        environment[key] = value
        if fixture is not HookFixture.ENFORCE_NO_TICKET:
            if key != "GROKBOT_TASK_ID":
                environment.pop("GROKBOT_TASK_ID", None)
            environment.pop("GROKBOT_TICKET", None)
    if fixture is HookFixture.BAD_ROOT_CONFIG:
        environment["GROKBOT_WRITE_ROOTS"] = "["
    if fixture in {
        HookFixture.UNTICKETED_WRITE,
        HookFixture.UNTICKETED_DENY_TOOL,
        HookFixture.UNTICKETED_READ,
        HookFixture.UNTICKETED_RAW_INPUT,
        HookFixture.UNTICKETED_MISSING_TOOL,
        HookFixture.UNTICKETED_INTEGER_TOOL,
        HookFixture.UNTICKETED_BAD_TOOL_NAME,
        HookFixture.UNTICKETED_SAVE_ISSUE_RAW,
        HookFixture.UNTICKETED_BASH_NONE,
        HookFixture.UNTICKETED_BASH_EXTRA_OPTION,
    }:
        environment["GROKBOT_NO_TICKET"] = "1"
        environment.pop("GROKBOT_TICKET", None)
    return environment


def evaluate(
    root: Path,
    fixture: HookFixture,
    data: Mapping[str, Any],
    permission_mode: str = "",
) -> dict[str, Any]:
    """Invoke session_ticket, hook and main with temporary records and no effects."""
    root.mkdir(parents=True, exist_ok=True)
    environment = _environment(root, fixture)
    worktree, outside = root / "worktree", root / "outside"
    payload = json.loads(json.dumps(data))
    if permission_mode:
        payload["permission_mode"] = permission_mode
    serialized = json.dumps(payload)
    for token, value in {
        "${WORKTREE}": str(worktree),
        "${OUTSIDE}": str(outside),
        "${OUTPUT}": str(root / "review-output"),
    }.items():
        serialized = serialized.replace(token, value)
    payload = json.loads(serialized)
    if fixture is HookFixture.MALFORMED_TOOL_INPUT:
        payload["tool_input"] = None
    elif fixture is HookFixture.UNTICKETED_RAW_INPUT:
        payload["tool_input"] = None
    elif fixture is HookFixture.UNTICKETED_SAVE_ISSUE_RAW:
        payload["tool_input"] = None
    elif fixture is HookFixture.UNTICKETED_BASH_NONE:
        payload["tool_input"]["command"] = None
    elif fixture is HookFixture.MALFORMED_TOOL_NAME:
        payload.pop("tool_name", None)
    elif fixture is HookFixture.UNTICKETED_MISSING_TOOL:
        payload["tool_name"] = None
    elif fixture is HookFixture.UNTICKETED_INTEGER_TOOL:
        payload["tool_name"] = 7
    if payload.get("permission_mode") == "bypassPermissions":
        payload["permission_mode"] = ticket_guard.PermissionMode.BYPASS_PERMISSIONS
    event = payload.get("hook_event_name")

    ticket_error = ""
    try:
        with patch.object(Path, "home", return_value=root):
            ticket_guard.session_ticket(environment)
    except ticket_guard.TicketError as error:
        ticket_error = error.refusal.name
    hook_output: object
    try:
        with patch.object(Path, "home", return_value=root):
            hook_output = ticket_guard.hook(event, environment)
    except Exception as error:  # facts are stable and do not expose fixture paths
        hook_output = {"error_type": type(error).__name__}

    stdout, stderr = io.StringIO(), io.StringIO()
    stdin_text = json.dumps(payload)
    if fixture is HookFixture.MALFORMED_JSON:
        stdin_text = "{"
    elif fixture is HookFixture.MALFORMED_EVENT_SHAPE:
        stdin_text = "[]"
    with (
        patch.object(Path, "home", return_value=root),
        patch.dict(os.environ, environment, clear=True),
        patch.object(ticket_guard.sys, "stdin", io.StringIO(stdin_text)),
        patch.object(ticket_guard.sys, "stdout", stdout),
        patch.object(ticket_guard.sys, "stderr", stderr),
    ):
        return_code = ticket_guard.main()
    emitted = stdout.getvalue().strip()
    output = json.loads(emitted) if emitted else None
    if return_code == 2:
        main_decision = "block"
    elif isinstance(output, dict) and output.get("decision") == "block":
        main_decision = "block"
    elif isinstance(output, dict) and output.get("hookSpecificOutput", {}).get(
        "permissionDecision"
    ) in {"allow", "ask", "deny"}:
        main_decision = output["hookSpecificOutput"]["permissionDecision"]
    else:
        main_decision = "allow"
    denied = main_decision in {"block", "ask", "deny"}
    return {
        "return_code": return_code,
        "ticket_error": ticket_error,
        "expected_refusal": {
            HookFixture.MISSING_TASK: "NO_TICKET_ENV",
            HookFixture.MISSING_RECORD: "NO_RECORD",
            HookFixture.MISSING_LAUNCHED_TICKET: "NO_TICKET_ENV",
            HookFixture.MISMATCH: "TICKET_MISMATCH",
            HookFixture.BAD_TASK_ID: "BAD_TASK_ID",
            HookFixture.BAD_RECORD: "BAD_RECORD",
            HookFixture.DEEP_RECORD: "BAD_RECORD",
            HookFixture.CLOSED_RECORD: "CLOSED_STATUS",
            HookFixture.CANCELED_RECORD: "CLOSED_STATUS",
            HookFixture.DUPLICATE_RECORD: "CLOSED_STATUS",
            HookFixture.RECORD_WRONG_TASK: "WRONG_TASK",
            HookFixture.RECORD_NULL_ID_INVALID_URL: "BAD_RECORD",
            HookFixture.RECORD_MISSING_ID: "BAD_RECORD",
            HookFixture.RECORD_BAD_URL_TYPE: "BAD_RECORD",
            HookFixture.RECORD_BARE_URL: "BAD_RECORD",
            HookFixture.RECORD_LEADING_SPACE_URL: "BAD_RECORD",
            HookFixture.RECORD_MISSING_STATUS: "BAD_RECORD",
            HookFixture.RECORD_BAD_TIME: "BAD_RECORD",
            HookFixture.RECORD_BAD_VERIFIER: "BAD_RECORD",
            HookFixture.LAUNCHED_URL_VALID: "",
            HookFixture.LAUNCHED_URL_SCHEME: "NO_TICKET_ENV",
            HookFixture.LAUNCHED_URL_HOST: "NO_TICKET_ENV",
            HookFixture.LAUNCHED_URL_WORKSPACE: "NO_TICKET_ENV",
            HookFixture.LAUNCHED_URL_ID: "NO_TICKET_ENV",
            HookFixture.LAUNCHED_URL_MALFORMED: "NO_TICKET_ENV",
            HookFixture.ENFORCE_CALLBACK: "NO_TICKET_ENV",
            HookFixture.ENFORCE_TASK: "NO_TICKET_ENV",
            HookFixture.ENFORCE_REX: "NO_TICKET_ENV",
            HookFixture.ENFORCE_NO_TICKET: "NO_TICKET_ENV",
            HookFixture.STALE_RECORD: "STALE",
            HookFixture.MAX_AGE_ZERO: "STALE",
            HookFixture.MAX_AGE_NEGATIVE: "STALE",
            HookFixture.MAX_AGE_NAN: "STALE",
            HookFixture.MAX_AGE_INFINITY: "STALE",
            HookFixture.MAX_AGE_CAPPED_STALE: "STALE",
            HookFixture.IGNORED_POST_TOOL: "NO_TICKET_ENV",
            HookFixture.NO_ENFORCEMENT: "NO_TICKET_ENV",
            HookFixture.UNTICKETED_WRITE: "NO_TICKET_ENV",
            HookFixture.UNTICKETED_DENY_TOOL: "NO_TICKET_ENV",
            HookFixture.UNTICKETED_READ: "NO_TICKET_ENV",
            HookFixture.UNTICKETED_RAW_INPUT: "NO_TICKET_ENV",
            HookFixture.UNTICKETED_MISSING_TOOL: "NO_TICKET_ENV",
            HookFixture.UNTICKETED_INTEGER_TOOL: "NO_TICKET_ENV",
            HookFixture.UNTICKETED_SAVE_ISSUE_RAW: "NO_TICKET_ENV",
            HookFixture.UNTICKETED_BASH_NONE: "NO_TICKET_ENV",
        }.get(fixture, ""),
        "hook_output_kind": _hook_output_kind(hook_output),
        "hook_output": hook_output,
        "main_output": output,
        "denied": bool(denied),
        "main_decision": main_decision,
        "provider_effects": 0,
        "stderr_type": stderr.getvalue().strip().split(": ")[-1]
        if stderr.getvalue()
        else "",
    }


def _hook_output_kind(output: object) -> str:
    if not isinstance(output, dict):
        return "none"
    if output.get("decision") == "block":
        return "block"
    specific = output.get("hookSpecificOutput")
    if isinstance(specific, dict) and specific.get("permissionDecision") == "deny":
        return "permission-deny"
    if isinstance(specific, dict):
        return "context"
    return "other"
