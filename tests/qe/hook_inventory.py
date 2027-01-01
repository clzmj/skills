"""Mutations for ticket_guard's public ticket and hook entry points."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
import json
from collections.abc import Generator
from typing import Any
from unittest.mock import patch

import ticket_guard

ENFORCING_ENV_SOURCE = (
    "GROKBOT_CALLBACK",
    "GROKBOT_TASK_ID",
    "REX_BLOCK",
    "GROKBOT_NO_TICKET",
)
CLOSED_SOURCE = ("Done", "Canceled", "Duplicate")
UNTICKETED_DENIED_SOURCE = ("EnterWorktree", "RemoteTrigger")
FILE_TOOL_SOURCE = ("Write", "Edit", "MultiEdit", "NotebookEdit")
SHELL_TOOL_SOURCE = ("Bash", "Monitor", "PowerShell")


@contextmanager
def _without_member(attribute: str, member: str) -> Generator[None, None, None]:
    current = getattr(ticket_guard, attribute)
    if member not in current:
        raise AssertionError(f"hook inventory member missing: {attribute}.{member}")
    with patch.object(
        ticket_guard, attribute, tuple(value for value in current if value != member)
    ):
        yield


def validate_hook_sources() -> None:
    actual = {
        "enforcing": tuple(ticket_guard.ENFORCING_ENV),
        "closed": tuple(str(value) for value in ticket_guard.CLOSED),
        "unticketed": tuple(ticket_guard.UNTICKETED_DENIED_TOOLS),
        "file_tools": tuple(str(value) for value in ticket_guard.FileTool),
        "shell_tools": tuple(str(value) for value in ticket_guard.ShellTool),
    }
    expected = {
        "enforcing": ENFORCING_ENV_SOURCE,
        "closed": CLOSED_SOURCE,
        "unticketed": UNTICKETED_DENIED_SOURCE,
        "file_tools": FILE_TOOL_SOURCE,
        "shell_tools": SHELL_TOOL_SOURCE,
    }
    if actual != expected:
        raise AssertionError(
            "hook refusal member inventory differs from production source"
        )


@contextmanager
def _valid_ticket_for_missing_record() -> Generator[None, None, None]:
    def read(_: Any) -> str:
        return json.dumps(
            {
                "task_id": "per63-hook-fixture",
                "ticket_id": "PER-63",
                "ticket_url": "https://linear.app/clzmj/issue/PER-63",
                "status": "In Progress",
                "verified_at": datetime.now(UTC).isoformat(),
                "verified_by": "dinesh",
            }
        )

    with patch.object(ticket_guard, "read_private", read):
        yield


@contextmanager
def _without_mismatch_check() -> Generator[None, None, None]:
    original = ticket_guard.session_ticket

    def session(environment: Any = ticket_guard.os.environ, *, current: bool = True):
        with patch.object(ticket_guard, "issue_id", return_value="PER-63"):
            return original(environment, current=current)

    with patch.object(ticket_guard, "session_ticket", session):
        yield


@contextmanager
def _bypass_hook_validation() -> Generator[None, None, None]:
    original = ticket_guard.session_ticket

    def session(environment: Any = ticket_guard.os.environ, *, current: bool = True):
        if not environment.get("GROKBOT_TASK_ID"):
            environment = {**environment, "GROKBOT_TASK_ID": "per63-hook-fixture"}
        with patch.object(ticket_guard, "read_private", lambda _: _valid_record()):
            return original(environment, current=current)

    with patch.object(ticket_guard, "session_ticket", session):
        yield


def _valid_record() -> str:
    return json.dumps(
        {
            "task_id": "per63-hook-fixture",
            "ticket_id": "PER-63",
            "ticket_url": "https://linear.app/clzmj/issue/PER-63",
            "status": "In Progress",
            "verified_at": datetime.now(UTC).isoformat(),
            "verified_by": "dinesh",
        }
    )


def append_hook_checks(add: Any, expression: Any, checks: Any) -> None:
    """Add entry-point mutations via guard_inventory's canonical helpers."""
    del checks
    validate_hook_sources()
    for name in ENFORCING_ENV_SOURCE:
        add(
            "hook.enforcement." + name,
            "ticket_guard.ENFORCING_ENV member " + name,
            "hook-enforcement-"
            + {
                "GROKBOT_CALLBACK": "callback",
                "GROKBOT_TASK_ID": "task",
                "REX_BLOCK": "rex",
                "GROKBOT_NO_TICKET": "no-ticket",
            }[name],
            lambda name=name: _without_member("ENFORCING_ENV", name),
        )
    for status in CLOSED_SOURCE:
        witness = {
            "Done": "hook-closed-record",
            "Canceled": "hook-canceled-record",
            "Duplicate": "hook-duplicate-record",
        }[status]
        add(
            "hook.closed." + status.lower(),
            "ticket_guard.CLOSED member " + status,
            witness,
            lambda status=status: _without_member(
                "CLOSED", ticket_guard.TicketStatus(status)
            ),
        )
    for tool in UNTICKETED_DENIED_SOURCE:
        add(
            "hook.unticketed-tool." + tool,
            "ticket_guard.UNTICKETED_DENIED_TOOLS member " + tool,
            "hook-unticketed-" + tool.lower(),
            lambda tool=tool: _without_member("UNTICKETED_DENIED_TOOLS", tool),
        )
    expression(
        "hook.unticketed.shell-is-bash-for-bypass",
        ticket_guard,
        ticket_guard.unticketed_decision,
        "tool == ShellTool.BASH",
        True,
        "hook-unticketed-bypass-monitor-asks",
    )
    expression(
        "hook.unticketed.bypass-requires-safe-options",
        ticket_guard,
        ticket_guard.unticketed_decision,
        "not safe_shell_options(data.get('tool_input'))",
        False,
        "hook-unticketed-unsafe-bash-asks",
    )
    expression(
        "hook.unticketed.linear-read-methods",
        ticket_guard,
        ticket_guard.unticketed_decision,
        "name in LINEAR_READ_TOOLS",
        True,
        "hook-unticketed-linear-delete-comment",
    )
    expression(
        "hook.unticketed.save-issue-must-create",
        ticket_guard,
        ticket_guard.unticketed_decision,
        "name == LINEAR_SAVE_ISSUE and creates_issue(data.get('tool_input'))",
        True,
        "hook-unticketed-save-issue-update",
    )
    expression(
        "hook.unticketed.remote-mcp-method-boundary",
        ticket_guard,
        ticket_guard.unticketed_decision,
        "not tool.startswith('mcp__')",
        True,
        "hook-unticketed-slack-send",
    )
    expression(
        "hook.review.output-activates-review",
        ticket_guard,
        ticket_guard.is_review,
        "bool(environment.get(REVIEW_OUTPUT_ENV) or environment.get(REVIEW_ENV) == '1')",
        "bool(environment.get(REVIEW_ENV) == '1')",
        "hook-review-output-only-deny",
    )
    add(
        "hook.main.unenforced-shortcut",
        "main leaves plain terminal sessions alone before invoking hook",
        "hook-main-no-enforcement-control",
        lambda: patch.object(ticket_guard, "enforced", return_value=True),
    )
    expression(
        "hook.refusal.pre-tool-rendering",
        ticket_guard,
        ticket_guard.hook,
        "event == HookEvent.PRE_TOOL_USE",
        False,
        "hook-missing-task-pre",
    )
    expression(
        "hook.context.session-start",
        ticket_guard,
        ticket_guard.hook,
        "event == HookEvent.SESSION_START",
        False,
        "hook-unticketed-start-context",
    )
    expression(
        "hook.session.write-roots-present",
        ticket_guard,
        ticket_guard.hook,
        "environment.get(WRITE_ROOTS_ENV)",
        True,
        "hook-session-no-roots-control",
    )
    expression(
        "hook.session.roots-only-implement",
        ticket_guard,
        ticket_guard.hook,
        "not is_review(environment)",
        True,
        "hook-review-session-malformed-roots-control",
    )
    expression(
        "hook.session-ticket.task-id-required",
        ticket_guard,
        ticket_guard.session_ticket,
        "not task_id",
        False,
        "hook-missing-task",
    )
    expression(
        "hook.session-ticket.task-id-format",
        ticket_guard,
        ticket_guard.load,
        "not TASK_ID.fullmatch(task_id)",
        False,
        "hook-bad-task-id",
    )
    add(
        "hook.session-ticket.record-required",
        "session_ticket loads the private record before trusting the launched ticket",
        "hook-missing-record",
        _valid_ticket_for_missing_record,
    )
    add(
        "hook.session-ticket.record-valid",
        "load refuses malformed synthetic private ticket records",
        "hook-bad-record",
        _valid_ticket_for_missing_record,
    )
    expression(
        "hook.session-ticket.open-status",
        ticket_guard,
        ticket_guard.load,
        "status in CLOSED",
        False,
        "hook-closed-record",
    )
    expression(
        "hook.session-ticket.fresh-record",
        ticket_guard,
        ticket_guard.load,
        "age >= limit",
        False,
        "hook-stale-record",
    )
    expression(
        "hook.session-ticket.launched-ticket-required",
        ticket_guard,
        ticket_guard.session_ticket,
        "not launched",
        False,
        "hook-missing-launched-ticket",
    )
    add(
        "hook.session-ticket.ticket-matches-record",
        "session_ticket compares launched issue identity to verified record",
        "hook-ticket-mismatch",
        _without_mismatch_check,
    )
    add(
        "hook.ticket-refusal-output",
        "hook converts session ticket failures into a blocking prompt result",
        (
            "hook-missing-task",
            "hook-missing-record",
            "hook-missing-launched-ticket",
            "hook-ticket-mismatch",
        ),
        _bypass_hook_validation,
    )
    expression(
        "hook.event-filter",
        ticket_guard,
        ticket_guard.hook,
        "event not in (HookEvent.SESSION_START, HookEvent.USER_PROMPT_SUBMIT, HookEvent.PRE_TOOL_USE)",
        False,
        ("hook-ignored-post-tool-control", "hook-ignored-event-control"),
    )
    expression(
        "hook.unticketed-marker",
        ticket_guard,
        ticket_guard.hook,
        "environment.get(NO_TICKET_ENV)",
        False,
        "hook-unticketed-read-only-allow",
    )
    add(
        "hook.main.enforcement-gate",
        "main enforces ticket hooks only in ticketed sessions",
        "hook-missing-task",
        lambda: patch.object(ticket_guard, "enforced", return_value=False),
    )
    add(
        "hook.main.ticket-dispatch",
        "main dispatches incoming events to hook before permitting the session",
        "hook-missing-task",
        lambda: patch.object(ticket_guard, "hook", return_value=None),
    )
    add(
        "hook.main.review-dispatch",
        "main dispatches valid ticketed review calls to review_refusal",
        "hook-review-project-deny",
        lambda: patch.object(ticket_guard, "review_refusal", return_value=None),
    )
    add(
        "hook.main.write-root-dispatch",
        "main dispatches valid ticketed file tools to root_refusal",
        "hook-write-root-deny",
        lambda: patch.object(ticket_guard, "root_refusal", return_value=None),
    )
    expression(
        "hook.main.write-tool-dispatch",
        ticket_guard,
        ticket_guard.main,
        'data["tool_name"] in tuple(FileTool)',
        False,
        "hook-write-root-deny",
    )
    add(
        "hook.main.review-mode-routing",
        "main selects review policy for a configured review session",
        "hook-review-project-deny",
        lambda: patch.object(ticket_guard, "is_review", return_value=False),
    )
    add(
        "hook.main.unticketed-dispatch",
        "main routes explicit unticketed sessions to unticketed_decision",
        "hook-unticketed-write-deny",
        lambda: patch.object(ticket_guard, "unticketed_decision", return_value=None),
    )
    expression(
        "hook.main.unticketed-branch",
        ticket_guard,
        ticket_guard.main,
        "os.environ.get(NO_TICKET_ENV)",
        False,
        "hook-unticketed-remotetrigger",
    )
    expression(
        "hook.main.pre-tool-routing",
        ticket_guard,
        ticket_guard.main,
        "not output and event == HookEvent.PRE_TOOL_USE",
        False,
        "hook-write-root-deny",
    )
    expression(
        "hook.main.no-secondary-refusal-after-primary",
        ticket_guard,
        ticket_guard.main,
        "not output",
        True,
        "hook-missing-task-pre-write-outside",
    )
    expression(
        "hook.main.pre-tool-event-gate",
        ticket_guard,
        ticket_guard.main,
        "event == HookEvent.PRE_TOOL_USE",
        True,
        "hook-ignored-post-tool-write",
    )
    expression(
        "hook.main.fail-closed",
        ticket_guard,
        ticket_guard.main,
        "2",
        "0",
        "hook-main-malformed-json",
    )
