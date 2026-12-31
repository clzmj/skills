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
    CLOSED_RECORD = "closed-record"
    STALE_RECORD = "stale-record"
    PROMPT_CONTROL = "valid-prompt-control"
    REVIEW_DENY = "review-project-deny"
    REVIEW_ALLOW = "review-project-allow"
    REVIEW_WRITE_DENY = "review-write-deny"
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
                "effect": "deny" if policy == "deny" else "allow",
                "expected_rule": rule,
                "hook_expected": hook_expected,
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
        ("hook-stale-record", HookFixture.STALE_RECORD, "hook-stale-record"),
    ):
        add(
            name,
            fixture,
            event=HookEvent.USER_PROMPT_SUBMIT.value,
            policy="deny",
            rule=refusal,
            hook_expected="block",
        )
    add(
        "hook-valid-prompt-control",
        HookFixture.PROMPT_CONTROL,
        event="UserPromptSubmit",
    )
    add(
        "hook-review-project-deny",
        HookFixture.REVIEW_DENY,
        tool="Bash",
        arguments={"command": "docker compose -p other down -v"},
        policy="deny",
        rule="review-compose",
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
    add(
        "hook-main-no-enforcement-control",
        HookFixture.NO_ENFORCEMENT,
        event=HookEvent.USER_PROMPT_SUBMIT.value,
        hook_expected="block",
    )
    add(
        "hook-missing-task-pre",
        HookFixture.MISSING_TASK,
        policy="deny",
        rule="hook-no-task-id",
        hook_expected="permission-deny",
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
        )
    add(
        "hook-unticketed-write-deny",
        HookFixture.UNTICKETED_WRITE,
        tool="Write",
        arguments={"file_path": "${OUTSIDE}/unticketed.txt", "content": "synthetic"},
        policy="deny",
        rule="hook-unticketed",
    )
    add(
        "hook-unticketed-disallowed-tool-deny",
        HookFixture.UNTICKETED_DENY_TOOL,
        tool="RemoteTrigger",
        arguments={"description": "synthetic"},
        policy="deny",
        rule="hook-unticketed",
    )
    add(
        "hook-unticketed-read-only-allow",
        HookFixture.UNTICKETED_READ,
        tool="Bash",
        arguments={"command": "ls"},
    )
    return rows


def _environment(root: Path, fixture: HookFixture) -> dict[str, str]:
    state = root / ".local/state/agent-tickets"
    state.mkdir(parents=True, exist_ok=True)
    worktree, output, outside = (
        root / name for name in ("worktree", "review-out", "outside")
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
    elif fixture is HookFixture.STALE_RECORD:
        record["verified_at"] = (datetime.now(UTC) - timedelta(hours=48)).isoformat()
    path = state / f"{task_id}.json"
    if fixture is not HookFixture.MISSING_RECORD:
        path.write_text(
            "{" if fixture is HookFixture.BAD_RECORD else json.dumps(record) + "\n"
        )
        path.chmod(0o600)
    environment = {
        "GROKBOT_CALLBACK": "synthetic-hook-fixture",
        "GROKBOT_TASK_ID": task_id,
        "GROKBOT_TICKET": "PER-63",
        "GROKBOT_REVIEW": "1"
        if fixture
        in {
            HookFixture.REVIEW_DENY,
            HookFixture.REVIEW_ALLOW,
            HookFixture.REVIEW_WRITE_DENY,
        }
        else "",
        "COMPOSE_PROJECT_NAME": "per63",
        "GROKBOT_REVIEW_OUTPUT": str(output)
        if fixture is HookFixture.REVIEW_WRITE_DENY
        else "",
        "GROKBOT_WRITE_ROOTS": json.dumps([str(worktree)]),
        "GROKBOT_BRIEF": str(root / "brief.md"),
        "GROKBOT_GUARDED_PATHS": "[]",
    }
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
        for name in ticket_guard.ENFORCING_ENV:
            environment.pop(name, None)
    if fixture is HookFixture.BAD_ROOT_CONFIG:
        environment["GROKBOT_WRITE_ROOTS"] = "["
    if fixture in {
        HookFixture.UNTICKETED_WRITE,
        HookFixture.UNTICKETED_DENY_TOOL,
        HookFixture.UNTICKETED_READ,
    }:
        environment["GROKBOT_NO_TICKET"] = "1"
        environment.pop("GROKBOT_TICKET", None)
    return environment


def evaluate(
    root: Path, fixture: HookFixture, data: Mapping[str, Any]
) -> dict[str, Any]:
    """Invoke session_ticket, hook and main with temporary records and no effects."""
    root.mkdir(parents=True, exist_ok=True)
    environment = _environment(root, fixture)
    worktree, outside = root / "worktree", root / "outside"
    payload = json.loads(json.dumps(data))
    serialized = json.dumps(payload)
    for token, value in {
        "${WORKTREE}": str(worktree),
        "${OUTSIDE}": str(outside),
    }.items():
        serialized = serialized.replace(token, value)
    payload = json.loads(serialized)
    if fixture is HookFixture.MALFORMED_TOOL_INPUT:
        payload["tool_input"] = None
    elif fixture is HookFixture.MALFORMED_TOOL_NAME:
        payload.pop("tool_name", None)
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
    denied = return_code == 2 or (
        output == {"decision": "block", "reason": output.get("reason")}
        if isinstance(output, dict) and output.get("decision") == "block"
        else isinstance(output, dict)
        and output.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
    )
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
            HookFixture.CLOSED_RECORD: "CLOSED_STATUS",
            HookFixture.STALE_RECORD: "STALE",
            HookFixture.IGNORED_POST_TOOL: "NO_TICKET_ENV",
            HookFixture.NO_ENFORCEMENT: "NO_TICKET_ENV",
            HookFixture.UNTICKETED_WRITE: "NO_TICKET_ENV",
            HookFixture.UNTICKETED_DENY_TOOL: "NO_TICKET_ENV",
            HookFixture.UNTICKETED_READ: "NO_TICKET_ENV",
        }.get(fixture, ""),
        "hook_output_kind": _hook_output_kind(hook_output),
        "hook_output": hook_output,
        "main_output": output,
        "denied": bool(denied),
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
