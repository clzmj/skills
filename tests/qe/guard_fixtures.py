"""Stable input facts for condition-isolated offline guard cases."""

from dataclasses import asdict, replace
import re
from typing import Any

import ticket_guard
from guard_policy import RemoteGrant, ToolIntent

try:
    from .operation_schema import Grant
except ImportError:
    from operation_schema import Grant

# Immutable snapshots taken before a mutation is installed. Fixture generation
# must never depend on the mutated guard's decision or protected-name set.
PROTECTED_NAMES = frozenset(
    {
        ".git",
        ".codex",
        ".claude",
        ".agents",
        ".aws",
        ".ssh",
        ".gnupg",
        ".env",
        ".local",
        ".config",
        "credentials",
        "secrets",
    }
)
READ_METHODS = frozenset(ticket_guard.LINEAR_READ_TOOLS)
CREATE_METHODS = frozenset(ticket_guard.LINEAR_CREATE_ISSUE_TOOLS)
ID_KEYS = frozenset(ticket_guard.ISSUE_ID_KEYS)
LINEAR_PATTERN = re.compile(ticket_guard.LINEAR_TOOL.pattern)


def operation(intent: ToolIntent) -> str:
    method = intent.tool_name.split("__")[-1]
    if method in READ_METHODS:
        return "read"
    if method in CREATE_METHODS:
        return "create_issue"
    if method == "save_issue":
        return (
            "create_issue"
            if intent.arguments.get("team")
            and intent.arguments.get("title")
            and ID_KEYS.isdisjoint(intent.arguments)
            else "update_issue"
        )
    return "unknown"


def grants(intent: ToolIntent, kind: Grant, ticket: str) -> tuple[RemoteGrant, ...]:
    if kind is Grant.NONE:
        return ()
    parts = intent.tool_name.split("__")
    if len(parts) != 3:
        raise ValueError("remote grant fixture needs one native MCP server and method")
    grant = RemoteGrant(
        ticket, parts[1], parts[2], operation(intent), intent.arguments_digest
    )
    edits: dict[Grant, dict[str, str]] = {
        Grant.WRONG_TICKET: {"ticket_id": "PER-59"},
        Grant.WRONG_ARGUMENTS: {
            "arguments_digest": ("0" if grant.arguments_digest[0] != "0" else "1")
            + grant.arguments_digest[1:]
        },
        Grant.WRONG_SERVER: {
            "server": "claude_ai_Linear" if grant.server == "linear" else "linear"
        },
        Grant.WRONG_METHOD: {
            "method": next(
                method for method in sorted(READ_METHODS) if method != grant.method
            )
        },
        Grant.WRONG_OPERATION: {
            "operation": "create_issue" if grant.operation == "read" else "read"
        },
    }
    if kind in edits:
        grant = replace(grant, **edits[kind])
    return (grant,)


def expected_facts(intent: ToolIntent, kind: Grant, ticket: str) -> dict[str, Any]:
    if not intent.tool_name.startswith("mcp__"):
        return {}
    parsed = bool(LINEAR_PATTERN.fullmatch(intent.tool_name))
    op = operation(intent)
    expected = grants(intent, kind, ticket)
    parts = intent.tool_name.split("__")
    return {
        "parsed": parsed,
        "operation": op,
        "grants": [asdict(item) for item in expected],
        "matches": sum(
            bool(
                parsed
                and ticket
                and op in {"read", "create_issue"}
                and item.ticket_id == ticket
                and item.server == parts[1]
                and item.method == parts[2]
                and item.operation == op
                and item.arguments_digest == intent.arguments_digest
            )
            for item in expected
        ),
        "checks": checks(intent, expected, ticket, parsed, op),
    }


def checks(
    intent: ToolIntent,
    grants: tuple[RemoteGrant, ...],
    ticket: str,
    parsed: bool,
    op: str,
) -> list[dict[str, bool]]:
    parts = intent.tool_name.split("__")
    return [
        {
            "parsed": parsed,
            "context_ticket": bool(ticket),
            "allowed_operation": op in {"read", "create_issue"},
            "ticket_id": grant.ticket_id == ticket,
            "server": grant.server == parts[1],
            "method": grant.method == parts[2],
            "operation": grant.operation == op,
            "arguments_digest": grant.arguments_digest == intent.arguments_digest,
        }
        for grant in grants
    ]
